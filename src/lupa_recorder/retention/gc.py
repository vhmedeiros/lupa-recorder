"""GC por pressão + teto de idade (plano §6.4, ajuste 2026-08-28). Dois mecanismos
independentes, não um só:

- **Teto de idade incondicional por tier** (`critical` 7d, `standard` 5d, `background` 2d) —
  roda sempre, mesmo com disco vazio. Existe porque a retenção curta também é redução de
  risco jurídico (GRV-03), não só economia de espaço.
- **Pressão por watermark** — só entra em ação se o teto de idade sozinho não bastou (ex.:
  canal novo cadastrado sem recalcular projeção, mudança de bitrate da emissora). Ordem de
  sacrifício: `background` → `standard` → `critical`, mais antigo primeiro dentro do tier.

**Limpeza do resto (0.3.7, achado de 04/12/2026):** blocos `partial` seguem o mesmo prazo dos
prontos; canal que saiu da configuração usa o maior prazo (7 dias — nunca apaga antes do prazo
de canal nenhum, nem no boot, antes de o gerente preencher `tier_por_fonte`); miniaturas vão
embora com o dia; quarentena vazia some na hora e a cheia, com 7 dias; eventos, com 30 dias.

**Disco do sistema (0.3.13):** acima de `watermark_high_system`, apaga as miniaturas mais antigas,
um dia por vez, até ficar abaixo de `watermark_low_system`. Nunca as de hoje, nunca o catálogo. Roda
antes da limpeza das gravações: no mesmo disco, saem primeiro as miniaturas velhas.

**Nunca toca em segmento com `hold_until` no futuro** — nem idade, nem pressão. É o gancho
local pro "sob relato de falha do operador" (plano §6.4); "clipado"/"com menção" são conceito
de Fase 2/3 (servidor), não existem ainda localmente.
"""

from __future__ import annotations

import asyncio
import logging
import shutil
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from sqlite3 import Connection

from lupa_recorder.catalog.models import (
    Event,
    Segment,
    SegmentState,
    listar_segmentos,
    marcar_estado,
    registrar_evento,
)
from lupa_recorder.config import RETENCAO_DIAS_POR_TIER, Tier

logger = logging.getLogger(__name__)

ORDEM_SACRIFICIO: tuple[Tier, ...] = (Tier.background, Tier.standard, Tier.critical)
PRAZO_MAXIMO_DIAS = max(RETENCAO_DIAS_POR_TIER.values())
QUARENTENA_DIAS = 7  # decisão de 04/12/2026
EVENTOS_DIAS = 30  # decisão de 04/12/2026
# Registro de bloco já apagado (`purged`): o arquivo saiu, a linha ficava para sempre (~9 mil por
# dia no casa-01). Fica 30 dias, para o Estúdio ainda dizer "expirado" no dia; depois sai (06/12/2026).
APAGADOS_DIAS = 30
SUFIXO_QUARENTENA = ".quarentena"


def prazo_dias(slug: str, tier_por_fonte: dict[str, Tier]) -> int:
    """Canal fora da configuração (removido, ou ainda não subiu no boot) usa o maior prazo."""
    tier = tier_por_fonte.get(slug)
    return RETENCAO_DIAS_POR_TIER[tier] if tier is not None else PRAZO_MAXIMO_DIAS


def _vivos(conn: Connection, slug: str | None = None) -> list[Segment]:
    """Prontos e `partial` — o `partial` também ocupa disco e antes nunca era apagado."""
    return [s for s in listar_segmentos(conn, source_slug=slug) if s.state != SegmentState.purged]


def _humano(n: int) -> str:
    for unidade in ("B", "KB", "MB", "GB"):
        if abs(n) < 1024 or unidade == "GB":
            return f"{n:.0f} {unidade}" if unidade == "B" else f"{n:.1f} {unidade}"
        n /= 1024
    return f"{n:.1f} GB"


def _segmento_protegido(seg: Segment, agora: datetime) -> bool:
    if not seg.hold_until:
        return False
    try:
        return datetime.fromisoformat(seg.hold_until) > agora
    except ValueError:
        return False  # hold_until inválido não protege — falha segura pro lado de apagar


def uso_do_disco_pct(caminho: Path) -> float:
    uso = shutil.disk_usage(caminho)
    return uso.used / uso.total


def _apagar_segmento(conn: Connection, seg: Segment, motivo: str) -> int:
    """Apaga o arquivo (se existir) e marca `purged` no catálogo — a linha nunca some do
    banco, só o arquivo do disco. Devolve bytes liberados (0 se o arquivo já não existia)."""
    caminho = Path(seg.path)
    liberados = 0
    if caminho.exists():
        liberados = caminho.stat().st_size
        caminho.unlink()  # OSError sobe: o catálogo só muda se o arquivo saiu mesmo
    marcar_estado(conn, seg.source_slug, seg.started_at, SegmentState.purged)
    registrar_evento(
        conn, Event(source_slug=seg.source_slug, kind="gc_purge", message=f"{caminho.name}: {motivo}")
    )
    return liberados


@dataclass
class ResultadoGC:
    apagados_por_idade: list[Segment] = field(default_factory=list)
    apagados_por_pressao: list[Segment] = field(default_factory=list)
    bytes_liberados: int = 0


def purgar_expirados_por_idade(
    conn: Connection, tier_por_fonte: dict[str, Tier], agora: datetime | None = None
) -> list[Segment]:
    agora = agora or datetime.now()
    apagados = []
    for seg in _vivos(conn):
        dias = prazo_dias(seg.source_slug, tier_por_fonte)
        if _segmento_protegido(seg, agora) or datetime.fromisoformat(seg.started_at) >= agora - timedelta(days=dias):
            continue
        tier = tier_por_fonte.get(seg.source_slug, "fora da configuração")
        if _tentar_apagar(conn, seg, f"idade > {dias}d (tier {tier})") is not None:
            apagados.append(seg)
    return apagados


def _tentar_apagar(conn: Connection, seg: Segment, motivo: str) -> int | None:
    """Um arquivo que não sai (permissão, disco com erro) não para a limpeza dos outros."""
    try:
        return _apagar_segmento(conn, seg, motivo)
    except OSError as exc:
        logger.warning("gc: não consegui apagar %s: %s", seg.path, exc)
        return None


def purgar_por_pressao(
    conn: Connection, tier_por_fonte: dict[str, Tier], bytes_a_liberar: int, agora: datetime | None = None
) -> list[Segment]:
    """Sacrifica na ordem `background → standard → critical`, mais antigo primeiro dentro
    de cada tier, até liberar `bytes_a_liberar` (ou esgotar o que dá pra sacrificar)."""
    agora = agora or datetime.now()
    apagados: list[Segment] = []
    liberado = 0

    for tier in ORDEM_SACRIFICIO:
        if liberado >= bytes_a_liberar:
            break
        # canal fora da configuração vai junto com o `background`: é o primeiro a sair
        candidatos = [
            s for s in _vivos(conn)
            if tier_por_fonte.get(s.source_slug, Tier.background) == tier
        ]
        # canal removido antes; dentro de cada grupo, o mais antigo primeiro
        candidatos.sort(key=lambda s: (s.source_slug in tier_por_fonte, s.started_at))

        for seg in candidatos:
            if liberado >= bytes_a_liberar:
                break
            if _segmento_protegido(seg, agora):
                continue
            bytes_apagados = _tentar_apagar(conn, seg, "pressão de disco (watermark)")
            if bytes_apagados is not None:
                liberado += bytes_apagados
                apagados.append(seg)

    return apagados


def executar_ciclo(
    conn: Connection,
    data_root: Path,
    tier_por_fonte: dict[str, Tier],
    *,
    watermark_high: float = 0.85,
    watermark_low: float = 0.70,
    agora: datetime | None = None,
    medir_uso_pct=uso_do_disco_pct,
    medir_total_bytes=lambda p: shutil.disk_usage(p).total,
) -> ResultadoGC:
    """`medir_uso_pct`/`medir_total_bytes` são injetáveis de propósito — a sub-etapa pede
    testar "enchendo os discos artificialmente (tmpfs pequeno de teste)", que é um teste de
    máquina real, não de CI; aqui dá pra testar a lógica de disparo do watermark sem
    precisar montar um tmpfs de verdade."""
    agora = agora or datetime.now()
    resultado = ResultadoGC()

    resultado.apagados_por_idade = purgar_expirados_por_idade(conn, tier_por_fonte, agora)
    if resultado.apagados_por_idade:
        logger.info("gc: %d segmento(s) apagado(s) por idade", len(resultado.apagados_por_idade))

    uso = medir_uso_pct(data_root)
    if uso > watermark_high:
        total = medir_total_bytes(data_root)
        bytes_a_liberar = int((uso - watermark_low) * total)
        resultado.apagados_por_pressao = purgar_por_pressao(conn, tier_por_fonte, bytes_a_liberar, agora)
        liberados = sum(s.bytes for s in resultado.apagados_por_pressao)
        # WARNING de propósito: disco cheio é o operador precisando saber, não trivia de debug.
        logger.warning(
            "gc: disco em %.0f%% (> watermark %.0f%%) — %d segmento(s) sacrificado(s), %s liberados",
            uso * 100,
            watermark_high * 100,
            len(resultado.apagados_por_pressao),
            _humano(liberados),
        )
        registrar_evento(
            conn,
            Event(
                kind="disk_pressure",
                message=f"uso {uso:.0%} > watermark {watermark_high:.0%} — {len(resultado.apagados_por_pressao)} segmento(s) sacrificado(s)",
            ),
        )

    resultado.bytes_liberados = sum(
        s.bytes for s in resultado.apagados_por_idade + resultado.apagados_por_pressao
    )
    return resultado


@dataclass
class ResultadoArquivos:
    quarentena: int = 0
    dias_de_miniaturas: int = 0


def _pastas_de_dia(raiz: Path):
    """`raiz/<canal>/<AAAA-MM-DD>` → `(canal, dia, pasta)`; ignora o que não segue o padrão."""
    if not raiz.is_dir():
        return
    for canal in raiz.iterdir():
        if not canal.is_dir():
            continue
        for pasta in canal.iterdir():
            try:
                dia = datetime.strptime(pasta.name, "%Y-%m-%d").date()
            except ValueError:
                continue
            if pasta.is_dir():
                yield canal.name, dia, pasta


def limpar_arquivos(
    data_root: Path, system_root: Path | None, tier_por_fonte: dict[str, Tier], agora: datetime | None = None
) -> ResultadoArquivos:
    """Quarentena e miniaturas: só disco, sem catálogo (roda numa thread)."""
    agora = agora or datetime.now()
    resultado = ResultadoArquivos()
    limite_quarentena = (agora - timedelta(days=QUARENTENA_DIAS)).timestamp()
    for _, _, pasta in _pastas_de_dia(data_root):
        for arquivo in pasta.glob(f"*{SUFIXO_QUARENTENA}"):
            try:
                info = arquivo.stat()
                if info.st_size == 0 or info.st_mtime < limite_quarentena:
                    arquivo.unlink()
                    resultado.quarentena += 1
            except OSError as exc:
                logger.warning("gc: não consegui apagar %s: %s", arquivo, exc)
    if system_root is not None:
        for slug, dia, pasta in _pastas_de_dia(system_root / "thumbs"):
            # o dia sai quando o último bloco dele (23:56) passou do prazo
            if dia < (agora - timedelta(days=prazo_dias(slug, tier_por_fonte))).date():
                shutil.rmtree(pasta, ignore_errors=True)
                resultado.dias_de_miniaturas += 1
    return resultado


@dataclass
class ResultadoSistema:
    uso_antes: float = 0.0
    uso_depois: float = 0.0
    dias_de_miniaturas: int = 0
    ainda_cheio: bool = False


def aliviar_disco_do_sistema(
    system_root: Path,
    watermark_high: float,
    watermark_low: float,
    agora: datetime | None = None,
    medir_uso_pct=uso_do_disco_pct,
) -> ResultadoSistema | None:
    """Só arquivos (roda numa thread). `None` quando o disco está abaixo do limite alto."""
    uso = medir_uso_pct(system_root)
    if uso <= watermark_high:
        return None
    hoje = (agora or datetime.now()).date()
    resultado = ResultadoSistema(uso_antes=uso, uso_depois=uso)
    # o dia mais antigo primeiro, de todos os canais juntos
    dias = sorted((dia, pasta) for _, dia, pasta in _pastas_de_dia(system_root / "thumbs") if dia < hoje)
    for _, pasta in dias:
        if resultado.uso_depois < watermark_low:
            break
        shutil.rmtree(pasta, ignore_errors=True)
        resultado.dias_de_miniaturas += 1
        resultado.uso_depois = medir_uso_pct(system_root)
    resultado.ainda_cheio = resultado.uso_depois > watermark_high
    return resultado


def apagar_eventos_antigos(conn: Connection, agora_utc: datetime | None = None) -> int:
    agora_utc = agora_utc or datetime.now(UTC)
    limite = (agora_utc - timedelta(days=EVENTOS_DIAS)).strftime("%Y-%m-%dT%H:%M:%S")
    return conn.execute("DELETE FROM event WHERE created_at < ?", (limite,)).rowcount


def apagar_registros_de_blocos_apagados(conn: Connection, agora: datetime | None = None) -> int:
    """Só linhas `purged` (o arquivo já não existe). `started_at` é o horário local com fuso; a
    comparação pela data (`< 'AAAA-MM-DD'`) não depende do fuso."""
    agora = agora or datetime.now()
    limite = (agora - timedelta(days=APAGADOS_DIAS)).date().isoformat()
    return conn.execute(
        "DELETE FROM segment WHERE state = 'purged' AND started_at < ?", (limite,)
    ).rowcount


def _registrar_sistema(conn: Connection, r: ResultadoSistema, watermark_high: float) -> None:
    texto = (
        f"disco do sistema em {r.uso_antes:.0%} (> {watermark_high:.0%}): "
        f"{r.dias_de_miniaturas} dia(s) de miniaturas apagado(s), agora em {r.uso_depois:.0%}"
    )
    if r.ainda_cheio:
        texto += ". Continua cheio: não há mais o que apagar (o catálogo nunca é apagado)"
    logger.warning("gc: %s", texto)
    registrar_evento(conn, Event(kind="disk_pressure_system", message=texto))


POLL_INTERVAL_S = 300.0  # "a cada 5 min" — plano §6.4


async def executar_loop(
    conn: Connection,
    data_root: Path,
    tier_por_fonte: dict[str, Tier],
    stop_event: asyncio.Event,
    *,
    poll_interval_s: float = POLL_INTERVAL_S,
    sleep=None,
    system_root: Path | None = None,
    watermark_high_system: float = 0.85,
    watermark_low_system: float = 0.70,
    medir_uso_sistema=uso_do_disco_pct,
    **kwargs_executar_ciclo,
) -> None:
    """Roda `executar_ciclo` a cada `poll_interval_s`, até `stop_event` disparar.

    **`ionice -c3` real fica pendente** — GC roda no mesmo processo/event loop das
    capturas; aplicar `ionice` por PID afetaria a escrita de captura também, não só o GC
    (precisaria de processo/thread separado pra isolar, o que não compensa nesta fase — o
    trabalho do GC já é leve, só deleção de arquivo, sem leitura pesada, e roda em rajadas
    curtas por natureza). Documentado como simplificação deliberada, não esquecimento.
    """
    sleep = sleep or asyncio.sleep
    while not stop_event.is_set():
        if system_root is not None:
            try:
                sistema = await asyncio.to_thread(
                    aliviar_disco_do_sistema, system_root, watermark_high_system, watermark_low_system,
                    medir_uso_pct=medir_uso_sistema,
                )
                if sistema is not None:
                    _registrar_sistema(conn, sistema, watermark_high_system)
            except Exception:
                logging.getLogger(__name__).exception("gc: erro inesperado no disco do sistema")
        try:
            executar_ciclo(conn, data_root, tier_por_fonte, **kwargs_executar_ciclo)
        except Exception:
            logging.getLogger(__name__).exception("gc: erro inesperado no ciclo")
        try:
            # cópia: o gerente muda o dicionário no laço principal enquanto a thread lê
            arquivos = await asyncio.to_thread(limpar_arquivos, data_root, system_root, dict(tier_por_fonte))
            eventos = apagar_eventos_antigos(conn)
            registros = apagar_registros_de_blocos_apagados(conn)
            if arquivos.quarentena or arquivos.dias_de_miniaturas or eventos or registros:
                logger.info(
                    "gc: %d da quarentena, %d dia(s) de miniaturas, %d evento(s) antigo(s), "
                    "%d registro(s) de bloco apagado apagados",
                    arquivos.quarentena, arquivos.dias_de_miniaturas, eventos, registros,
                )
        except Exception:
            logging.getLogger(__name__).exception("gc: erro inesperado na limpeza de arquivos")

        tarefa_parar = asyncio.ensure_future(stop_event.wait())
        tarefa_dormir = asyncio.ensure_future(sleep(poll_interval_s))
        try:
            await asyncio.wait({tarefa_parar, tarefa_dormir}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for tarefa in (tarefa_parar, tarefa_dormir):
                if not tarefa.done():
                    tarefa.cancel()
