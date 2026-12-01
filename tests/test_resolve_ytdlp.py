"""Linha de comando do yt-dlp — achado de campo 01/12/2026 (deno fora do PATH do systemd)."""

from __future__ import annotations

import pytest

from lupa_recorder.resolve.base import ResolveError
from lupa_recorder.resolve.ytdlp import comando_base_ytdlp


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
