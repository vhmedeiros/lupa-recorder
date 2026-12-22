"""Resolvedor navegador (0.3.34, E4) sem abrir Chromium: config, validade do link, doctor e probe."""

from __future__ import annotations

import argparse
import base64
import json
import os
import time

import pytest
from pydantic import ValidationError

from lupa_recorder import cli
from lupa_recorder.config import SourceConfig
from lupa_recorder.health.checks import Status, checar_navegador
from lupa_recorder.resolve import NavegadorResolver, criar_resolver
from lupa_recorder.resolve.base import ResolveError
from lupa_recorder.resolve.navegador import Captura, SessaoExpirada
from lupa_recorder.resolve.validade import ler_validade

BASE = {"id": 1, "slug": "tv-globo-df", "kind": "tv", "protocol": "hls"}
NAV = {**BASE, "url_resolver": "navegador", "pagina_url": "https://globoplay.exemplo/ao-vivo"}
DAQUI_A_2H = int(time.time()) + 7200


# ── config ──

def test_canal_navegador_valido_sem_url():
    s = SourceConfig(**NAV, conta="globo-df", padrao_link=r"live.*\.m3u8", cliques=["Assistir"])
    assert s.url is None and isinstance(criar_resolver(s), NavegadorResolver)


@pytest.mark.parametrize(("extra", "trecho"), [
    ({"pagina_url": None}, "precisa de pagina_url"),
    ({"pagina_url": "globoplay.exemplo"}, "http:// ou https://"),
    ({"protocol": "rtsp", "url": "rtsp://x"}, "só vale para protocol=hls ou http"),
    ({"padrao_link": "(["}, "expressão válida"),
    ({"cliques": [" "]}, "1 a 80 caracteres"),
    ({"conta": "Globo DF"}, "String should match pattern"),
])
def test_canal_navegador_invalido(extra, trecho):
    with pytest.raises(ValidationError, match=trecho.replace("(", r"\(")):
        SourceConfig(**{**NAV, **extra})


def test_campos_do_navegador_fora_dele():
    with pytest.raises(ValidationError, match="conta só vale com url_resolver=navegador"):
        SourceConfig(**BASE, url="https://x/a.m3u8", conta="globo-df")
    with pytest.raises(ValidationError, match="conta só vale"):
        SourceConfig(**BASE, url="https://x/a.m3u8", pagina_url="https://radio.exemplo", conta="globo-df")
    with pytest.raises(ValidationError, match="ou com pagina_url"):
        SourceConfig(**BASE, url="https://x/a.m3u8", cliques=["css:#play"])
    with pytest.raises(ValidationError, match="ou com pagina_url"):
        SourceConfig(**BASE, url="https://x/a.m3u8", padrao_link="/live")
    # 0.3.36: cliques e padrão no plano B
    s = SourceConfig(**BASE, url="https://x/a.m3u8", pagina_url="https://radio.exemplo", cliques=["css:#play"],
                     padrao_link="/8556")
    assert s.cliques == ["css:#play"] and s.padrao_link == "/8556"
    with pytest.raises(ValidationError, match="pagina_url só vale"):
        SourceConfig(**BASE, url="https://x", url_resolver="http_refresh", url_refresh_url="https://api",
                     pagina_url="https://radio")
    # plano B da rádio (E4b): link fixo + página
    assert SourceConfig(**BASE, url="https://x/a.m3u8", pagina_url="https://radio.exemplo").pagina_url


# ── validade ──

def _jwt(exp):
    meio = base64.urlsafe_b64encode(json.dumps({"exp": exp}).encode()).decode().rstrip("=")
    return f"eyJhbGciOiJIUzI1NiJ9.{meio}.c2lnbmF0dXJhLWZhbHNh"


@pytest.mark.parametrize("url", [
    f"https://cdn/x.m3u8?exp={DAQUI_A_2H}",
    f"https://cdn/x.m3u8?Expires={DAQUI_A_2H}&Signature=abc",
    f"https://cdn/x.m3u8?expires={DAQUI_A_2H}000",  # milissegundos
    f"https://akamai/x.m3u8?hdnts=st=1~exp={DAQUI_A_2H}~acl=*~hmac=ab",
    f"https://cdn/x.m3u8?t={_jwt(DAQUI_A_2H)}",
    f"https://manifest.googlevideo.com/api/manifest/hls_playlist/expire/{DAQUI_A_2H}/ei/x/index.m3u8",
])
def test_le_a_validade(url):
    assert ler_validade(url) == DAQUI_A_2H


def test_menor_validade_e_sem_validade():
    assert ler_validade(f"https://cdn/x?exp={DAQUI_A_2H}&t={_jwt(DAQUI_A_2H - 60)}") == DAQUI_A_2H - 60
    for url in ["http://radio:8000/stream", "https://cdn/x.m3u8?e=abc", "https://cdn/x?exp=12", "não é link"]:
        assert ler_validade(url) is None


async def test_resolver_devolve_cabecalhos_e_validade():
    url = f"https://cdn/x.m3u8?exp={DAQUI_A_2H}"
    resolver = NavegadorResolver(capturador=lambda s: Captura(url=url, headers={"referer": "https://p/"}))
    r = await resolver.resolve(SourceConfig(**NAV))
    assert (r.urls, r.headers, r.expira_em) == ([url], {"referer": "https://p/"}, DAQUI_A_2H)


# ── doctor ──

def test_doctor_navegador():

    class Cfg:
        def __init__(self, fontes):
            self.channels = type("C", (), {"sources": fontes})()

    abriu = []

    def abrir_ok(de_verdade):
        abriu.append(de_verdade)
        return "Chromium 145"

    def abrir_falha(de_verdade):
        raise FileNotFoundError("Chromium ausente em /opt/lupa-recorder/navegador/x\nmais linhas")

    com = Cfg([SourceConfig(**NAV)])
    sem = Cfg([SourceConfig(**BASE, url="https://x/a.m3u8")])
    assert checar_navegador(com, abrir=abrir_ok).status == Status.ok and abriu == [True]
    assert checar_navegador(sem, abrir=abrir_ok).status == Status.ok and abriu == [True, False]
    falha = checar_navegador(com, abrir=abrir_falha)
    assert falha.status == Status.falha and "1 canal(is)" in falha.detalhe and "mais linhas" not in falha.detalhe
    assert checar_navegador(sem, abrir=abrir_falha).status == Status.aviso


# ── probe --navegador ──

def _args(**kw):
    base = {"url": "https://globoplay.exemplo/ao-vivo", "protocolo": "hls", "conta": None, "padrao": None,
            "clique": []}
    return argparse.Namespace(**{**base, **kw})


def test_probe_navegador_nao_imprime_o_link(capsys):
    url = f"https://cdn.exemplo/live/x.m3u8?exp={int(time.time()) + 7230}&token=SEGREDO"
    testados = []
    codigo = cli._probe_navegador(
        _args(conta="globo-df", clique=["Assistir"]),
        capturar=lambda s: Captura(url=url, headers={"user-agent": "UA", "referer": "https://p/"}),
        testar=lambda r, s: testados.append(r.headers),
    )
    saida = capsys.readouterr().out
    assert codigo == 0 and testados == [{"user-agent": "UA", "referer": "https://p/"}]
    assert "SEGREDO" not in saida and "cdn.exemplo" in saida
    assert "referer, user-agent" in saida and "vence em ................ 120 min" in saida
    assert "url_resolver: navegador" in saida and "conta: globo-df" in saida


def test_probe_navegador_erros(capsys):
    def sem_login(s):
        raise SessaoExpirada("sessão expirada: a página globoplay.exemplo pediu login de novo")

    assert cli._probe_navegador(_args(), capturar=sem_login) == 1
    assert "[sessao_expirada]" in capsys.readouterr().out

    def reprova(r, s):
        raise ResolveError("o link novo respondeu HTTP 403")

    assert cli._probe_navegador(_args(), capturar=lambda s: Captura("https://cdn/x.m3u8", {}), testar=reprova) == 1
    assert "403" in capsys.readouterr().out
    assert cli._probe_navegador(_args(conta="Com Espaço")) == 1


def test_caminho_do_chromium_so_com_a_pasta_da_release(monkeypatch, tmp_path):
    from lupa_recorder.resolve import navegador

    # setenv antes do delenv: assim o monkeypatch lembra o valor de antes e o devolve no fim (sem isso, a
    # pasta temporária ficava na variável e o Chromium dos testes seguintes sumia)
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", "x")
    monkeypatch.delenv("PLAYWRIGHT_BROWSERS_PATH")
    monkeypatch.setattr(navegador, "PASTA_NAVEGADOR", tmp_path / "nao-existe")
    navegador.preparar_ambiente()
    assert "PLAYWRIGHT_BROWSERS_PATH" not in os.environ  # dev e CI: o padrão do Playwright
    monkeypatch.setattr(navegador, "PASTA_NAVEGADOR", tmp_path)
    navegador.preparar_ambiente()
    assert os.environ["PLAYWRIGHT_BROWSERS_PATH"] == str(tmp_path)
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", "/outro")
    navegador.preparar_ambiente()
    assert os.environ["PLAYWRIGHT_BROWSERS_PATH"] == "/outro"  # o do serviço manda


def test_chrome_comum():
    from lupa_recorder.resolve.navegador import chrome_comum

    ua = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) HeadlessChrome/140.0.0.0 Safari/537.36"
    assert chrome_comum(ua) == ua.replace("HeadlessChrome/", "Chrome/")
    assert chrome_comum("Chrome/140") == "Chrome/140"


def test_resumo_midia_so_extensao_e_servidor():
    from lupa_recorder.resolve.navegador import resumo_midia

    urls = ["https://a.globo.com/x/manifest.mpd?token=SEGREDO"] + [f"https://b.globo.com/s/{i}.m4s" for i in range(3)]
    urls += ["https://a.globo.com/player.js", "https://c.exemplo/pagina.html"]
    texto = resumo_midia(urls)
    assert texto == "3 .m4s (b.globo.com), 1 .mpd (a.globo.com)"
    assert "SEGREDO" not in texto and resumo_midia([]) == ""
