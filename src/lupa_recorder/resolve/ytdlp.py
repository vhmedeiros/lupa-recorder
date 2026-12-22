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

Uma chamada só, e a mesma versão da live (0.3.38, 22/12/2026): o YouTube serve a mesma live em
duas versões de lista, e **cada chamada ao yt-dlp recebe uma delas, ao acaso**. As duas têm o
mesmo conteúdo com números de pedaço (e marcas de tempo) diferentes: no SBT, 7 a 8 pedaços de
5 s (35–40 s). Medido no gravador: a imagem do pedaço N de uma versão é a do pedaço N+7 da
outra, e o som do mesmo número é idêntico dentro da mesma versão. Até a 0.3.37 o vídeo e o áudio
vinham de duas chamadas; quando cada uma pegava uma versão, o `-copyts` da captura alinhava
marcas que não correspondiam ao mesmo instante, e o som gravava 35 s fora. Agora:
- vídeo e áudio saem de **uma** chamada (`-f "bestvideo[...]+bestaudio"`, os links em
  `requested_formats`): nas medições, as duas listas de uma chamada sempre vieram da mesma versão;
- e, por garantia, o par é **conferido**: as duas listas do YouTube têm de terminar no mesmo
  número de pedaço (`ultimo_pedaco`). Desencontradas, pede de novo (`TENTATIVAS_MESMA_VERSAO`);
  sem acerto, é erro, e o supervisor tenta de novo mais tarde (no reinício planejado, o ffmpeg
  antigo segue gravando). Lista que não abre não reprova o par: quem decide é o ffmpeg.
"""

from __future__ import annotations

import asyncio
import logging
import re
import subprocess
import urllib.request
from collections.abc import Callable
from urllib.parse import urlparse

from lupa_recorder.config import SourceConfig
from lupa_recorder.ferramentas import localizar
from lupa_recorder.resolve.base import ResolvedInput, ResolveError

logger = logging.getLogger(__name__)

TENTATIVAS_MESMA_VERSAO = 4
# as duas listas de uma mesma versão terminam no mesmo pedaço; 1 de folga para uma delas ter
# ganhado o pedaço novo entre um pedido e outro
FOLGA_PEDACOS = 1
LISTA_TIMEOUT_S = 10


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


def _resolver_par(base: list[str], url: str, altura: str, *, rodar=subprocess.run) -> tuple[str, str]:
    """Os links do vídeo e do áudio da live numa chamada só, se ela estiver ao vivo agora."""
    formato = f"bestvideo[height<={altura}]+bestaudio"
    try:
        saida = rodar(
            [
                *base, "-f", formato,
                "-O", "live_status",
                "-O", "%(requested_formats.0.url)s",
                "-O", "%(requested_formats.1.url)s",
                url,
            ],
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
    if not linhas:
        raise ResolveError(f"yt-dlp não devolveu URL de vídeo/áudio pra {url} (live fora do ar?).")
    situacao = linhas[0]
    if situacao != "is_live":
        motivo = MOTIVO_NAO_AO_VIVO.get(situacao, f"situação {situacao!r}")
        raise ResolveError(f"{url} não está ao vivo agora: {motivo}. Use o link /@canal/live.")
    links = [linha for linha in linhas[1:3] if linha.startswith(("http://", "https://"))]
    if len(links) != 2:
        raise ResolveError(f"yt-dlp não devolveu URL de vídeo/áudio pra {url} (live fora do ar?).")
    return links[0], links[1]


_SEQUENCIA = re.compile(r"^#EXT-X-MEDIA-SEQUENCE:(\d+)", re.MULTILINE)


def ultimo_pedaco(lista: str) -> int | None:
    """O número do último pedaço de uma lista HLS ao vivo (`MEDIA-SEQUENCE` + pedaços - 1)."""
    m = _SEQUENCIA.search(lista)
    if not m:
        return None
    pedacos = sum(1 for linha in lista.splitlines() if linha.strip() and not linha.startswith("#"))
    return int(m.group(1)) + pedacos - 1 if pedacos else None


def _baixar_lista(url: str) -> str:
    with urllib.request.urlopen(url, timeout=LISTA_TIMEOUT_S) as r:  # noqa: S310 (link do yt-dlp)
        return r.read(2_000_000).decode("utf-8", errors="replace")


def _do_youtube(url: str) -> bool:
    return (urlparse(url).hostname or "").endswith(".googlevideo.com")


def diferenca_de_versao(video: str, audio: str, *, baixar=_baixar_lista) -> int | None:
    """Quantos pedaços a lista do áudio está à frente da do vídeo (negativo: atrás).
    None quando não dá para conferir (não é do YouTube, ou uma lista não abriu)."""
    if not (_do_youtube(video) and _do_youtube(audio)):
        return None
    try:
        fim_video, fim_audio = ultimo_pedaco(baixar(video)), ultimo_pedaco(baixar(audio))
    except (OSError, ValueError):
        return None
    if fim_video is None or fim_audio is None:
        return None
    return fim_audio - fim_video


def resolve_youtube_urls_sync(
    url: str, quality_profile: str = "480p", *, rodar=subprocess.run, baixar=_baixar_lista
) -> tuple[str, str]:
    base = comando_base_ytdlp()
    altura = quality_profile.rstrip("p") or "480"
    diferenca = 0
    for tentativa in range(1, TENTATIVAS_MESMA_VERSAO + 1):
        video, audio = _resolver_par(base, url, altura, rodar=rodar)
        diferenca = diferenca_de_versao(video, audio, baixar=baixar)
        if diferenca is None or abs(diferenca) <= FOLGA_PEDACOS:
            return video, audio
        # sem link no log: só a diferença
        logger.warning(
            "%s: vídeo e áudio vieram de versões diferentes da live (%+d pedaços); pedindo de novo (%d/%d)",
            url, diferenca, tentativa, TENTATIVAS_MESMA_VERSAO,
        )
    raise ResolveError(
        f"o YouTube mandou vídeo e áudio de versões diferentes da live {TENTATIVAS_MESMA_VERSAO} vezes "
        f"seguidas ({diferenca:+d} pedaços): o som gravaria fora de sincronia. Tento de novo mais tarde."
    )


class YtDlpResolver:
    async def resolve(self, source: SourceConfig) -> ResolvedInput:
        if not source.url:
            raise ResolveError(f"fonte {source.slug!r}: sem url configurada.")
        video, audio = await asyncio.to_thread(
            resolve_youtube_urls_sync, source.url, source.quality_profile or "480p"
        )
        return ResolvedInput(urls=[video, audio])
