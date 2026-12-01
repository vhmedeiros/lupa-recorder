"""`url_resolver=yt_dlp` — resolve as duas URLs (vídeo + áudio) de uma live do YouTube via
`yt-dlp -g`. Achado de campo da Fase 0 (canal SBT): lives normalmente não têm formato
combinado, então não dá pra usar uma URL só.

Esta é a mesma lógica usada pelo `lupa-recorder probe` (`probe.py` importa daqui — não
duplicar). Aqui ganha só o wrapper assíncrono que o supervisor usa.

Achados de campo de 01/12/2026:
- O YouTube passou a exigir um runtime de JavaScript (desafios resolvidos pelo `yt-dlp-ejs`).
  O deno vem do `uv.lock` e mora no venv, fora do PATH do systemd — então o caminho dele vai
  explícito em `--js-runtimes`.
- `--no-update`: quem avisa que o yt-dlp envelheceu é o `doctor`, não um WARNING misturado no
  stderr de cada resolução.
- Cadastre a fonte pela URL fixa da live do canal (`https://www.youtube.com/@canal/live`), não
  por `watch?v=<id>` — o ID muda quando a transmissão reinicia e a fonte morre em silêncio.
"""

from __future__ import annotations

import asyncio
import subprocess
from collections.abc import Callable

from lupa_recorder.config import SourceConfig
from lupa_recorder.ferramentas import localizar
from lupa_recorder.resolve.base import ResolvedInput, ResolveError


def comando_base_ytdlp(*, achar: Callable[[str], str | None] = localizar) -> list[str]:
    ytdlp = achar("yt-dlp")
    if not ytdlp:
        raise ResolveError("yt-dlp não encontrado (nem no venv da release, nem no PATH).")
    cmd = [ytdlp, "--no-update"]
    deno = achar("deno")
    if deno:
        cmd += ["--js-runtimes", f"deno:{deno}"]
    return cmd


def resolve_youtube_urls_sync(url: str, quality_profile: str = "480p") -> tuple[str, str]:
    base = comando_base_ytdlp()
    altura = quality_profile.rstrip("p") or "480"
    try:
        video = subprocess.run(
            [*base, "-g", "-f", f"bestvideo[height<={altura}]", url],
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        ).stdout.strip()
        audio = subprocess.run(
            [*base, "-g", "-f", "bestaudio", url],
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        ).stdout.strip()
    except subprocess.CalledProcessError as exc:
        raise ResolveError(f"yt-dlp falhou ao resolver {url}: {exc.stderr}") from exc
    except subprocess.TimeoutExpired as exc:
        raise ResolveError(f"yt-dlp demorou demais resolvendo {url}: {exc}") from exc
    if not video or not audio:
        raise ResolveError(f"yt-dlp não devolveu URL de vídeo/áudio pra {url} (live fora do ar?).")
    return video, audio


class YtDlpResolver:
    async def resolve(self, source: SourceConfig) -> ResolvedInput:
        if not source.url:
            raise ResolveError(f"fonte {source.slug!r}: sem url configurada.")
        video, audio = await asyncio.to_thread(
            resolve_youtube_urls_sync, source.url, source.quality_profile or "480p"
        )
        return ResolvedInput(urls=[video, audio])
