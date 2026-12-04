"""`lupa-recorder recover` — roda no boot (plano §1.4): varre `.part` órfão (sobrou de uma
queda de energia/crash, sem processo vivo pra promover sozinho como `capture/segments.py`
faz em operação normal), tenta remuxar com `ffmpeg -c copy` (MPEG-TS quase sempre
sobrevive a um corte no meio) e marca `PARTIAL` o que salvou.

O que não deu para salvar **nunca é apagado** (0.3.1). Falha da máquina (sem ffmpeg, demorou
demais, erro de disco) deixa o `.part` onde está, para a próxima tentativa. Arquivo que o ffmpeg
recusou ganha o sufixo `.quarentena`: fica guardado, e não é tentado de novo a cada boot.

Também reconstrói o catálogo a partir dos nomes de arquivo — "um `ls` do diretório é um
backup do banco" (plano §1.4). O SQLite nunca é a única fonte de verdade.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from sqlite3 import Connection

from lupa_recorder.capture.segments import (
    listar_parciais_orfaos,
    pasta_base,
    started_at_do_arquivo,
)
from lupa_recorder.catalog.models import (
    Event,
    Segment,
    SegmentState,
    inserir_segmento,
    registrar_evento,
    segmento_existe,
)
from lupa_recorder.ferramentas import localizar

logger = logging.getLogger(__name__)

SUFIXO_QUARENTENA = ".quarentena"
REMUX_TIMEOUT_S = 60


class RemuxError(Exception):
    """O ffmpeg recusou o arquivo — mensagem pronta pra virar evento no catálogo."""


class RemuxAdiado(RemuxError):
    """A falha é da máquina (sem ffmpeg, demorou demais, disco), não do arquivo: o `.part` fica
    onde está, para a próxima tentativa."""


def remuxar_sync(orfao: Path) -> Path:
    ffmpeg = localizar("ffmpeg")
    if not ffmpeg:
        raise RemuxAdiado("ffmpeg não encontrado.")
    destino = orfao.with_suffix("")  # tira só o .part, mantém o .ts
    # Escreve ao lado e troca no fim: um remux interrompido nunca deixa um .ts pela metade.
    temporario = destino.with_name(destino.name + ".remux")
    try:
        resultado = subprocess.run(
            [ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-nostdin", "-i", str(orfao),
             "-c", "copy", "-f", "mpegts", str(temporario)],
            capture_output=True,
            timeout=REMUX_TIMEOUT_S,
        )
        if resultado.returncode != 0 or not temporario.exists():
            stderr = resultado.stderr.decode(errors="replace").strip()
            # achado ao vivo (2026-08-28): um ffmpeg que segfaulta morre antes de escrever
            # stderr nenhum — sem o returncode na mensagem, o evento fica sem pista nenhuma
            # do que aconteceu.
            detalhe = stderr or f"sem saída de erro (returncode={resultado.returncode})"
            raise RemuxError(f"remux de {orfao.name} falhou: {detalhe}")
        os.replace(temporario, destino)
    except subprocess.TimeoutExpired as exc:
        raise RemuxAdiado(f"remux de {orfao.name} passou de {REMUX_TIMEOUT_S} s") from exc
    except OSError as exc:
        raise RemuxAdiado(f"remux de {orfao.name}: {exc}") from exc
    finally:
        temporario.unlink(missing_ok=True)
    # achado ao vivo (2026-08-28): sem isso, o .part original ficava pra sempre do lado
    # do .ts remuxado — duplica espaço em disco e todo `recover` seguinte tentava
    # remuxar de novo o mesmo órfão, sem nunca convergir.
    orfao.unlink()
    return destino


def obter_duracao_ms_via_ffprobe(arquivo: Path) -> int | None:
    ffprobe = localizar("ffprobe")
    if not ffprobe:
        return None
    try:
        saida = subprocess.run(
            [ffprobe, "-v", "quiet", "-print_format", "json", "-show_format", str(arquivo)],
            capture_output=True,
            text=True,
            timeout=15,
            check=True,
        )
        duracao_s = float(json.loads(saida.stdout)["format"]["duration"])
        return round(duracao_s * 1000)
    except Exception:
        return None


@dataclass
class ItemRecover:
    """O que aconteceu com um `.part` órfão (só disco, sem catálogo)."""

    orfao: Path
    recuperado: Path | None = None
    duracao_ms: int | None = None
    erro: str = ""


@dataclass
class ResultadoRecover:
    recuperados: list[Path] = field(default_factory=list)
    falhas: list[Path] = field(default_factory=list)  # arquivo mantido (no lugar ou em quarentena)


def _por_em_quarentena(orfao: Path) -> str:
    """Arquivo vazio não tem o que guardar (decisão de 04/12/2026): é apagado."""
    if orfao.stat().st_size == 0:
        orfao.unlink()
        return "arquivo vazio, apagado"
    destino = orfao.with_name(orfao.name + SUFIXO_QUARENTENA)
    n = 1
    while destino.exists():  # nunca escreve por cima de outro arquivo guardado
        n += 1
        destino = orfao.with_name(f"{orfao.name}.{n}{SUFIXO_QUARENTENA}")
    orfao.rename(destino)
    return "arquivo em quarentena"


def remuxar_orfaos(data_root: Path, slug: str, *, remuxer=remuxar_sync) -> list[ItemRecover]:
    """A parte demorada do recover: só arquivos, sem catálogo, para poder rodar numa thread (a
    conexão SQLite é da thread principal). A falha de um arquivo não impede os outros."""
    itens = []
    for orfao in listar_parciais_orfaos(data_root, slug):
        try:
            recuperado = remuxer(orfao)
            itens.append(ItemRecover(orfao, recuperado, obter_duracao_ms_via_ffprobe(recuperado)))
        except RemuxAdiado as exc:
            itens.append(ItemRecover(orfao, erro=f"{exc} — arquivo mantido para nova tentativa"))
        except RemuxError as exc:
            try:
                erro = f"{exc} — {_por_em_quarentena(orfao)}"
            except OSError as exc_rename:
                erro = f"{exc} — arquivo mantido (quarentena falhou: {exc_rename})"
            itens.append(ItemRecover(orfao, erro=erro))
        except Exception as exc:
            logger.exception("%s: erro ao recuperar %s", slug, orfao)
            itens.append(ItemRecover(orfao, erro=f"{orfao.name}: {exc} — arquivo mantido"))
    return itens


def registrar_recover(conn: Connection, slug: str, itens: list[ItemRecover]) -> ResultadoRecover:
    """A parte rápida do recover: anota no catálogo o que `remuxar_orfaos` fez."""
    resultado = ResultadoRecover()
    for item in itens:
        if item.recuperado is None:
            registrar_evento(conn, Event(source_slug=slug, kind="recover_failed", message=item.erro))
            resultado.falhas.append(item.orfao)
            continue

        iniciado_em = started_at_do_arquivo(item.recuperado)
        if iniciado_em is not None:
            inserir_segmento(
                conn,
                Segment(
                    source_slug=slug,
                    path=str(item.recuperado),
                    started_at=iniciado_em,
                    bytes=item.recuperado.stat().st_size,
                    duration_ms=item.duracao_ms,
                    state=SegmentState.partial,
                ),
            )
        registrar_evento(
            conn,
            Event(source_slug=slug, kind="recover_partial", message=f"{item.recuperado.name} recuperado"),
        )
        resultado.recuperados.append(item.recuperado)
    return resultado


def recuperar_orfaos(
    conn: Connection, data_root: Path, slug: str, *, remuxer=remuxar_sync
) -> ResultadoRecover:
    """Assume que **nenhum processo de captura está escrevendo nessa fonte agora** — todo
    `.ts.part` encontrado é órfão por definição. Bloqueante: é o do comando `recover`. O `run`
    usa as duas metades em separado (`GerenteDeFontes._recuperar`), com a demorada numa thread."""
    return registrar_recover(conn, slug, remuxar_orfaos(data_root, slug, remuxer=remuxer))


def reconstruir_catalogo_da_fonte(
    conn: Connection, data_root: Path, slug: str, *, obter_duracao_ms=obter_duracao_ms_via_ffprobe
) -> tuple[int, int]:
    """Varre todo `.ts` já promovido e garante que está no catálogo — idempotente. Devolve
    `(novos, já_catalogados)`. Serve tanto pro boot normal (confirmar que nada ficou de
    fora) quanto pro cenário "apaguei o SQLite de propósito" (plano §1.4)."""
    pasta = pasta_base(data_root, slug)
    if not pasta.is_dir():
        return (0, 0)

    novos = ja_catalogados = 0
    for pasta_dia in sorted(p for p in pasta.iterdir() if p.is_dir()):
        for arquivo in sorted(pasta_dia.glob("*.ts")):
            iniciado_em = started_at_do_arquivo(arquivo)
            if iniciado_em is None:
                continue
            if segmento_existe(conn, slug, iniciado_em):
                ja_catalogados += 1
                continue
            inserir_segmento(
                conn,
                Segment(
                    source_slug=slug,
                    path=str(arquivo),
                    started_at=iniciado_em,
                    bytes=arquivo.stat().st_size,
                    duration_ms=obter_duracao_ms(arquivo),
                ),
            )
            novos += 1
    return (novos, ja_catalogados)
