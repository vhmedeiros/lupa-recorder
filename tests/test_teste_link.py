"""Teste do link novo antes da troca (0.3.32, E3 do plano de renovação de link)."""

from __future__ import annotations

import io
import urllib.error

import pytest

from lupa_recorder.config import SourceConfig
from lupa_recorder.resolve.base import ResolvedInput, ResolveError
from lupa_recorder.resolve.teste_link import AGENTE_PADRAO
from lupa_recorder.resolve.teste_link import (
    testar_link as checar,  # "test…" seria coletado pelo pytest
)

HLS = SourceConfig(id=1, slug="tv", kind="tv", protocol="hls", url="https://x/live.m3u8")
RADIO = SourceConfig(id=2, slug="radio", kind="radio", protocol="http", url="http://x/stream")
PLACA = SourceConfig(id=3, slug="placa", kind="tv", protocol="v4l2", video_device="/dev/video0",
                     archive_profile="x264-720p")


class _Resposta(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _abrir(corpo: bytes = b"", erro: Exception | None = None, pedidos: list | None = None):
    def abrir(req, timeout):
        if pedidos is not None:
            pedidos.append(req)
        if erro is not None:
            raise erro
        return _Resposta(corpo)

    return abrir


def test_playlist_hls_passa_e_usa_os_cabecalhos_do_link():
    pedidos: list = []
    checar(
        ResolvedInput(urls=["https://x/a.m3u8"], headers={"Referer": "https://site/"}),
        HLS,
        abrir=_abrir(b"#EXTM3U\n#EXT-X-VERSION:3\n", pedidos=pedidos),
    )
    req = pedidos[0]
    assert req.get_header("Referer") == "https://site/"
    assert req.get_header("User-agent") == AGENTE_PADRAO


def test_user_agent_do_link_vence_o_padrao():
    pedidos: list = []
    checar(ResolvedInput(urls=["https://x"], headers={"User-Agent": "Mozilla/5.0"}), HLS,
                abrir=_abrir(b"#EXTM3U", pedidos=pedidos))
    assert pedidos[0].get_header("User-agent") == "Mozilla/5.0"


def test_youtube_testa_video_e_audio():
    yt = SourceConfig(id=4, slug="yt", kind="tv", protocol="youtube", url="https://youtube.com/@x/live",
                      url_resolver="yt_dlp")
    pedidos: list = []
    checar(ResolvedInput(urls=["https://v", "https://a"]), yt, abrir=_abrir(b"#EXTM3U", pedidos=pedidos))
    assert [p.full_url for p in pedidos] == ["https://v", "https://a"]


def test_hls_que_nao_e_playlist_e_recusado():
    with pytest.raises(ResolveError, match="#EXTM3U"):
        checar(ResolvedInput(urls=["https://x"]), HLS, abrir=_abrir(b"<html>login</html>"))


def test_http_erro_diz_o_codigo_sem_o_link():
    erro = urllib.error.HTTPError("https://x/token=SEGREDO", 403, "Forbidden", {}, None)
    with pytest.raises(ResolveError, match="HTTP 403") as exc:
        checar(ResolvedInput(urls=["https://x/token=SEGREDO"]), HLS, abrir=_abrir(erro=erro))
    assert "SEGREDO" not in str(exc.value)


def test_falha_de_rede_nao_leva_o_link():
    erro = urllib.error.URLError("https://cdn.exemplo/live.m3u8?token=SEGREDO recusou")
    with pytest.raises(ResolveError, match="não respondeu") as exc:
        checar(ResolvedInput(urls=["https://x"]), HLS, abrir=_abrir(erro=erro))
    assert "SEGREDO" not in str(exc.value)


def test_radio_precisa_mandar_algum_dado():
    checar(ResolvedInput(urls=["http://x/stream"]), RADIO, abrir=_abrir(b"\xff\xfb\x90"))
    with pytest.raises(ResolveError, match="nenhum dado"):
        checar(ResolvedInput(urls=["http://x/stream"]), RADIO, abrir=_abrir(b""))


def test_placa_nao_tem_o_que_testar():
    checar(ResolvedInput(urls=["/dev/video0"]), PLACA, abrir=_abrir(erro=AssertionError("não devia abrir")))
