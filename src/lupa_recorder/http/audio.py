"""Só o áudio de um bloco, para a transcrição ao vivo (`lupa-transcricao-aovivo`).

A máquina de transcrição só usa o som, mas baixava o bloco inteiro com o vídeo: ~40 MB por bloco de 4 min de
TV para ~1–4 MB de áudio. Aqui o ffmpeg copia só a faixa de áudio do arquivo, sem recodificar (o mesmo som,
a mesma hora), num Matroska (`.mka`), que aceita qualquer codec (AAC, MP2, MP3...). A hora zero do áudio é o
começo do arquivo, como no bloco inteiro.

Usado pelo gravador (`/v1/audio/<fonte>/<dia>/<HHMMSS>.mka`, o arquivo do bloco no disco) e pelo leitor do
legado (`/v1/audio/<fonte>/<dia>/<AAAAMMDDHHMMSS>.mka`, o MP4/MP3 do legado), com o mesmo token de escopo do
dia das outras rotas do bloco."""

from __future__ import annotations

import subprocess
from pathlib import Path

from lupa_recorder.ferramentas import localizar

AUDIO_TIMEOUT_S = 60
SEM_AUDIO = "bloco sem faixa de áudio"


def comando_audio(ffmpeg: str, arquivo: Path) -> list[str]:
    return [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-i", str(arquivo),
            "-map", "0:a:0", "-vn", "-sn", "-dn", "-c", "copy", "-f", "matroska", "pipe:1"]


def extrair_audio(arquivo: Path, *, rodar=None) -> tuple[bytes, str]:
    """→ (o áudio em Matroska, "") ou (b"", o motivo da falha)."""
    rodar = rodar or subprocess.run
    ffmpeg = localizar("ffmpeg")
    if not ffmpeg:
        return b"", "ffmpeg não encontrado"
    try:
        r = rodar(comando_audio(ffmpeg, arquivo), capture_output=True, timeout=AUDIO_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        return b"", f"ffmpeg passou de {AUDIO_TIMEOUT_S} s"
    except OSError as exc:
        return b"", str(exc)
    erro = (r.stderr or b"").decode("utf-8", errors="replace").strip()
    if r.returncode != 0 or not r.stdout:
        if "matches no streams" in erro:
            return b"", SEM_AUDIO
        return b"", erro[-300:] or f"ffmpeg saiu com {r.returncode}"
    return r.stdout, ""
