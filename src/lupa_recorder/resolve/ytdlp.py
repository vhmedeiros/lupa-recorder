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

Só ao vivo (20/12/2026, E1 do plano `renovacao-de-link.md` da Lupa): cada chamada pede também o
`live_status` (`-O live_status -O url`, no lugar do `-g`) e recusa o que não for `is_live`. Antes,
um link que apontasse para vídeo gravado, live agendada ou live encerrada gravava esse vídeo em
laço, sem erro. O `--match-filter` não serve: o yt-dlp só não devolve nada, com código 0 e sem
dizer por quê.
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


# o que cada `live_status` do yt-dlp quer dizer, para o erro que a Lupa mostra
MOTIVO_NAO_AO_VIVO = {
    "not_live": "é um vídeo gravado, não uma transmissão ao vivo",
    "is_upcoming": "a transmissão está agendada e ainda não começou",
    "was_live": "a transmissão já acabou",
    "post_live": "a transmissão acabou há pouco",
}


def _resolver_formato(base: list[str], url: str, formato: str, *, rodar=subprocess.run) -> str:
    """Uma URL (vídeo ou áudio) da live, só se ela estiver ao vivo agora."""
    try:
        saida = rodar(
            [*base, "-f", formato, "-O", "live_status", "-O", "url", url],
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        ).stdout
    except subprocess.CalledProcessError as exc:
        raise ResolveError(f"yt-dlp falhou ao resolver {url}: {exc.stderr}") from exc
    except subprocess.TimeoutExpired as exc:
        raise ResolveError(f"yt-dlp demorou demais resolvendo {url}: {exc}") from exc
    linhas = [linha.strip() for linha in saida.splitlines() if linha.strip()]
    if len(linhas) < 2:
        raise ResolveError(f"yt-dlp não devolveu URL de vídeo/áudio pra {url} (live fora do ar?).")
    situacao, link = linhas[0], linhas[1]
    if situacao != "is_live":
        motivo = MOTIVO_NAO_AO_VIVO.get(situacao, f"situação {situacao!r}")
        raise ResolveError(f"{url} não está ao vivo agora: {motivo}. Use o link /@canal/live.")
    return link


def resolve_youtube_urls_sync(
    url: str, quality_profile: str = "480p", *, rodar=subprocess.run
) -> tuple[str, str]:
    base = comando_base_ytdlp()
    altura = quality_profile.rstrip("p") or "480"
    video = _resolver_formato(base, url, f"bestvideo[height<={altura}]", rodar=rodar)
    audio = _resolver_formato(base, url, "bestaudio", rodar=rodar)
    return video, audio


class YtDlpResolver:
    async def resolve(self, source: SourceConfig) -> ResolvedInput:
        if not source.url:
            raise ResolveError(f"fonte {source.slug!r}: sem url configurada.")
        video, audio = await asyncio.to_thread(
            resolve_youtube_urls_sync, source.url, source.quality_profile or "480p"
        )
        return ResolvedInput(urls=[video, audio])
