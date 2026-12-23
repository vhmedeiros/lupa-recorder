"""`SourceStrategy` — o ponto de extensão por tipo de fonte (plano §1.2). Cada protocolo tem
manhas próprias descobertas na Fase 0 (`-reconnect*` mata HLS, YouTube precisa de duas
entradas com `-thread_queue_size`...) — a estratégia isola isso, o supervisor não precisa
saber o detalhe de cada uma. É também o que vai acomodar DVB depois sem reescrever o
supervisor (`preflight`/`teardown` existem principalmente pra isso — hoje, pras fontes de
rede, praticamente não fazem nada).
"""

from __future__ import annotations

from abc import ABC, abstractmethod

from lupa_recorder.config import SourceConfig, SourceKind
from lupa_recorder.resolve.base import ResolvedInput


class StrategyError(Exception):
    """Erro de pré-condição da estratégia (preflight) — mensagem pronta pra log."""


def args_cabecalhos(resolved: ResolvedInput) -> list[str]:
    """Os cabeçalhos do link como opções de entrada do ffmpeg (0.3.32). `User-Agent` e `Referer`
    têm opção própria; o resto vai junto em `-headers` (uma linha por cabeçalho, `\\r\\n` no fim).
    O demuxer HLS repassa essas três opções aos pedidos dos pedaços, não só ao da playlist.

    Valor com quebra de linha é recusado: viraria um cabeçalho a mais no pedido."""
    resto: dict[str, str] = {}
    agente = referer = None
    for chave, valor in resolved.headers.items():
        nome, texto = str(chave).strip(), str(valor).strip()
        if not nome or any(c in nome for c in "\r\n:") or any(c in texto for c in "\r\n"):
            raise StrategyError(f"cabeçalho inválido no link resolvido: {nome[:40]!r}")
        if nome.lower() == "user-agent":
            agente = texto
        elif nome.lower() == "referer":
            referer = texto
        else:
            resto[nome] = texto
    args: list[str] = []
    if agente:
        args += ["-user_agent", agente]
    if referer:
        args += ["-referer", referer]
    if resto:
        args += ["-headers", "".join(f"{k}: {v}\r\n" for k, v in resto.items())]
    return args


class SourceStrategy(ABC):
    def __init__(self, source: SourceConfig) -> None:
        self.source = source

    async def preflight(self) -> None:  # noqa: B027 — no-op intencional, gancho pro DVB
        """Confere pré-condições antes de tentar capturar. Sem-op pras estratégias de
        rede — existe principalmente como o gancho que o DVB vai usar (reservar
        adaptador, esperar FE_HAS_LOCK)."""

    @abstractmethod
    def build_input(self, resolved: ResolvedInput) -> list[str]:
        """As flags de entrada do ffmpeg (tudo antes do primeiro `-i`, mais os `-i` em
        si) — específico de cada protocolo."""

    def map_args(self) -> list[str]:
        """As flags `-map` — depende só de `kind` pra quase todo mundo (rádio = só
        áudio); estratégias com entrada múltipla (YouTube) sobrescrevem."""
        if self.source.kind == SourceKind.radio:
            return ["-map", "0:a:0"]
        return ["-map", "0:v:0", "-map", "0:a:0"]

    def map_args_do_link(self, resolved: ResolvedInput) -> list[str]:
        """As flags `-map` para este link (0.3.45): o HLS com variante escolhida grava só aquele
        programa; o resto usa `map_args`."""
        return self.map_args()

    def codec_args(self) -> list[str]:
        """Como o ffmpeg codifica a saída. `-c copy` é a regra pra toda fonte de rede (plano
        M4 — o acervo é o bit original). Só a placa de captura (`v4l2`) sobrescreve, porque
        vídeo cru não tem cópia possível (princípio #6: recodificar é exceção declarada)."""
        return ["-c", "copy"]

    async def teardown(self) -> None:  # noqa: B027 — no-op intencional, gancho pro DVB
        """Libera recursos reservados no preflight. Sem-op pras estratégias de rede."""
