"""Resolvedor de URL — decide, na hora de (re)iniciar uma captura, qual URL usar de verdade.

Existe porque nem toda fonte tem URL fixa (plano §8.4): `static` nunca muda, `http_refresh`
busca uma URL fresca num endpoint de API antes de cada (re)start, `yt_dlp` resolve as duas
URLs (vídeo+áudio) de uma live do YouTube via `yt-dlp -g`.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Protocol

from lupa_recorder.config import SourceConfig


class ResolveError(Exception):
    """Erro ao resolver a URL de uma fonte — mensagem já pronta pra log do supervisor.

    `codigo` (0.3.34): o tipo do erro, para a Lupa mostrar o que fazer (ex.: `sessao_expirada`)."""

    codigo: str = "erro"


@dataclass
class ResolvedInput:
    """Uma ou mais URLs prontas pra virar `-i` do ffmpeg (mais de uma só no caso do
    YouTube: vídeo e áudio vêm separados — achado de campo da Fase 0).

    `headers` (0.3.32, E3 do plano de renovação de link): cabeçalhos HTTP que o site exige junto
    com o link (`User-Agent`, `Referer`, `Origin`, `Cookie`…). As estratégias `hls` e `http` os
    passam ao ffmpeg; o teste do link novo também os usa. Nunca vão para log.
    """

    urls: list[str]
    resolvido_em: float = field(default_factory=time.monotonic)
    headers: dict[str, str] = field(default_factory=dict)
    # 0.3.34: quando o link vence (epoch, relógio de parede), se der para ler (`resolve/validade.py`).
    # O supervisor agenda a renovação para 30 min antes.
    expira_em: float | None = None
    # 0.3.45: a variante (programa do ffmpeg, a partir de 0) escolhida pela qualidade do canal HLS
    # (`resolve/variante.py`). `None`: a primeira, como sempre.
    programa: int | None = None


class Resolver(Protocol):
    async def resolve(self, source: SourceConfig) -> ResolvedInput: ...
