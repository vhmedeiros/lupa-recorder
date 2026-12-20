"""Teste do link novo antes da troca (0.3.32, E3 do plano `renovacao-de-link.md` da Lupa).

No reinício planejado (YouTube a cada 3 h, `http_refresh` a cada `refresh_interval_seconds`), o
supervisor busca o link novo com o ffmpeg antigo ainda gravando, e só troca se o link responder.
Este é o "responder": um GET com os mesmos cabeçalhos que o ffmpeg vai usar.

- HLS e YouTube (as URLs do yt-dlp são playlists HLS): status 2xx e `#EXTM3U` no começo.
- HTTP (rádio): status 2xx e algum byte de áudio.
- Outras origens (RTSP, placa): não há o que testar por HTTP.

Stdlib pura (urllib). O erro nunca leva o link (`sem_links`): vai para o log e para a Lupa.
"""

from __future__ import annotations

import urllib.error
import urllib.request

from lupa_recorder.config import Protocol, SourceConfig
from lupa_recorder.resolve.base import ResolvedInput, ResolveError
from lupa_recorder.sync.saude import sem_links

TIMEOUT_S = 15
# O ffmpeg do Debian 12 (5.1) se apresenta assim quando o link não traz User-Agent. O teste usa o
# mesmo: um servidor que recusa o "Python-urllib" padrão não pode reprovar um link que o ffmpeg abre.
AGENTE_PADRAO = "Lavf/59.27.100"
PLAYLIST = (Protocol.hls, Protocol.youtube)


def testar_link(resolved: ResolvedInput, source: SourceConfig, *, abrir=urllib.request.urlopen) -> None:
    """Levanta `ResolveError` se algum dos links não responder como deve."""
    if source.protocol not in (*PLAYLIST, Protocol.http):
        return
    cabecalhos = {"User-Agent": AGENTE_PADRAO, **resolved.headers}
    for url in resolved.urls:
        req = urllib.request.Request(url, headers=cabecalhos)
        try:
            with abrir(req, timeout=TIMEOUT_S) as resp:  # noqa: S310 — o link é a fonte cadastrada
                inicio = resp.read(65536 if source.protocol in PLAYLIST else 4096)
        except urllib.error.HTTPError as exc:
            raise ResolveError(f"o link novo respondeu HTTP {exc.code}") from exc
        except (urllib.error.URLError, OSError, ValueError) as exc:
            raise ResolveError(f"o link novo não respondeu: {sem_links(str(exc))[:200]}") from exc
        if source.protocol in PLAYLIST and b"#EXTM3U" not in inicio[:1024]:
            raise ResolveError("o link novo não devolveu uma playlist HLS (#EXTM3U)")
        if not inicio:
            raise ResolveError("o link novo não mandou nenhum dado")
