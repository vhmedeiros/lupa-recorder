"""Onde achar os binários externos (`yt-dlp`, `deno`, `ffmpeg`, `ffprobe`).

`yt-dlp` e `deno` vêm do `uv.lock` (versão fixa) e moram no `bin/` do venv da release
(`/opt/lupa-recorder/current/bin/`). Sob o systemd esse diretório **não está no PATH** — por
isso o `shutil.which` sozinho achava o `/usr/local/bin/yt-dlp` baixado à mão pelo bootstrap
antigo (achado de campo 01/12/2026: parado em 2026.08.19, sem deno, YouTube quebrado por 3
meses). Ordem de busca: venv do próprio processo primeiro, PATH depois — `ffmpeg`/`ffprobe`
continuam vindo do apt, via PATH.
"""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path


def localizar(nome: str) -> str | None:
    no_venv = Path(sys.executable).parent / nome
    if no_venv.is_file() and os.access(no_venv, os.X_OK):
        return str(no_venv)
    return shutil.which(nome)
