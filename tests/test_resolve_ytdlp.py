"""Linha de comando do yt-dlp — achado de campo 01/12/2026 (deno fora do PATH do systemd)."""

from __future__ import annotations

import pytest

from lupa_recorder.resolve.base import ResolveError
from lupa_recorder.resolve.ytdlp import comando_base_ytdlp, resolve_youtube_urls_sync


def test_passa_o_deno_do_venv_explicito():
    achados = {"yt-dlp": "/opt/r/bin/yt-dlp", "deno": "/opt/r/bin/deno"}
    assert comando_base_ytdlp(achar=achados.get) == [
        "/opt/r/bin/yt-dlp",
        "--no-update",
        "--js-runtimes",
        "deno:/opt/r/bin/deno",
    ]


def test_sem_deno_ainda_tenta_sem_runtime():
    assert comando_base_ytdlp(achar={"yt-dlp": "/usr/bin/yt-dlp"}.get) == [
        "/usr/bin/yt-dlp",
        "--no-update",
    ]


def test_sem_ytdlp_e_erro_claro():
    with pytest.raises(ResolveError, match="yt-dlp não encontrado"):
        comando_base_ytdlp(achar=lambda _: None)


# ── só ao vivo (E1 do plano de renovação de link, 20/12/2026) ──


class _Saida:
    def __init__(self, stdout: str):
        self.stdout = stdout


def _rodar_devolvendo(*saidas: str):
    chamadas: list[list[str]] = []
    fila = list(saidas)

    def rodar(cmd, **_kwargs):
        chamadas.append(cmd)
        return _Saida(fila.pop(0))

    rodar.chamadas = chamadas
    return rodar


@pytest.fixture
def ytdlp_achado(monkeypatch):
    monkeypatch.setattr("lupa_recorder.resolve.ytdlp.comando_base_ytdlp", lambda: ["/r/bin/yt-dlp", "--no-update"])


def test_live_ao_vivo_devolve_video_e_audio(ytdlp_achado):
    rodar = _rodar_devolvendo("is_live\nhttps://v/video.m3u8\n", "is_live\nhttps://v/audio.m3u8\n")
    assert resolve_youtube_urls_sync("https://www.youtube.com/@SBT/live", "480p", rodar=rodar) == (
        "https://v/video.m3u8",
        "https://v/audio.m3u8",
    )
    assert rodar.chamadas[0][-7:-1] == [
        "-f", "bestvideo[height<=480]", "-O", "live_status", "-O", "url",
    ]
    audio = rodar.chamadas[1]
    assert audio[audio.index("-f") + 1] == "bestaudio"


@pytest.mark.parametrize(
    ("situacao", "trecho"),
    [
        ("not_live", "vídeo gravado"),
        ("is_upcoming", "agendada"),
        ("was_live", "já acabou"),
        ("post_live", "acabou há pouco"),
        ("outra_coisa", "'outra_coisa'"),
    ],
)
def test_o_que_nao_esta_ao_vivo_e_recusado_com_o_motivo(ytdlp_achado, situacao, trecho):
    rodar = _rodar_devolvendo(f"{situacao}\nhttps://v/video.mp4\n")
    with pytest.raises(ResolveError, match="não está ao vivo agora") as erro:
        resolve_youtube_urls_sync("https://www.youtube.com/watch?v=abc", rodar=rodar)
    assert trecho in str(erro.value)
    assert len(rodar.chamadas) == 1  # nem pede o áudio


def test_saida_vazia_e_erro_de_live_fora_do_ar(ytdlp_achado):
    with pytest.raises(ResolveError, match="live fora do ar"):
        resolve_youtube_urls_sync("https://www.youtube.com/@SBT/live", rodar=_rodar_devolvendo(""))
