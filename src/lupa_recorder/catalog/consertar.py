"""Conserta registros de blocos anotados antes da hora (0.3.5).

Até a 0.3.2, um bloco ainda aberto podia entrar no catálogo vazio: 0 byte, sem duração e com o
índice de pedaços incompleto. Aqui cada registro errado é medido de novo, a partir do arquivo.
Só o catálogo muda; nenhum arquivo de gravação é tocado.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from lupa_recorder.capture.fatias import indexar
from lupa_recorder.catalog.models import Segment, listar_segmentos
from lupa_recorder.catalog.recover import obter_duracao_ms_via_ffprobe

IDADE_MINIMA = timedelta(minutes=30)  # bloco recente pode ainda estar sendo anotado


@dataclass
class ResultadoConserto:
    errados: int = 0
    consertados: int = 0
    sem_medida: int = 0  # arquivo que não deu para medir: o registro fica como está


def achar_errados(conn: sqlite3.Connection, agora: datetime | None = None) -> list[tuple[Segment, int]]:
    """Registros com tamanho diferente do arquivo, com o tamanho certo. Arquivo ausente ou vazio
    fica de fora: não há o que medir."""
    limite = ((agora or datetime.now()) - IDADE_MINIMA).isoformat()
    errados = []
    for seg in listar_segmentos(conn):
        if seg.state.value == "purged" or seg.started_at > limite:
            continue
        try:
            tamanho = Path(seg.path).stat().st_size
        except OSError:
            continue
        if tamanho > 0 and tamanho != seg.bytes:
            errados.append((seg, tamanho))
    return errados


def copiar_catalogo(conn: sqlite3.Connection, destino: Path) -> None:
    copia = sqlite3.connect(destino)
    try:
        conn.backup(copia)
    finally:
        copia.close()


def consertar(
    conn: sqlite3.Connection,
    errados: list[tuple[Segment, int]],
    slugs_tv: set[str],
    *,
    medir=obter_duracao_ms_via_ffprobe,
    indexar=indexar,
) -> ResultadoConserto:
    resultado = ResultadoConserto(errados=len(errados))
    for seg, tamanho in errados:
        caminho = Path(seg.path)
        duracao_ms = medir(caminho)
        if duracao_ms is None:
            resultado.sem_medida += 1
            continue
        fatias = indexar(caminho, tem_video=seg.source_slug in slugs_tv)
        cur = conn.execute(
            # a limpeza pode ter apagado o bloco no meio: aí não mexe
            "UPDATE segment SET bytes = ?, duration_ms = ?, fatias = ? WHERE id = ? AND state != 'purged'",
            (tamanho, duracao_ms, fatias or "[[0,0.0]]", seg.id),
        )
        resultado.consertados += cur.rowcount
    return resultado
