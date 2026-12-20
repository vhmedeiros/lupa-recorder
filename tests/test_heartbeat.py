"""Heartbeat para a Lupa (MVP 20/12, A3) — montagem do payload, envio e o loop."""

from __future__ import annotations

import asyncio
import io
import json
import urllib.error
from datetime import date, datetime

import pytest
from conftest import criar_segmento
from pydantic import ValidationError

from lupa_recorder.catalog.db import conectar
from lupa_recorder.catalog.models import SegmentState
from lupa_recorder.config import LupaConfig
from lupa_recorder.sync import heartbeat

HOJE = date.today().isoformat()


def test_lupa_config_valida_url_e_chave():
    cfg = LupaConfig(url="https://lupanews.app.br/", recorder_key="lrk_" + "x" * 40)
    assert cfg.url == "https://lupanews.app.br"
    with pytest.raises(ValidationError):
        LupaConfig(url="lupanews.app.br", recorder_key="lrk_" + "x" * 40)
    with pytest.raises(ValidationError):
        LupaConfig(url="https://x", recorder_key="curta")


def test_payload_espelha_fontes_com_ultimo_segmento_e_fuso(ambiente):
    cfg, data_root, system_root = ambiente
    conn = conectar(system_root / "c.sqlite3")
    criar_segmento(conn, data_root, "radio-x", f"{HOJE}T10:00:00")
    criar_segmento(conn, data_root, "radio-x", f"{HOJE}T10:04:00")
    criar_segmento(conn, data_root, "radio-x", "2020-01-01T10:00:00")
    criar_segmento(conn, data_root, "radio-x", f"{HOJE}T10:08:00", state=SegmentState.purged)

    p = heartbeat.montar_payload(cfg, conn, {"radio-x": "rodando"}, versao_ffmpeg="5.1.9", offset_ms=2)

    assert p["ffmpeg_version"] == "5.1.9" and p["clock_offset_ms"] == 2
    assert p["disco_acervo"]["total"] > 0
    radio = next(f for f in p["fontes"] if f["slug"] == "radio-x")
    assert radio["estado"] == "rodando"
    assert radio["segmentos_hoje"] == 2  # purgado não conta
    assert datetime.fromisoformat(radio["ultimo_segmento_em"]).tzinfo is not None
    assert radio["ultimo_segmento_em"].startswith(f"{HOJE}T10:04:00")
    tv = next(f for f in p["fontes"] if f["slug"] == "tv-y")
    assert tv["ultimo_segmento_em"] is None and tv["segmentos_hoje"] == 0
    conn.close()


def test_enviar_manda_chave_no_header():
    capturado = {}

    class Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def abrir(req, timeout):
        capturado["url"] = req.full_url
        capturado["chave"] = req.get_header("X-recorder-key")
        capturado["corpo"] = json.loads(req.data)
        return Resp(b'{"ok": true}')

    resp = heartbeat.enviar("https://lupa", "lrk_abc", {"fontes": []}, abrir=abrir)
    assert resp == {"ok": True}
    assert capturado["url"] == "https://lupa/api/recorders/me/heartbeat"
    assert capturado["chave"] == "lrk_abc"


async def test_loop_sem_secao_lupa_nao_faz_nada(ambiente):
    cfg, *_ = ambiente
    stop = asyncio.Event()
    await asyncio.wait_for(heartbeat.executar_loop(cfg, None, dict, stop), timeout=2)


async def test_loop_sobrevive_a_falha_de_rede(ambiente, monkeypatch):
    cfg, *_ = ambiente
    cfg.agent.lupa = LupaConfig(url="https://lupa", recorder_key="lrk_" + "x" * 40)
    monkeypatch.setattr(heartbeat, "_versao_ffmpeg", lambda: "")
    monkeypatch.setattr(heartbeat, "_offset_relogio_ms", lambda: None)
    stop = asyncio.Event()
    envios = []

    def enviar(url, chave, payload):
        envios.append(payload)
        if len(envios) == 1:
            raise urllib.error.URLError("rede fora")
        return {"ok": True}

    async def sleep(_s):
        if len(envios) >= 2:
            stop.set()

    await asyncio.wait_for(
        heartbeat.executar_loop(cfg, None, lambda: {}, stop, enviar_fn=enviar, sleep=sleep), timeout=5
    )
    assert len(envios) == 2  # a falha não matou o loop


def test_payload_leva_a_saude_e_os_problemas_de_cada_canal(ambiente):
    """0.3.8: dados para a tela Gravadores da Lupa. Sem coletor (leitor), nada muda."""
    cfg, _, _ = ambiente
    saude = {
        "maquina": {"cpu_pct": 12.5}, "acervo": {"eventos": 3}, "doctor": None,
        "fontes": {"radio-x": {"reinicios_24h": 2, "forcados_24h": 1, "ultimo_erro": None}},
    }
    p = heartbeat.montar_payload(cfg, None, {}, saude=saude)
    assert p["saude"] == {"maquina": {"cpu_pct": 12.5}, "acervo": {"eventos": 3}, "doctor": None}
    fontes = {f["slug"]: f for f in p["fontes"]}
    assert fontes["radio-x"]["problemas"]["reinicios_24h"] == 2
    assert fontes["tv-y"]["problemas"] is None  # canal sem problema nenhum

    sem = heartbeat.montar_payload(cfg, None, {})
    assert "saude" not in sem and "problemas" not in sem["fontes"][0]


def test_payload_leva_a_situacao_do_link_so_de_quem_tem(ambiente):
    cfg, _, _ = ambiente
    situacao = {"resolvedor": "yt_dlp", "renovado_em": "2026-12-20T10:00:00-03:00", "falhas_seguidas": 0}
    p = heartbeat.montar_payload(cfg, None, {}, links={"tv-y": situacao})
    fontes = {f["slug"]: f for f in p["fontes"]}
    assert fontes["tv-y"]["link"] == situacao
    assert "link" not in fontes["radio-x"]
