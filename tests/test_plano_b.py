"""Plano B da rádio que muda de servidor (0.3.35, E4b do plano de renovação de link, decisão D8)."""

from __future__ import annotations

import asyncio
import io
import socket
import subprocess
import urllib.error

import pytest
from test_supervisor import LauncherFalso, ProcessoFalso, RelogioFalso, _supervisor

from lupa_recorder.capture import gerente as mod_gerente
from lupa_recorder.capture import plano_b
from lupa_recorder.capture.gerente import GerenteDeFontes
from lupa_recorder.catalog.db import conectar
from lupa_recorder.catalog.models import listar_eventos
from lupa_recorder.config import SourceConfig
from lupa_recorder.resolve import StaticResolver
from lupa_recorder.resolve.base import ResolveError
from lupa_recorder.resolve.navegador import Captura
from lupa_recorder.resolve.validade import parece_token
from lupa_recorder.sync import link_novo

ANTIGO = "http://servidor-velho.exemplo:8000/live"
NOVO = "https://servidor-novo.exemplo/radio.mp3"
RADIO_COM_PAGINA = {"url": ANTIGO, "pagina_url": "https://radio.exemplo/ao-vivo"}


# ── regra do token (espelho da Lupa) ──

@pytest.mark.parametrize(("url", "token"), [
    ("https://cdn/live.m3u8?token=abc", True),
    ("https://cdn/live.m3u8?Expires=1797&Signature=xyz&Key-Pair-Id=K", True),
    ("https://wowza/live/playlist.m3u8?wmsAuthSign=c2VydmVy", True),
    ("https://cdn/x.m3u8?t=eyJhbGciOiJIUzI1NiJ9.eyJleHAiOjE3OTd9.c2lnbmF0dXJhLWZhbHNh", True),
    ("https://manifest.googlevideo.com/api/manifest/hls_playlist/expire/1797/ei/x/index.m3u8", True),
    ("http://stream01.ouveai.com.br:8000/live", False),
    ("https://24273.live.streamtheworld.com/NOVABRASIL_SP.mp3", False),
    ("http://cast4.zadax.com.br:8020/;", False),
    ("https://radio.ufrr.br/stream?type=http&nocache=8", False),
])
def test_parece_token(url, token):
    assert parece_token(url) is token


# ── por que o link caiu ──

def _abrir_que(erro):
    def abrir(req, timeout):
        if erro is None:
            return io.BytesIO(b"x")
        raise erro
    return abrir


@pytest.mark.parametrize(("erro", "classe"), [
    (urllib.error.HTTPError(ANTIGO, 404, "Not Found", {}, None), plano_b.ENDERECO),
    (urllib.error.HTTPError(ANTIGO, 403, "Forbidden", {}, None), plano_b.ENDERECO),
    (urllib.error.URLError(socket.gaierror(-2, "Name or service not known")), plano_b.ENDERECO),
    (urllib.error.HTTPError(ANTIGO, 503, "Unavailable", {}, None), plano_b.PASSAGEIRO),
    (urllib.error.URLError(TimeoutError("timed out")), plano_b.PASSAGEIRO),  # a Universitária CE de 21/12
    (urllib.error.URLError(ConnectionRefusedError()), plano_b.PASSAGEIRO),
    (TimeoutError(), plano_b.PASSAGEIRO),
    (None, plano_b.RESPONDE),
])
def test_classificar_queda(erro, classe):
    assert plano_b.classificar_queda(ANTIGO, abrir=_abrir_que(erro)) == classe


# ── é a rádio ao vivo? ──

def _rodar(duracao="N/A", segundos=20):
    def rodar(cmd, timeout):
        if "ffprobe" in cmd[0]:
            return subprocess.CompletedProcess(cmd, 0, stdout=f"{duracao}\n", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr=f"size=N/A time=00:00:{segundos:05.2f} bitrate=N/A")
    return rodar


def test_confirmar_ao_vivo():
    testados = []
    plano_b.confirmar_ao_vivo(NOVO, testar=testados.append, rodar=_rodar())
    assert testados[0].urls == [NOVO] and testados[0].headers == {}  # link fixo funciona sem cabeçalhos
    with pytest.raises(ResolveError, match="arquivo de 15 s"):
        plano_b.confirmar_ao_vivo(NOVO, testar=lambda r: None, rodar=_rodar(duracao="15.3"))
    with pytest.raises(ResolveError, match="só entregou 5 s"):
        plano_b.confirmar_ao_vivo(NOVO, testar=lambda r: None, rodar=_rodar(segundos=5))

    def reprova(r):
        raise ResolveError("o link novo respondeu HTTP 403")

    with pytest.raises(ResolveError, match="403"):
        plano_b.confirmar_ao_vivo(NOVO, testar=reprova, rodar=_rodar())


def test_limites():
    e = plano_b.EstadoPlanoB()
    for classe in (plano_b.ENDERECO, plano_b.ENDERECO, plano_b.PASSAGEIRO, plano_b.ENDERECO, plano_b.ENDERECO):
        e.registrar(classe)
    assert not e.pode_procurar(0)  # o passageiro zerou: só 2 seguidos
    e.registrar(plano_b.ENDERECO)
    assert e.pode_procurar(0)
    e.procura_falhou(0)
    assert not e.pode_procurar(3599) and e.pode_procurar(3600)
    for t in (100, 200, 300):
        e.trocou(t)
        for _ in range(3):
            e.registrar(plano_b.ENDERECO)
    assert not e.pode_procurar(4000) and e.esgotou(4000)
    assert e.pode_procurar(86400 + 101)  # a 1ª troca saiu da janela de 24 h


# ── no supervisor ──

def _radio(tmp_path, *, classificar=plano_b.ENDERECO, procurar=None, confirmar=None, paradas_ate_stop=6, **extra):
    relogio, stop, trocas = RelogioFalso(), asyncio.Event(), []
    lancados = []

    def fabrica():
        lancados.append(None)
        if len(lancados) >= paradas_ate_stop:
            stop.set()
        return ProcessoFalso(morto_desde_o_inicio=True)

    catalogo = conectar(tmp_path / "c.sqlite3")
    sup = _supervisor(
        source_overrides={**RADIO_COM_PAGINA, **extra}, data_root=tmp_path, agora=relogio.agora, sleep=relogio.sleep,
        launcher=LauncherFalso(fabrica), catalog_conn=catalogo, resolver=StaticResolver(),
        classificar=lambda url: classificar,
        procurar_link=procurar or (lambda fonte: Captura(url=NOVO, headers={"referer": "https://radio.exemplo/"})),
        confirmar=confirmar or (lambda url: None),
        ao_trocar_link=lambda fonte, anterior, motivo, fixo: trocas.append((fonte.url, anterior, motivo, fixo)),
    )
    return sup, stop, trocas, catalogo


def _urls(sup):
    return [c[c.index("-i") + 1] for c in sup.launcher.comandos]


async def test_link_que_morreu_de_vez_troca_pelo_da_pagina(tmp_path):
    sup, stop, trocas, catalogo = _radio(tmp_path, paradas_ate_stop=5)
    await sup.run_forever(stop)
    assert _urls(sup)[:3] == [ANTIGO] * 3 and set(_urls(sup)[3:]) == {NOVO}  # 3 erros de endereço, depois o novo
    assert sup.source.url == NOVO
    assert trocas[0] == (NOVO, ANTIGO, "plano B: servidor-velho.exemplo deu erro de endereço 3 vezes seguidas", True)
    eventos = {e.kind: e.message for e in listar_eventos(catalogo, "radio-teste")}
    assert "servidor-velho.exemplo → servidor-novo.exemplo" in eventos["plano_b_trocou"]
    assert "radio.mp3" not in " ".join(eventos.values())  # sem o link no log


async def test_queda_passageira_nao_procura(tmp_path):
    procuras = []
    sup, stop, trocas, _ = _radio(tmp_path, classificar=plano_b.PASSAGEIRO,
                                  procurar=lambda f: procuras.append(f) or Captura(NOVO, {}))
    await sup.run_forever(stop)
    assert procuras == [] and trocas == [] and set(_urls(sup)) == {ANTIGO}


async def test_procura_que_falha_espera_1h_e_segue_no_link_antigo(tmp_path):
    procuras = []

    def procurar(fonte):
        procuras.append(1)
        return Captura(url=NOVO, headers={})

    def anuncio(url):
        raise ResolveError(f"achei só um arquivo de 15 s (anúncio?) em {url}")

    sup, stop, trocas, catalogo = _radio(tmp_path, procurar=procurar, confirmar=anuncio, paradas_ate_stop=8)
    await sup.run_forever(stop)
    assert len(procuras) == 1 and trocas == [] and set(_urls(sup)) == {ANTIGO}  # o backoff não chega a 1 h
    falhou = [e.message for e in listar_eventos(catalogo, "radio-teste") if e.kind == "plano_b_falhou"]
    assert "anúncio" in falhou[0] and "radio.mp3" not in falhou[0]


async def test_mesmo_link_na_pagina_nao_conta_como_troca(tmp_path):
    sup, stop, trocas, _ = _radio(tmp_path, procurar=lambda f: Captura(url=ANTIGO, headers={}))
    await sup.run_forever(stop)
    assert trocas == [] and sup.plano_b.proxima_procura_em > 0


async def test_link_com_token_grava_mas_nao_vira_fixo(tmp_path):
    com_token = "https://cdn.exemplo/radio.mp3?token=abc"
    sup, stop, trocas, _ = _radio(tmp_path, procurar=lambda f: Captura(url=com_token, headers={}), paradas_ate_stop=4)
    await sup.run_forever(stop)
    assert _urls(sup)[-1] == com_token and trocas[0][3] is False


def test_so_link_fixo_com_pagina_tem_plano_b(tmp_path):
    assert _supervisor(source_overrides=RADIO_COM_PAGINA, data_root=tmp_path).plano_b is not None
    assert _supervisor(data_root=tmp_path).plano_b is None


# ── gerente e aviso à Lupa ──

class SupervisorQueGuarda:
    def __init__(self, fonte, *a, ao_trocar_link=None, **kw):
        self.source, self.estado, self.ao_trocar_link = fonte, "rodando", ao_trocar_link
        SupervisorQueGuarda.ultimo = self

    async def run_forever(self, parar):
        await parar.wait()


async def test_gerente_troca_a_copia_e_avisa_a_lupa(tmp_path, monkeypatch):
    monkeypatch.setattr(mod_gerente, "remuxar_orfaos", lambda *a, **k: [])
    avisos = []

    async def avisar(slug, url, motivo):
        avisos.append((slug, url, motivo))

    g = GerenteDeFontes(tmp_path, None, tmp_path, None, tier_por_fonte={}, slugs_tv=[],
                        criar_supervisor=SupervisorQueGuarda, avisar_link=avisar)
    fonte = SourceConfig(id=1, slug="radio-x", kind="radio", protocol="http", **RADIO_COM_PAGINA)
    await g.aplicar([fonte])
    sup = SupervisorQueGuarda.ultimo
    nova = fonte.model_copy(update={"url": NOVO})
    sup.ao_trocar_link(nova, ANTIGO, "plano B", True)
    await asyncio.sleep(0)
    assert avisos == [("radio-x", NOVO, "plano B")]
    # a config que a Lupa devolve com o link novo não reinicia o canal
    mudancas = await g.aplicar([SourceConfig(id=1, slug="radio-x", kind="radio", protocol="http", url=NOVO,
                                             pagina_url=RADIO_COM_PAGINA["pagina_url"])])
    assert not (mudancas.alteradas or mudancas.adicionadas or mudancas.removidas)
    assert SupervisorQueGuarda.ultimo is sup
    sup.ao_trocar_link(nova.model_copy(update={"url": NOVO + "?token=x"}), NOVO, "plano B", False)
    await asyncio.sleep(0)
    assert len(avisos) == 1  # com token: não avisa como fixo


async def test_avisar_a_lupa():
    enviados, esperas = [], []

    async def sleep(s):
        esperas.append(s)

    def ok(*args):
        enviados.append(args)
        return {"ok": True, "versao": 7}

    assert await link_novo.avisar("https://lupa", "lrk_x", "radio-x", NOVO, "m", enviar_=ok, sleep=sleep) == "ok"
    assert enviados == [("https://lupa", "lrk_x", "radio-x", NOVO, "m")]

    def http(codigo):
        def enviar(*args):
            raise urllib.error.HTTPError("u", codigo, "x", {}, None)
        return enviar

    assert await link_novo.avisar("u", "k", "s", NOVO, "m", enviar_=http(409), sleep=sleep) == "nao_gerenciado"
    assert await link_novo.avisar("u", "k", "s", NOVO, "m", enviar_=http(422), sleep=sleep) == "recusado"
    assert esperas == []
    assert await link_novo.avisar("u", "k", "s", NOVO, "m", enviar_=http(502), sleep=sleep) == "desistiu"
    assert esperas == list(link_novo.ESPERAS_S)


def test_enviar_monta_o_pedido():
    pedidos = []

    class Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def abrir(req, timeout):
        pedidos.append(req)
        return Resp(b'{"ok": true, "mudou": true, "versao": 4}')

    assert link_novo.enviar("https://lupa", "lrk_x", "radio-x", NOVO, "m" * 300, abrir=abrir)["versao"] == 4
    req = pedidos[0]
    assert req.full_url == "https://lupa/api/recorders/me/fontes/radio-x/link" and req.get_method() == "POST"
    assert req.get_header("X-recorder-key") == "lrk_x"
    assert len(__import__("json").loads(req.data)["motivo"]) == 200
