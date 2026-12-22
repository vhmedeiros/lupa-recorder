"""Servidor HTTP local rodando de verdade num socket efêmero — bate nele com http.client."""

from __future__ import annotations

import http.client
import json
import shutil
import subprocess
import threading
from datetime import date
from urllib.parse import urljoin

import pytest

from lupa_recorder.http.app import ESCOPO_AO_VIVO, encerrar_servidores, iniciar_servidores
from lupa_recorder.http.auth import assinar_url, query_escopo_assinada

SEGREDO = "segredo-de-teste-com-mais-de-16-chars"
HOJE = date.today().isoformat()


def _req(srv, metodo, caminho, *, corpo=None, headers=None):
    host, porta = srv.server_address
    conn = http.client.HTTPConnection(host, porta, timeout=5)
    try:
        conn.request(metodo, caminho, body=corpo, headers=headers or {})
        resp = conn.getresponse()
        return resp.status, {k.lower(): v for k, v in resp.getheaders()}, resp.read()
    finally:
        conn.close()


def _assinado(caminho: str) -> str:
    """Token de path — status/probe."""
    return assinar_url(SEGREDO, caminho, ttl_s=3600)


def _q(slug: str, data: str) -> str:
    """Token de escopo (fonte, dia) — play/seg/thumbs."""
    return query_escopo_assinada(SEGREDO, slug, data, ttl_s=3600)


def _play(slug: str, data: str) -> str:
    return f"/v1/play/{slug}/{data}.m3u8?{_q(slug, data)}"


def _seg(slug: str, data: str, hhmmss: str) -> str:
    return f"/v1/seg/{slug}/{data}/{hhmmss}.ts?{_q(slug, data)}"


def _thumbs(slug: str, resto: str) -> str:
    data = resto.split("/")[0].removesuffix(".vtt")
    return f"/v1/thumbs/{slug}/{resto}?{_q(slug, data)}"


# ── player e health (sem auth) ───────────────────────────────────────────────


def test_player_serve_html_sem_token(servidor):
    status, headers, corpo = _req(servidor, "GET", "/v1/player")

    assert status == 200
    assert headers["content-type"].startswith("text/html")
    texto = corpo.decode()
    assert "<video" in texto and "hls.js" in texto
    assert headers["access-control-allow-origin"] == "*"
    # 0.3.19: versão exata com conferência do arquivo, e só a playlist desta máquina
    assert "hls.js@1.7.4/" in texto and 'integrity="sha384-' in texto and 'crossorigin="anonymous"' in texto
    assert "hls.js@1/" not in texto and "recusado: só playlist desta máquina" in texto


def test_health_responde_sem_token(servidor):
    status, headers, corpo = _req(servidor, "GET", "/v1/health")

    assert status in (200, 503)  # 503 se faltar ffmpeg no PATH — ambos são "vivo"
    dados = json.loads(corpo)
    assert dados["status"] in ("ok", "degraded")
    assert "uptime_s" in dados
    assert "doctor" in dados  # último resultado do timer systemd (null se nunca rodou)
    assert headers["content-type"].startswith("application/json")


def test_health_reporta_ultimo_doctor(contexto):
    # o timer systemd roda `doctor`, que grava um evento kind="doctor" no catálogo;
    # o /v1/health devolve a linha mais recente
    import threading

    from lupa_recorder.catalog.db import conectar
    from lupa_recorder.catalog.models import Event, registrar_evento
    from lupa_recorder.http.app import criar_servidor

    conn = conectar(contexto.caminho_catalogo)
    registrar_evento(conn, Event(kind="doctor", message="doctor: verde — 9 ok, 2 aviso(s)"))
    conn.close()

    srv = criar_servidor(contexto, "127.0.0.1", 0)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        _, _, corpo = _req(srv, "GET", "/v1/health")
        assert json.loads(corpo)["doctor"] == "doctor: verde — 9 ok, 2 aviso(s)"
    finally:
        srv.shutdown()
        srv.server_close()
        t.join(timeout=5)


def test_cors_liberado_em_toda_resposta(servidor):
    # o Estúdio/hls.js buscam de outra origem — sem isso o browser bloqueia tudo
    for metodo, caminho in [("GET", "/v1/health"), ("GET", "/v1/status"), ("OPTIONS", "/v1/seg/x/y")]:
        status, headers, _ = _req(servidor, metodo, caminho)
        assert headers["access-control-allow-origin"] == "*", (metodo, caminho, status)
    status_opt, headers_opt, _ = _req(servidor, "OPTIONS", "/v1/play/radio-x/2020-01-01.m3u8")
    assert status_opt == 204
    assert "Range" in headers_opt["access-control-allow-headers"]


# ── auth ─────────────────────────────────────────────────────────────────────


def test_status_sem_token_da_401(servidor):
    status, _, _ = _req(servidor, "GET", "/v1/status")
    assert status == 401


def test_status_com_token_ok(servidor):
    status, _, corpo = _req(servidor, "GET", _assinado("/v1/status"))

    assert status == 200
    dados = json.loads(corpo)
    assert dados["volumes"]["acervo"]["total"] > 0
    slugs = {f["slug"] for f in dados["fontes"]}
    assert slugs == {"radio-x", "tv-y"}
    radio = next(f for f in dados["fontes"] if f["slug"] == "radio-x")
    assert radio["segmentos"] == 3


# ── playlist ─────────────────────────────────────────────────────────────────


def test_play_dia_corrente_e_event(servidor):
    status, headers, corpo = _req(servidor, "GET", _play("radio-x", HOJE))

    assert status == 200
    assert headers["content-type"] == "application/vnd.apple.mpegurl"
    texto = corpo.decode()
    assert texto.startswith("#EXTM3U")
    assert "#EXT-X-PLAYLIST-TYPE:EVENT" in texto
    assert "#EXT-X-ENDLIST" not in texto
    assert texto.count("#EXTINF:") == 3
    # segmentos vêm assinados e RELATIVOS (funcionam atrás do repasse /rec/<gravador>/)
    assert "../../seg/radio-x/" in texto and "e=" in texto
    assert "\n/v1/" not in texto


def test_play_dia_passado_e_vod_com_endlist(servidor):
    status, _, corpo = _req(servidor, "GET", _play("radio-x", "2020-01-01"))

    assert status == 200
    texto = corpo.decode()
    assert "#EXT-X-PLAYLIST-TYPE:VOD" in texto
    assert texto.rstrip().endswith("#EXT-X-ENDLIST")


def test_play_fonte_desconhecida_da_404(servidor):
    status, _, _ = _req(servidor, "GET", _play("nao-existe", HOJE))
    assert status == 404


# ── segmentos + Range ────────────────────────────────────────────────────────


def _primeiro_segmento_url(servidor) -> str:
    url_playlist = _play("radio-x", HOJE)
    _, _, corpo = _req(servidor, "GET", url_playlist)
    for linha in corpo.decode().splitlines():
        if linha and not linha.startswith("#"):
            return urljoin(url_playlist, linha)  # como o player resolve
    raise AssertionError("playlist sem segmento")


def test_segmento_inteiro(servidor):
    url = _primeiro_segmento_url(servidor)
    status, headers, corpo = _req(servidor, "GET", url)

    assert status == 200
    assert headers["content-type"] == "video/mp2t"
    assert headers["accept-ranges"] == "bytes"
    assert int(headers["content-length"]) == len(corpo)
    assert corpo == b"MPEGTS-FAKE" * 100


def test_segmento_com_range(servidor):
    url = _primeiro_segmento_url(servidor)
    status, headers, corpo = _req(servidor, "GET", url, headers={"Range": "bytes=0-9"})

    assert status == 206
    assert corpo == (b"MPEGTS-FAKE" * 100)[:10]
    assert headers["content-range"].startswith("bytes 0-9/")
    assert headers["content-length"] == "10"


def test_segmento_range_invalido_da_416(servidor):
    url = _primeiro_segmento_url(servidor)
    status, headers, _ = _req(servidor, "GET", url, headers={"Range": "bytes=999999-"})

    assert status == 416
    assert headers["content-range"].startswith("bytes */")


def test_segmento_inexistente_da_404(servidor):
    status, _, _ = _req(servidor, "GET", _seg("radio-x", HOJE, "235900"))
    assert status == 404


# ── miniaturas ───────────────────────────────────────────────────────────────


def test_vtt_do_dia_assina_as_urls_das_imagens(servidor):
    # URL canônica sem pasta do dia — o servidor traduz pra {data}/{data}.vtt no disco
    status, headers, corpo = _req(servidor, "GET", _thumbs("tv-y", f"{HOJE}.vtt"))

    assert status == 200
    assert headers["content-type"].startswith("text/vtt")
    texto = corpo.decode()
    assert texto.startswith("WEBVTT")
    # cada URL de imagem no VTT sai assinada (?e=&s= antes do #fragment), senão o player
    # toma 401 em toda imagem da filmstrip
    linha_img = next(ln for ln in texto.splitlines() if "sprites/" in ln)
    assert not linha_img.startswith("/")  # relativa — funciona atrás do repasse da Lupa
    assert "?e=" in linha_img and "&s=" in linha_img
    assert linha_img.index("?e=") < linha_img.index("#")  # query antes do fragment

    # e a URL assinada, resolvida como o player resolve, realmente serve o sprite
    url_sprite = urljoin(_thumbs("tv-y", f"{HOJE}.vtt"), linha_img.split("#")[0])
    status_img, headers_img, _ = _req(servidor, "GET", url_sprite)
    assert status_img == 200
    assert headers_img["content-type"] == "image/jpeg"


def test_sprite_de_hora(servidor):
    status, headers, corpo = _req(servidor, "GET", _thumbs("tv-y", f"{HOJE}/sprites/00.jpg"))

    assert status == 200
    assert headers["content-type"] == "image/jpeg"
    assert corpo.startswith(b"\xff\xd8\xff")


def test_thumbs_com_componente_traversal_da_400(servidor):
    status, _, _ = _req(servidor, "GET", _thumbs("tv-y", "a/../b.jpg"))
    assert status == 400


# ── probe / rotas adiadas ────────────────────────────────────────────────────


def test_probe_sem_token_da_401(servidor):
    status, _, _ = _req(servidor, "POST", "/v1/probe", corpo=b'{"url":"http://x"}')
    assert status == 401


def test_probe_com_token_usa_probe_fn(servidor):
    status, _, corpo = _req(
        servidor,
        "POST",
        _assinado("/v1/probe"),
        corpo=json.dumps({"url": "http://exemplo/stream", "sem_captura": True}).encode(),
        headers={"Content-Type": "application/json"},
    )

    assert status == 200
    dados = json.loads(corpo)
    assert dados["url"] == "http://exemplo/stream"
    assert dados["protocolo_detectado"] == "hls"
    assert "cadastro_sugerido" in dados


def test_probe_sem_url_da_400(servidor):
    status, _, _ = _req(servidor, "POST", _assinado("/v1/probe"), corpo=b"{}")
    assert status == 400


def test_scan_e_clip_dao_501(servidor):
    assert _req(servidor, "POST", _assinado("/v1/scan"), corpo=b"{}")[0] == 501
    assert _req(servidor, "POST", _assinado("/v1/clip"), corpo=b"{}")[0] == 501


# ── bind ─────────────────────────────────────────────────────────────────────


def test_iniciar_servidores_nunca_bind_0000(contexto):
    contexto.config.agent.http.port = 0  # porta efêmera — não colide com serviço real
    servidores = iniciar_servidores(contexto)  # ambiente de teste: bind_tailnet = false
    try:
        assert len(servidores) == 1
        assert servidores[0].server_address[0] == "127.0.0.1"
    finally:
        encerrar_servidores(servidores)


def test_encerrar_servidores_retorna_sem_travar(contexto):
    contexto.config.agent.http.port = 0
    antes = threading.active_count()
    servidores = iniciar_servidores(contexto)
    assert threading.active_count() > antes  # subiu a thread do serve_forever
    encerrar_servidores(servidores)


# ── resumo do dia (barra do Estúdio) ─────────────────────────────────────────


def test_dia_resume_cobertura(servidor):
    url = f"/v1/day/radio-x/{HOJE}.json?{_q('radio-x', HOJE)}"
    status, headers, corpo = _req(servidor, "GET", url)

    assert status == 200
    dados = json.loads(corpo)
    assert dados["segmentos"] == 3
    assert len(dados["runs"]) == 1  # 00:00, 00:04, 00:08 — contínuos
    assert dados["gaps"] == []
    assert dados["kind"] == "radio"


def test_dia_exige_token_do_proprio_dia(servidor):
    url = f"/v1/day/radio-x/{HOJE}.json?{_q('radio-x', '2020-01-01')}"
    status, _, _ = _req(servidor, "GET", url)
    assert status == 401


# ── ao vivo ──────────────────────────────────────────────────────────────────


def _q_ao_vivo(slug: str) -> str:
    return query_escopo_assinada(SEGREDO, slug, ESCOPO_AO_VIVO, ttl_s=3600)


def test_ao_vivo_playlist_ecoa_token_nos_segmentos(servidor):
    url = f"/v1/live/radio-x/index.m3u8?{_q_ao_vivo('radio-x')}"
    status, headers, corpo = _req(servidor, "GET", url)

    assert status == 200
    assert headers["content-type"] == "application/vnd.apple.mpegurl"
    assert headers["cache-control"] == "no-store"
    linhas = [ln for ln in corpo.decode().splitlines() if ln and not ln.startswith("#")]
    assert linhas and all(ln.startswith(("7.ts?e=", "8.ts?e=")) for ln in linhas)

    status_seg, headers_seg, corpo_seg = _req(servidor, "GET", urljoin(url, linhas[0]))
    assert status_seg == 200
    assert headers_seg["content-type"] == "video/mp2t"
    assert corpo_seg == b"LIVE-TS"


def test_ao_vivo_nao_aceita_token_de_dia(servidor):
    """Token de um dia de acervo não abre o ao vivo (escopos distintos)."""
    status, _, _ = _req(servidor, "GET", f"/v1/live/radio-x/index.m3u8?{_q('radio-x', HOJE)}")
    assert status == 401


def test_ao_vivo_sem_ffmpeg_rodando_da_404(servidor):
    status, _, _ = _req(servidor, "GET", f"/v1/live/tv-y/index.m3u8?{_q_ao_vivo('tv-y')}")
    assert status == 404


def test_conexao_parada_e_fechada(servidor, monkeypatch):
    """0.3.20: sem limite, uma conexão aberta e esquecida prendia uma thread do servidor para sempre."""
    import socket
    import time

    from lupa_recorder.http.app import _HandlerHttp

    assert _HandlerHttp.timeout == 60
    monkeypatch.setattr(_HandlerHttp, "timeout", 0.5)
    with socket.create_connection(servidor.server_address, timeout=5) as s:
        inicio = time.monotonic()
        assert s.recv(1024) == b""  # o servidor fecha sem que nada tenha sido enviado
        assert time.monotonic() - inicio < 3


def test_run_nao_escreve_link_assinado_no_log():
    """0.3.20: o `run` imprimia um link assinado (24 h) por canal, guardado no journal."""
    import inspect

    from lupa_recorder import cli

    fonte = inspect.getsource(cli._supervisionar_todas_as_fontes)
    assert "assinada(" not in fonte and "sign-url.py" in fonte


# ── só o áudio do bloco (transcrição ao vivo) ────────────────────────────────


def _audio_url(servidor) -> str:
    seg = _primeiro_segmento_url(servidor)  # .../v1/seg/radio-x/<dia>/<HHMMSS>.ts?<token>
    caminho, query = seg.split("?", 1)
    return caminho.replace("/v1/seg/", "/v1/audio/").removesuffix(".ts") + ".mka?" + query


def test_audio_do_bloco_sem_o_video(servidor, monkeypatch):
    import subprocess

    from lupa_recorder.http import audio

    pedidos = []

    def rodar(cmd, **_):
        pedidos.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout=b"MKA-AUDIO", stderr=b"")

    monkeypatch.setattr(audio, "localizar", lambda nome: "/usr/bin/ffmpeg")
    monkeypatch.setattr(audio.subprocess, "run", rodar)
    status, headers, corpo = _req(servidor, "GET", _audio_url(servidor))

    assert status == 200 and corpo == b"MKA-AUDIO"
    assert headers["content-type"] == "video/mp2t"
    assert cmd_formato(pedidos[0]) == "mpegts"  # 0.3.39: o Matroska recusa o AAC do .ts
    cmd = pedidos[0]
    assert cmd[cmd.index("-map") + 1] == "0:a:0" and "-vn" in cmd
    assert cmd[cmd.index("-c") + 1] == "copy"  # sem recodificar: o mesmo som, a mesma hora
    assert cmd[cmd.index("-i") + 1].endswith(".ts")


def cmd_formato(cmd):
    return cmd[cmd.index("-f") + 1]


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="sem ffmpeg nesta máquina")
@pytest.mark.parametrize("codec", ["aac", "mp2"])
def test_extrair_audio_de_verdade_de_um_ts_de_tv(tmp_path, monkeypatch, codec):
    # o defeito da 0.3.30 a 0.3.38 passava nos testes com subprocesso falso: aqui, o ffmpeg de verdade
    from lupa_recorder.http import audio

    bloco = tmp_path / "120000.ts"
    subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-f", "lavfi", "-i", "testsrc=size=160x120:rate=10",
                    "-f", "lavfi", "-i", "sine=f=440:sample_rate=44100", "-t", "3", "-c:v", "mpeg2video",
                    "-c:a", codec, "-f", "mpegts", str(bloco)], check=True)
    monkeypatch.setattr(audio, "localizar", lambda nome: shutil.which(nome))
    dados, erro = audio.extrair_audio(bloco)
    assert erro == "" and len(dados) > 10_000
    assert dados[0] == 0x47  # MPEG-TS


def test_audio_de_bloco_sem_som_da_404(servidor, monkeypatch):
    import subprocess

    from lupa_recorder.http import audio

    monkeypatch.setattr(audio, "localizar", lambda nome: "/usr/bin/ffmpeg")
    monkeypatch.setattr(audio.subprocess, "run", lambda cmd, **_: subprocess.CompletedProcess(
        cmd, 1, stdout=b"", stderr=b"Stream map '0:a:0' matches no streams."))
    status, _, corpo = _req(servidor, "GET", _audio_url(servidor))
    assert status == 404 and "sem faixa de áudio" in json.loads(corpo)["error"]


def test_audio_exige_token_e_bloco_que_existe(servidor):
    url = _audio_url(servidor)
    assert _req(servidor, "GET", url.split("?")[0])[0] == 401
    assert _req(servidor, "GET", f"/v1/audio/radio-x/{HOJE}/235959.mka?{_q('radio-x', HOJE)}")[0] == 404
    # a chave longa é do leitor do legado: no gravador, não existe
    assert _req(servidor, "GET", f"/v1/audio/radio-x/{HOJE}/20200101120000.mka?{_q('radio-x', HOJE)}")[0] == 404


def test_extrair_audio_sem_ffmpeg_e_com_erro(tmp_path, monkeypatch):
    import subprocess

    from lupa_recorder.http import audio

    monkeypatch.setattr(audio, "localizar", lambda nome: None)
    assert audio.extrair_audio(tmp_path / "x.ts") == (b"", "ffmpeg não encontrado")
    monkeypatch.setattr(audio, "localizar", lambda nome: "ffmpeg")

    def demora(cmd, **_):
        raise subprocess.TimeoutExpired(cmd, 60)

    assert audio.extrair_audio(tmp_path / "x.ts", rodar=demora)[1].startswith("ffmpeg passou")
    falha = audio.extrair_audio(tmp_path / "x.ts", rodar=lambda cmd, **_: subprocess.CompletedProcess(
        cmd, 1, stdout=b"", stderr=b"x.ts: Invalid data found when processing input"))
    assert falha == (b"", "x.ts: Invalid data found when processing input")
