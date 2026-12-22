"""Só o áudio de um bloco, para a transcrição ao vivo (`lupa-transcricao-aovivo`).

A máquina de transcrição só usa o som, mas baixava o bloco inteiro com o vídeo: ~40 MB por bloco de 4 min de
TV para ~1–4 MB de áudio. Aqui o ffmpeg copia só a faixa de áudio do arquivo, sem recodificar (o mesmo som,
a mesma hora), num MPEG-TS só com o som. A hora zero do áudio é o começo do arquivo, como no bloco inteiro.

Até a 0.3.38 a saída era Matroska, e ela **nunca funcionou com o AAC dentro do `.ts`** (toda TV e toda rádio
em AAC): o ffmpeg 5.1 do Debian e o 9 recusam com "Error parsing AAC extradata", e a transcrição ao vivo
baixava o bloco inteiro em seguida (1.207 falhas no SBT e 741 no Canal Gov entre 20 e 22/12/2026). Só o MP3
e o MP4 do leitor passavam. O MPEG-TS aceita os três (~20% maior que o Matroska), e o `decode_audio` do
faster-whisper lê pelo conteúdo. O nome `.mka` da rota ficou, porque é o que a transcrição ao vivo pede.

Usado pelo gravador (`/v1/audio/<fonte>/<dia>/<HHMMSS>.mka`, o arquivo do bloco no disco) e pelo leitor do
legado (`/v1/audio/<fonte>/<dia>/<AAAAMMDDHHMMSS>.mka`, o MP4/MP3 do legado), com o mesmo token de escopo do
dia das outras rotas do bloco."""

from __future__ import annotations

import subprocess
from pathlib import Path

from lupa_recorder.ferramentas import localizar

AUDIO_TIMEOUT_S = 60
SEM_AUDIO = "bloco sem faixa de áudio"
TIPO_AUDIO = "video/mp2t"  # MPEG-TS só com o som


def comando_audio(ffmpeg: str, arquivo: Path) -> list[str]:
    return [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-i", str(arquivo),
            "-map", "0:a:0", "-vn", "-sn", "-dn", "-c", "copy", "-f", "mpegts", "pipe:1"]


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
