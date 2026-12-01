from __future__ import annotations

from lupa_recorder.config import Protocol, SourceConfig
from lupa_recorder.resolve.base import ResolvedInput, ResolveError


class StaticResolver:
    """`url_resolver=static` — a URL do channels.yaml nunca muda. É o caso comum
    (a maioria das rádios/TVs da Fase 0)."""

    async def resolve(self, source: SourceConfig) -> ResolvedInput:
        if source.protocol == Protocol.v4l2:
            # placa de captura: não há URL, as "entradas" são os devices (vídeo [, áudio]).
            if not source.video_device:
                raise ResolveError(f"fonte {source.slug!r}: sem video_device configurado.")
            urls = [source.video_device]
            if source.audio_device:
                urls.append(source.audio_device)
            return ResolvedInput(urls=urls)
        if not source.url:
            raise ResolveError(f"fonte {source.slug!r}: sem url configurada.")
        return ResolvedInput(urls=[source.url])
