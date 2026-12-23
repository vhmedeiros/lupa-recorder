"""Resolvedor navegador (0.3.34, E4) com Chromium de verdade contra páginas locais (sem site real).

Sem o Chromium, os testes pulam; no CI (`LUPA_TESTE_NAVEGADOR=obrigatorio`) falham. Para rodar aqui:
`uv run playwright install --only-shell chromium` (e as bibliotecas do sistema, `--with-deps`).
"""

from __future__ import annotations

import os
import threading
import time
from functools import cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from lupa_recorder.config import SourceConfig
from lupa_recorder.resolve.base import ResolvedInput, ResolveError
from lupa_recorder.resolve.navegador import LinkNaoEncontrado, SessaoExpirada, capturar
from lupa_recorder.resolve.teste_link import testar_link as checar_link

EXPIRA = int(time.time()) + 7200
MASTER = "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=800000,RESOLUTION=640x360\nvar.m3u8\n"
VARIANTE = "#EXTM3U\n#EXT-X-TARGETDURATION:6\n#EXTINF:6,\nseg1.ts\n"

PAGINAS = {
    # player de TV: pede primeiro um "m3u8" que não é playlist (anúncio quebrado), depois a variante e
    # a principal; só a principal com Referer passa
    "/tv.html": f"""<script>
        fetch('/ads/vazio.m3u8');
        setTimeout(() => fetch('/live/var.m3u8?exp={EXPIRA}'), 200);
        setTimeout(() => fetch('/live/master.m3u8?exp={EXPIRA}'), 400);
        </script>""",
    "/radio.html": '<audio autoplay src="/radio/stream"></audio>',
    "/botao.html": """<button onclick="fetch('/live/master.m3u8')">Assistir ao vivo</button>""",
    "/login.html": '<form><input name="email"><input type="password" name="senha"></form>',
    "/vazia.html": "<p>sem player</p>",
    # 0.3.36: rádio com o player num quadro (iframe) de outra página, com o botão só de ícone e sem
    # tocar sozinho, como o da Monte Roraima (player.webradios.com.br, autoplay=0)
    "/site-radio.html": '<h1>Rádio</h1><iframe src="/player-quadro.html"></iframe>',
    "/player-quadro.html": """<audio id="som"></audio>
        <button id="play" style="width:30px;height:30px" onclick="som.src='/radio/stream'; som.play()"></button>
        <span onclick="som.src='/radio/stream'; som.play()">Ouvir agora</span>""",
    # 0.3.44: o player só toca para quem não parece robô (como a Globo logada)
    "/robo.html": "<script>fetch('/live/master.m3u8?wd=' + navigator.webdriver + '&idioma=' + navigator.language)</script>",
    "/outro-padrao.html": "<script>fetch('/hls/canal/playlist.txt')</script>",
    # 0.3.46: anúncio (.mp4) antes do ao vivo, mais longo que a espera do link (como o Globoplay)
    "/anuncio.html": """<script>
        fetch('/ads/comercial.mp4');
        setTimeout(() => fetch('/live/master.m3u8'), 2500);
        </script>""",
    "/so-anuncio.html": "<script>fetch('/ads/comercial.mp4')</script>",
}


class _Servidor(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _responder(self, corpo: str, tipo: str, status: int = 200) -> None:
        dados = corpo.encode()
        self.send_response(status)
        self.send_header("Content-Type", tipo)
        self.send_header("Content-Length", str(len(dados)))
        self.end_headers()
        self.wfile.write(dados)

    def do_GET(self):  # noqa: N802
        caminho = self.path.split("?")[0]
        if caminho in PAGINAS:
            return self._responder(f"<html><body>{PAGINAS[caminho]}</body></html>", "text/html")
        if caminho == "/ads/comercial.mp4":
            return self._responder("mp4", "video/mp4")
        if caminho == "/ads/vazio.m3u8":
            return self._responder("nada aqui", "text/plain")
        if caminho in ("/live/master.m3u8", "/hls/canal/playlist.txt"):
            if "/" not in (self.headers.get("Referer") or ""):
                return self._responder("sem referer", "text/plain", 403)
            return self._responder(MASTER, "application/vnd.apple.mpegurl")
        if caminho == "/live/var.m3u8":
            return self._responder(VARIANTE, "application/vnd.apple.mpegurl")
        if caminho == "/radio/stream":
            # áudio sem fim, como uma rádio: só para quando o cliente desliga
            self.send_response(200)
            self.send_header("Content-Type", "audio/mpeg")
            self.end_headers()
            quadro = bytes.fromhex("fffb9064") + bytes(413)  # quadro MP3 de 128 kbps, mudo
            try:
                for _ in range(400):
                    self.wfile.write(quadro)
                    self.wfile.flush()
                    time.sleep(0.026)
            except (BrokenPipeError, ConnectionResetError):
                pass
            return None
        return self._responder("não achei", "text/plain", 404)


@cache
def _chromium_disponivel() -> str | None:
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as p:
            p.chromium.launch().close()
        return None
    except Exception as exc:  # noqa: BLE001
        return str(exc).splitlines()[0]


@pytest.fixture(scope="module")
def site():
    erro = _chromium_disponivel()
    if erro:
        if os.environ.get("LUPA_TESTE_NAVEGADOR") == "obrigatorio":
            pytest.fail(f"Chromium indisponível: {erro}")
        pytest.skip(f"Chromium indisponível: {erro}")
    servidor = ThreadingHTTPServer(("127.0.0.1", 0), _Servidor)
    threading.Thread(target=servidor.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{servidor.server_address[1]}"
    servidor.shutdown()


def _fonte(site, pagina, **extra):
    kind = "radio" if extra.get("protocol") == "http" else "tv"
    return SourceConfig(**{"id": 1, "slug": "teste", "kind": kind, "protocol": "hls", "url_resolver": "navegador",
                           "pagina_url": f"{site}{pagina}", **extra})


def test_tv_pega_a_playlist_principal_com_os_cabecalhos(site, tmp_path):
    fonte = _fonte(site, "/tv.html")
    captura = capturar(fonte, espera_link_s=10, pasta_sessoes=tmp_path)
    assert captura.url == f"{site}/live/master.m3u8?exp={EXPIRA}"
    assert captura.headers["referer"] == f"{site}/tv.html"
    assert "user-agent" in captura.headers and "cookie" not in captura.headers
    # o Cloudflare barra "HeadlessChrome" (Band): o navegador se apresenta como um Chrome comum
    assert "HeadlessChrome" not in captura.headers["user-agent"]
    assert "Chrome/" in captura.headers["user-agent"]
    # o link capturado passa no mesmo teste da troca segura (com os cabeçalhos; sem eles, 403)
    checar_link(ResolvedInput(urls=[captura.url], headers=captura.headers), fonte)
    with pytest.raises(ResolveError, match="403"):
        checar_link(ResolvedInput(urls=[captura.url]), fonte)


def test_radio_pega_o_audio_sem_esperar_o_stream_acabar(site, tmp_path):
    inicio = time.monotonic()
    captura = capturar(_fonte(site, "/radio.html", protocol="http"), espera_link_s=10, pasta_sessoes=tmp_path)
    assert captura.url == f"{site}/radio/stream"
    assert time.monotonic() - inicio < 8  # o stream dura ~10 s: não ficou esperando o fim


def test_clique_antes_do_player(site, tmp_path):
    with pytest.raises(LinkNaoEncontrado, match="nenhum m3u8 apareceu em 2 s na página 127.0.0.1"):
        capturar(_fonte(site, "/botao.html"), espera_link_s=2, pasta_sessoes=tmp_path)
    captura = capturar(_fonte(site, "/botao.html", cliques=["Botão que não existe", "Assistir"]),
                       espera_link_s=5, pasta_sessoes=tmp_path)
    assert captura.url.endswith("/live/master.m3u8")


def test_padrao_do_canal(site, tmp_path):
    captura = capturar(_fonte(site, "/outro-padrao.html", padrao_link=r"/hls/canal/"), espera_link_s=5,
                       pasta_sessoes=tmp_path)
    assert captura.url.endswith("/hls/canal/playlist.txt")


def test_canal_com_conta_nao_parece_robo(site, tmp_path):
    captura = capturar(_fonte(site, "/robo.html", conta="globo-df"), pasta_sessoes=tmp_path)
    assert "wd=false" in captura.url and "idioma=pt" in captura.url
    assert "HeadlessChrome" not in captura.headers["user-agent"]


def test_anuncio_mais_longo_que_a_espera_ganha_mais_tempo(site, tmp_path):
    # o m3u8 vem 2,5 s depois do anúncio; a espera do link é de 1 s, e a do anúncio a completa
    captura = capturar(_fonte(site, "/anuncio.html"), espera_link_s=1, espera_anuncio_s=5, pasta_sessoes=tmp_path)
    assert captura.url.endswith("/live/master.m3u8")
    # sem a espera do anúncio, desiste em 1 s (era o que acontecia na Globo)
    with pytest.raises(LinkNaoEncontrado, match="em 1 s"):
        capturar(_fonte(site, "/anuncio.html"), espera_link_s=1, espera_anuncio_s=0, pasta_sessoes=tmp_path)
    # o anúncio que não acaba: prorroga uma vez só e diz o tempo todo que esperou
    inicio = time.monotonic()
    with pytest.raises(LinkNaoEncontrado, match=r"em 3 s .*1 \.mp4 \(127\.0\.0\.1\)"):
        capturar(_fonte(site, "/so-anuncio.html"), espera_link_s=1, espera_anuncio_s=2, pasta_sessoes=tmp_path)
    assert time.monotonic() - inicio < 8
    # página que não pede vídeo nenhum não ganha a prorrogação
    inicio = time.monotonic()
    with pytest.raises(LinkNaoEncontrado, match="em 1 s"):
        capturar(_fonte(site, "/vazia.html"), espera_link_s=1, espera_anuncio_s=30, pasta_sessoes=tmp_path)
    assert time.monotonic() - inicio < 8


def test_login_vira_sessao_expirada_e_perfil_da_conta_fica_guardado(site, tmp_path):
    with pytest.raises(SessaoExpirada, match="cadastre uma conta") as erro:
        capturar(_fonte(site, "/login.html"), espera_link_s=2, pasta_sessoes=tmp_path)
    assert erro.value.codigo == "sessao_expirada"
    with pytest.raises(SessaoExpirada, match="refaça o login da conta globo-df"):
        capturar(_fonte(site, "/login.html", conta="globo-df"), espera_link_s=2, pasta_sessoes=tmp_path)
    perfil = tmp_path / "globo-df"
    assert perfil.is_dir() and (perfil.stat().st_mode & 0o777) == 0o700 and any(perfil.iterdir())


def test_pagina_sem_player_e_pagina_que_nao_abre(site, tmp_path):
    with pytest.raises(LinkNaoEncontrado) as erro:
        capturar(_fonte(site, "/vazia.html"), espera_link_s=2, pasta_sessoes=tmp_path)
    assert erro.value.codigo == "link_nao_encontrado"
    with pytest.raises(ResolveError, match="a página 127.0.0.1 não abriu"):
        capturar(_fonte("http://127.0.0.1:9", "/x"), espera_link_s=2, pasta_sessoes=tmp_path)


def test_plano_b_da_radio_de_link_fixo_acha_o_audio_na_pagina(site, tmp_path):
    # canal static + pagina_url (E4b, 0.3.35): o mesmo capturar, com o padrão de áudio
    fonte = SourceConfig(id=2, slug="radio", kind="radio", protocol="http", url="http://servidor-velho.exemplo/live",
                         pagina_url=f"{site}/radio.html")
    assert capturar(fonte, espera_link_s=10, pasta_sessoes=tmp_path).url == f"{site}/radio/stream"


def test_clique_por_seletor_css_dentro_do_quadro(site, tmp_path):
    # 0.3.36: sem clique o player do quadro não toca; o botão não tem texto, só o seletor acha
    with pytest.raises(LinkNaoEncontrado):
        capturar(_fonte(site, "/site-radio.html", protocol="http"), espera_link_s=2, pasta_sessoes=tmp_path)
    captura = capturar(_fonte(site, "/site-radio.html", protocol="http", cliques=["css:#nao-existe", "css:#play"]),
                       espera_link_s=8, pasta_sessoes=tmp_path)
    assert captura.url == f"{site}/radio/stream"
    # o clique por texto também procura dentro do quadro
    captura = capturar(_fonte(site, "/site-radio.html", protocol="http", cliques=["Ouvir agora"]),
                       espera_link_s=8, pasta_sessoes=tmp_path)
    assert captura.url == f"{site}/radio/stream"


def test_plano_b_com_clique_no_player(site, tmp_path):
    # link fixo + página + clique (0.3.36): o plano B toca o player do quadro antes de pegar o link
    fonte = SourceConfig(id=3, slug="radio", kind="radio", protocol="http", url="http://servidor-velho.exemplo/live",
                         pagina_url=f"{site}/site-radio.html", cliques=["css:#play"])
    assert capturar(fonte, espera_link_s=8, pasta_sessoes=tmp_path).url == f"{site}/radio/stream"
