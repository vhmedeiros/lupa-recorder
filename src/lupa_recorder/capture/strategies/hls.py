from __future__ import annotations

from lupa_recorder.capture.strategies.base import SourceStrategy, args_cabecalhos
from lupa_recorder.config import SourceKind
from lupa_recorder.resolve.base import ResolvedInput


class HlsStrategy(SourceStrategy):
    """HLS (`.m3u8`). **Nunca `-reconnect*` aqui** — achado de campo (2026-08-26, Rádio
    Cultura/UOL, repetido 3x em testes diferentes): essas flags conflitam com o demuxer
    HLS e prendem o ffmpeg relendo o master playlist pra sempre, sem nunca abrir a
    variante com os segmentos de verdade. Plano §7.3."""

    def build_input(self, resolved: ResolvedInput) -> list[str]:
        return [*args_cabecalhos(resolved), "-i", resolved.urls[0]]

    def map_args_do_link(self, resolved: ResolvedInput) -> list[str]:
        """Qualidade escolhida (0.3.45, `resolve/variante.py`): só a variante N da playlist principal.
        O demuxer HLS cria um programa por variante, na ordem da playlist, e só baixa o que é usado."""
        n = resolved.programa
        if n is None:
            return self.map_args()
        if self.source.kind == SourceKind.radio:
            return ["-map", f"0:p:{n}:a:0"]
        return ["-map", f"0:p:{n}:v:0", "-map", f"0:p:{n}:a:0"]
