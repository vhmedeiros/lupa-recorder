"""Login remoto (0.3.42, E5): trava da conta, estado, fechar e o comando `sessao`.

O último teste abre um Chromium de verdade com a depuração remota (pula sem ele, como em
`test_navegador.py`; no CI, `LUPA_TESTE_NAVEGADOR=obrigatorio`).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
import urllib.request

import pytest
import yaml

from lupa_recorder import cli
from lupa_recorder.config import SourceConfig
from lupa_recorder.resolve import sessao
from lupa_recorder.resolve.navegador import capturar
from lupa_recorder.resolve.sessao import ContaEmUso, trava_da_conta

NAV = {"id": 1, "slug": "tv-globo-df", "kind": "tv", "protocol": "hls", "url_resolver": "navegador",
       "pagina_url": "https://globoplay.exemplo/ao-vivo", "conta": "globo-df"}


# ── trava ──

def test_trava_ocupada_recusa_na_hora(tmp_path):
    with trava_da_conta("globo-df", tmp_path), pytest.raises(ContaEmUso) as exc:
        with trava_da_conta("globo-df", tmp_path):
            pass
    assert exc.value.codigo == "sessao_aberta"
    with trava_da_conta("globo-df", tmp_path):  # liberou
        pass


def test_trava_de_outra_conta_nao_atrapalha(tmp_path):
    with trava_da_conta("globo-df", tmp_path), trava_da_conta("band", tmp_path):
        pass


def test_trava_espera_a_renovacao_em_curso(tmp_path):
    pegou = threading.Event()

    def renovacao():
        with trava_da_conta("globo-df", tmp_path):
            pegou.set()
            time.sleep(0.6)

    t = threading.Thread(target=renovacao)
    t.start()
    pegou.wait(2)
    inicio = time.monotonic()
    with trava_da_conta("globo-df", tmp_path, esperar_s=5):
        assert time.monotonic() - inicio >= 0.3
    t.join()


def test_trava_vale_entre_processos(tmp_path):
    # o serviço e o `sessao abrir` são processos diferentes: flock, não um Lock do Python
    codigo = (
        "import sys, time; from pathlib import Path; from lupa_recorder.resolve.sessao import trava_da_conta\n"
        "with trava_da_conta('globo-df', Path(sys.argv[1])):\n    print('ok', flush=True); time.sleep(5)\n"
    )
    outro = subprocess.Popen([sys.executable, "-c", codigo, str(tmp_path)], stdout=subprocess.PIPE, text=True)
    try:
        assert outro.stdout.readline().strip() == "ok"
        with pytest.raises(ContaEmUso):
            with trava_da_conta("globo-df", tmp_path):
                pass
    finally:
        outro.kill()
        outro.wait()


def test_renovacao_com_login_aberto_falha_sem_abrir_navegador(tmp_path):
    def nao_abrir():
        raise AssertionError("não devia abrir o navegador com a conta em uso")

    with trava_da_conta("globo-df", tmp_path), pytest.raises(ContaEmUso):
        capturar(SourceConfig(**NAV), pasta_sessoes=tmp_path, abrir=nao_abrir)


def test_canal_sem_conta_nao_usa_trava(tmp_path):
    # canal sem login nunca espera o login remoto de ninguém
    sem_conta = {k: v for k, v in NAV.items() if k != "conta"}
    abriu = []

    class Para(Exception):
        pass

    def abrir():
        abriu.append(1)
        raise Para

    with trava_da_conta("globo-df", tmp_path), pytest.raises(Para):
        capturar(SourceConfig(**sem_conta), pasta_sessoes=tmp_path, abrir=abrir)
    assert abriu


# ── estado e fechar ──

def test_estado_sem_sessao(tmp_path):
    e = sessao.ler_estado("globo-df", tmp_path)
    assert not e.aberta and not e.perfil_existe


def test_estado_de_sessao_que_caiu_conta_como_fechada(tmp_path):
    morto = subprocess.Popen(["true"])
    morto.wait()
    sessao.caminho_estado("globo-df", tmp_path).write_text(json.dumps({"pid": morto.pid, "fecha_em": 0}))
    assert not sessao.ler_estado("globo-df", tmp_path).aberta
    assert sessao.fechar("globo-df", tmp_path) is False
    assert not sessao.caminho_estado("globo-df", tmp_path).exists()


def test_fechar_pede_para_a_sessao_sair(tmp_path):
    aberta = subprocess.Popen(["sleep", "30"])
    try:
        sessao.caminho_estado("globo-df", tmp_path).write_text(
            json.dumps({"pid": aberta.pid, "fecha_em": time.time() + 600, "porta": 9222})
        )
        e = sessao.ler_estado("globo-df", tmp_path)
        assert e.aberta and e.porta == 9222
        assert sessao.fechar("globo-df", tmp_path, espera_s=0.5) is True
        assert aberta.wait(5) is not None
    finally:
        aberta.kill()


def test_porta_ocupada_recusa_antes_de_abrir(tmp_path):
    import socket

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        s.listen()
        porta = s.getsockname()[1]
        with pytest.raises(sessao.ResolveError, match="--porta"):
            sessao.abrir("globo-df", "", tmp_path, porta=porta, abrir_playwright=lambda: None)


# ── comando ──

def _canais(tmp_path, *fontes):
    caminho = tmp_path / "channels.yaml"
    caminho.write_text(yaml.safe_dump({"sources": list(fontes)}))
    return str(caminho)


def test_cli_abrir_usa_a_pagina_do_canal_da_conta(tmp_path, capsys):
    channels = _canais(tmp_path, {**NAV, "slug": "tv-band", "id": 2, "conta": "band",
                                  "pagina_url": "https://band.exemplo"}, NAV)
    chamadas = []
    rc = cli._comando_sessao(
        cli._montar_parser().parse_args(["sessao", "abrir", "globo-df", "--channels", channels, "--porta", "9333"]),
        raiz=tmp_path, abrir=lambda conta, url, raiz, **kw: chamadas.append((conta, url, kw)),
    )
    assert rc == 0
    assert chamadas == [("globo-df", "https://globoplay.exemplo/ao-vivo", {"porta": 9333, "duracao_s": 900})]
    saida = capsys.readouterr().out
    assert "ssh -L 9333:127.0.0.1:9333" in saida and "chrome://inspect" in saida


def test_cli_abrir_sem_canal_avisa_e_abre_vazio(tmp_path, capsys):
    chamadas = []
    rc = cli._comando_sessao(
        cli._montar_parser().parse_args(["sessao", "abrir", "record", "--channels", str(tmp_path / "nao.yaml")]),
        raiz=tmp_path, abrir=lambda conta, url, raiz, **kw: chamadas.append(url),
    )
    assert rc == 0 and chamadas == [""]
    assert "--url" in capsys.readouterr().out


def test_cli_recusa_conta_com_caminho(tmp_path):
    args = cli._montar_parser().parse_args(["sessao", "estado", "../etc"])
    assert cli._comando_sessao(args, raiz=tmp_path) == 1


def test_cli_estado(tmp_path, capsys):
    (tmp_path / "globo-df").mkdir()
    (tmp_path / "globo-df" / "Cookies").write_text("x")
    cli._comando_sessao(cli._montar_parser().parse_args(["sessao", "estado", "globo-df"]), raiz=tmp_path)
    saida = capsys.readouterr().out
    assert "sessão fechada" in saida and "perfil usado pela última vez" in saida


# ── Chromium de verdade ──

def _avaliar(porta: int, expressao: str):
    """Roda `expressao` na aba pela depuração remota (como o DevTools do `chrome://inspect` faria)."""
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        navegador = p.chromium.connect_over_cdp(f"http://127.0.0.1:{porta}")
        try:
            pagina = next(pg for c in navegador.contexts for pg in c.pages)
            return pagina.evaluate(expressao)
        finally:
            navegador.close()


def test_abrir_de_verdade_expoe_depuracao_so_local_e_trava_a_conta(tmp_path):
    from test_navegador import _chromium_disponivel

    erro = _chromium_disponivel()
    if erro:
        if os.environ.get("LUPA_TESTE_NAVEGADOR") == "obrigatorio":
            pytest.fail(f"Chromium indisponível: {erro}")
        pytest.skip(f"Chromium indisponível: {erro}")
    import socket

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        porta = s.getsockname()[1]
    visto: dict = {}

    def olhar():
        limite = time.monotonic() + 20
        while time.monotonic() < limite and "versao" not in visto:
            try:
                visto["versao"] = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{porta}/json/version").read())
                visto["alvos"] = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{porta}/json/list").read())
                visto["estado"] = sessao.ler_estado("globo-df", tmp_path)
                visto["pagina"] = _avaliar(porta, "({webdriver: navigator.webdriver, ua: navigator.userAgent, "
                                                  "idioma: navigator.language})")
                try:
                    with trava_da_conta("globo-df", tmp_path):
                        visto["trava"] = "livre"
                except ContaEmUso:
                    visto["trava"] = "ocupada"
            except OSError:
                time.sleep(0.2)

    t = threading.Thread(target=olhar)
    t.start()
    avisos = []
    sessao.abrir("globo-df", "data:text/html,<input type=password>", tmp_path, porta=porta, duracao_s=6,
                 avisar=avisos.append, esperar_trava_s=0)
    t.join()
    assert "Browser" in visto["versao"]
    # 0.3.43: a página não vê marca de automação nem "Headless" (o reCAPTCHA da Globo pedia o desafio sem
    # parar); no CI só há o shell, e o completo é conferido quando existe
    assert visto["pagina"]["webdriver"] is False
    assert "Headless" not in visto["pagina"]["ua"]
    assert visto["pagina"]["idioma"].startswith("pt")
    assert any(a["type"] == "page" and a.get("webSocketDebuggerUrl") for a in visto["alvos"])
    assert visto["estado"].aberta and visto["estado"].porta == porta
    assert visto["trava"] == "ocupada"
    assert not sessao.caminho_estado("globo-df", tmp_path).exists()  # fechou e limpou
    assert (tmp_path / "globo-df").is_dir()  # o perfil fica
    assert any("6 min" in a or "Fechando" in a for a in avisos)
    with trava_da_conta("globo-df", tmp_path):  # liberou
        pass
