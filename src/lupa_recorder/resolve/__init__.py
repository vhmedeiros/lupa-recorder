from __future__ import annotations

from lupa_recorder.config import Protocol, SourceConfig, UrlResolver
from lupa_recorder.resolve.base import ResolvedInput, ResolveError, Resolver
from lupa_recorder.resolve.http_refresh import HttpRefreshResolver
from lupa_recorder.resolve.navegador import NavegadorResolver
from lupa_recorder.resolve.static import StaticResolver
from lupa_recorder.resolve.variante import VarianteResolver, altura_maxima
from lupa_recorder.resolve.ytdlp import YtDlpResolver

_RESOLVER_POR_TIPO: dict[UrlResolver, Resolver] = {
    UrlResolver.static: StaticResolver(),
    UrlResolver.http_refresh: HttpRefreshResolver(),
    UrlResolver.yt_dlp: YtDlpResolver(),
    UrlResolver.navegador: NavegadorResolver(),
}


def criar_resolver(source: SourceConfig) -> Resolver:
    interno = _RESOLVER_POR_TIPO[source.url_resolver]
    # 0.3.45: canal HLS com qualidade escolhe a variante da playlist principal
    if source.protocol == Protocol.hls and altura_maxima(source.quality_profile):
        return VarianteResolver(interno)
    return interno


__all__ = [
    "HttpRefreshResolver",
    "NavegadorResolver",
    "ResolveError",
    "ResolvedInput",
    "Resolver",
    "StaticResolver",
    "YtDlpResolver",
    "criar_resolver",
]
