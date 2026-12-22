"""Qualidade do canal HLS (0.3.45): qual variante da playlist principal gravar.

O ffmpeg grava a primeira variante (`-map 0:v:0`), e a ordem é a do site: a Globo lista a de 360p
primeiro (depois 432p, 720p, 720p e 1080p), e o canal gravava em 360p. Com `quality_profile`
(`720p`), o gravador lê a playlist principal, escolhe a maior variante até essa altura (empate: a de
maior bitrate) e manda o ffmpeg gravar só aquele **programa** (`-map 0:p:N:v:0`): o demuxer HLS do
ffmpeg cria um programa por variante, na ordem do `#EXT-X-STREAM-INF`, e só baixa a usada.

Sem `quality_profile`, nada muda (a primeira variante, como sempre). Se a playlist não abrir ou não
disser a resolução, também fica a primeira, com um aviso sem o link.
"""

from __future__ import annotations

import asyncio
import logging
import re
import urllib.request

from lupa_recorder.config import Protocol, SourceConfig
from lupa_recorder.resolve.base import ResolvedInput
from lupa_recorder.resolve.teste_link import AGENTE_PADRAO, TIMEOUT_S
from lupa_recorder.sync.saude import sem_links

logger = logging.getLogger(__name__)

_ALTURA = re.compile(r"RESOLUTION=\d+x(\d+)", re.IGNORECASE)
_BANDA = re.compile(r"[:,]BANDWIDTH=(\d+)", re.IGNORECASE)
_PERFIL = re.compile(r"^\s*(\d{3,4})\s*p?\s*$", re.IGNORECASE)


def altura_maxima(quality_profile: str | None) -> int | None:
    """`720p` ou `720` → 720. Vazio ou outra coisa → `None` (não escolhe)."""
    achado = _PERFIL.match(quality_profile or "")
    return int(achado.group(1)) if achado else None


def escolher_programa(texto: str, altura_max: int) -> int | None:
    """Índice (a partir de 0, na ordem da playlist) da maior variante com altura até `altura_max`.
    Nenhuma cabe: a menor. `None` quando não há o que escolher (uma variante só, ou sem resolução)."""
    variantes: list[tuple[int, int | None, int]] = []
    for linha in texto.splitlines():
        if linha.startswith("#EXT-X-STREAM-INF:"):
            altura, banda = _ALTURA.search(linha), _BANDA.search(linha)
            variantes.append(
                (len(variantes), int(altura.group(1)) if altura else None, int(banda.group(1)) if banda else 0)
            )
    com_altura = [(i, a, b) for i, a, b in variantes if a is not None]
    if len(variantes) < 2 or not com_altura:
        return None
    cabem = [v for v in com_altura if v[1] <= altura_max] or [min(com_altura, key=lambda v: (v[1], v[2]))]
    return max(cabem, key=lambda v: (v[1], v[2]))[0]


def ler_playlist(resolved: ResolvedInput) -> str:
    """A playlist principal, com os cabeçalhos que o ffmpeg vai usar."""
    req = urllib.request.Request(resolved.urls[0], headers={"User-Agent": AGENTE_PADRAO, **resolved.headers})
    with urllib.request.urlopen(req, timeout=TIMEOUT_S) as resp:  # noqa: S310 — o link é a fonte cadastrada
        return resp.read(262144).decode("utf-8", "replace")


class VarianteResolver:
    """Envolve o resolvedor do canal (estático, navegador, API) e marca a variante escolhida."""

    def __init__(self, interno, *, ler=ler_playlist) -> None:
        self._interno = interno
        self._ler = ler

    async def resolve(self, source: SourceConfig) -> ResolvedInput:
        resolved = await self._interno.resolve(source)
        altura = altura_maxima(source.quality_profile)
        if source.protocol != Protocol.hls or altura is None or not resolved.urls:
            return resolved
        try:
            texto = await asyncio.to_thread(self._ler, resolved)
        except Exception as exc:  # noqa: BLE001 - qualquer falha: fica a primeira variante
            logger.warning("fonte %s: não li a playlist para escolher a qualidade (%s); fica a primeira variante",
                           source.slug, sem_links(str(exc))[:200])
            return resolved
        resolved.programa = escolher_programa(texto, altura)
        return resolved
