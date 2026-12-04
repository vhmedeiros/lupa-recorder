"""Indexador do legado: as pastas do SMI → catálogo do Lupa Leitor. **Só lê.**

O SMI grava `stream-NNN-xxxx.ext` e, ao fechar o bloco, renomeia para `HH.MM.SS-HH.MM.SS.ext`
(horário arredondado ao minuto) e gera um `.jpg`. Aqui só entra bloco **renomeado** e **parado**
(sem escrita há `ESTAVEL_S`): o arquivo em gravação não dá para ler.

Horário real do bloco: **fim da escrita (mtime) − duração** (medida pelo ffprobe). O nome do arquivo
é só aproximado (arredondado ao minuto; na SPO08 o ffmpeg reinicia a cada 4 min e o bloco real
dura ~3min37s).

Pedaços do player (`fatias`, formato do leitor `{"cortes_s": [...]}`): nos quadros-chave, ~6 s cada
(TV); a cada 6 s no rádio (MP3: todo quadro é decodificável). O gravador ignora esse formato.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import sqlite3
import subprocess
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

from lupa_leitor.config import CanalLegado
from lupa_recorder.catalog.db import conectar
from lupa_recorder.catalog.models import (
    Segment,
    SegmentState,
    inserir_segmento,
    listar_segmentos_do_dia,
    marcar_estado,
)
from lupa_recorder.config import SourceKind
from lupa_recorder.ferramentas import localizar

logger = logging.getLogger(__name__)

NOME_BLOCO = re.compile(r"^\d\d\.\d\d\.\d\d-\d\d\.\d\d\.\d\d\.(mp4|mp3)$", re.IGNORECASE)
ESTAVEL_S = 30
ALVO_PEDACO_S = 6.0
INTERVALO_S = 30


@dataclass
class Medida:
    duracao_s: float
    cortes_s: list[float]  # início de cada pedaço do player (o primeiro é 0)


def agrupar_cortes(quadros_chave: list[float], duracao_s: float, alvo_s: float = ALVO_PEDACO_S) -> list[float]:
    """Pontos de corte dos pedaços: quadros-chave espaçados de pelo menos `alvo_s`."""
    cortes: list[float] = []
    for t in sorted(quadros_chave):
        if t < duracao_s and (not cortes or t - cortes[-1] >= alvo_s - 0.001):
            cortes.append(round(t, 3))
    if not cortes or cortes[0] > 0.5:
        cortes.insert(0, 0.0)
    return cortes


def medir(arquivo: Path, kind: SourceKind, *, ffprobe: str | None = None, rodar=subprocess.run) -> Medida | None:
    """Duração + cortes. None se o ffprobe não conseguir ler (arquivo corrompido/em uso)."""
    ffprobe = ffprobe or localizar("ffprobe")
    if not ffprobe:
        raise RuntimeError("ffprobe não encontrado")
    try:
        saida = rodar([ffprobe, "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(arquivo)],
                      capture_output=True, text=True, timeout=60)
    except subprocess.TimeoutExpired:
        return None  # 0.1.10: antes, o tempo esgotado interrompia a volta do canal inteiro
    try:
        duracao = float(saida.stdout.strip())
    except ValueError:
        return None
    if duracao <= 0:
        return None
    if kind == SourceKind.radio or arquivo.suffix.lower() == ".mp3":
        n = int(duracao // ALVO_PEDACO_S)
        return Medida(duracao, [round(i * ALVO_PEDACO_S, 3) for i in range(max(n, 1))])
    try:
        saida = rodar([ffprobe, "-v", "error", "-select_streams", "v", "-skip_frame", "nokey",
                       "-show_entries", "frame=pts_time", "-of", "csv=p=0", str(arquivo)],
                      capture_output=True, text=True, timeout=120)
    except subprocess.TimeoutExpired:
        return None
    quadros = []
    for linha in saida.stdout.splitlines():
        try:
            quadros.append(float(linha.strip().rstrip(",")))
        except ValueError:
            continue
    return Medida(duracao, agrupar_cortes(quadros, duracao))


def blocos_prontos(pasta: Path, agora_ts: float) -> list[Path]:
    """Blocos renomeados e parados há `ESTAVEL_S` — o que pode entrar no catálogo."""
    try:
        arquivos = list(pasta.iterdir())
    except OSError:
        return []
    prontos = []
    for f in arquivos:
        if not NOME_BLOCO.match(f.name):
            continue
        try:
            st = f.stat()
        except OSError:
            continue
        if st.st_size > 0 and agora_ts - st.st_mtime >= ESTAVEL_S:
            prontos.append(f)
    # do mais novo para o mais antigo: o Estúdio fica útil logo, mesmo quando há um dia inteiro
    # para pôr em dia (achado de campo 02/12/2026 na BOV06: ~2.800 blocos de ontem antes dos de hoje)
    return sorted(prontos, reverse=True)


def _assinatura(arquivo: Path) -> tuple[float, int] | None:
    try:
        st = arquivo.stat()
    except OSError:
        return None
    return (st.st_mtime, st.st_size)


def indexar_pasta(conn: sqlite3.Connection, canal: CanalLegado, pasta: Path, dia_catalogo: str, *,
                  agora_ts: float, conhecidos: set[str], medir_fn: Callable[..., Medida | None] = medir,
                  cancelado: Callable[[], bool] = lambda: False,
                  recusados: dict[str, tuple[float, int]] | None = None) -> int:
    """Indexa os blocos novos de UMA pasta do legado. Devolve quantos entraram. Para no meio se
    `cancelado()` (o canal foi parado ou alterado na Lupa — não espera o lote inteiro).

    `recusados` (0.1.10): arquivo que não entra (ffprobe não lê ou demora demais, ou horário igual
    ao de outro bloco) fica anotado com a data e o tamanho, e só é tentado de novo se mudar.
    Antes, era medido de novo a cada 30 s, para sempre."""
    recusados = {} if recusados is None else recusados
    novos = 0
    for arquivo in blocos_prontos(pasta, agora_ts):
        if cancelado():
            break
        caminho = str(arquivo)
        if caminho in conhecidos:
            continue
        assinatura = _assinatura(arquivo)
        if assinatura is None or recusados.get(caminho) == assinatura:
            continue
        medida = medir_fn(arquivo, canal.kind)
        if medida is None:
            recusados[caminho] = assinatura
            logger.warning("%s: %s não foi lido pelo ffprobe; só tento de novo se o arquivo mudar",
                           canal.slug, arquivo.name)
            continue
        mtime = assinatura[0]
        inicio = datetime.fromtimestamp(mtime) - timedelta(seconds=medida.duracao_s)
        id_seg = inserir_segmento(conn, Segment(
            source_slug=canal.slug,
            path=caminho,
            started_at=inicio.isoformat(timespec="seconds"),  # mesmo formato do gravador
            bytes=arquivo.stat().st_size,
            duration_ms=round(medida.duracao_s * 1000),
            archive_profile="copy",
            fatias=json.dumps({"cortes_s": medida.cortes_s}),
        ))
        dono = conn.execute("SELECT path FROM segment WHERE id = ?", (id_seg,)).fetchone()
        if dono is None or dono[0] != caminho:
            # outro bloco já ocupa este horário: o catálogo ignorou este arquivo
            recusados[caminho] = assinatura
            logger.warning("%s: %s tem o mesmo horário de outro bloco; fica de fora", canal.slug, arquivo.name)
            continue
        conhecidos.add(caminho)
        novos += 1
    return novos


def reconciliar(conn: sqlite3.Connection, slug: str, dia_iso: str) -> int:
    """Bloco que o `LimparArquivo` do legado apagou → `purged` no catálogo. **Nunca apaga nada.**"""
    sumidos = 0
    for seg in listar_segmentos_do_dia(conn, slug, dia_iso):
        if seg.state != SegmentState.purged and not Path(seg.path).exists():
            marcar_estado(conn, slug, seg.started_at, SegmentState.purged)
            sumidos += 1
    return sumidos


def dias_antigos(conn: sqlite3.Connection, slug: str, antes_de: str) -> list[str]:
    """Dias, antes de `antes_de`, com algum bloco ainda dado como existente."""
    return [d for (d,) in conn.execute(
        "SELECT DISTINCT substr(started_at, 1, 10) FROM segment WHERE source_slug = ? AND state != 'purged' "
        "AND started_at < ? ORDER BY 1", (slug, antes_de))]


def dias_para_olhar(hoje: date) -> list[str]:
    """A pasta de hoje e a de ontem (o bloco da virada da meia-noite cai na pasta de ontem) —
    HOJE PRIMEIRO, para o Estúdio ter o dia corrente o quanto antes."""
    return [hoje.isoformat(), (hoje - timedelta(days=1)).isoformat()]


def ciclo(conn: sqlite3.Connection, canal: CanalLegado, *, agora: datetime | None = None,
          medir_fn: Callable[..., Medida | None] = medir, cancelado: Callable[[], bool] = lambda: False,
          recusados: dict[str, tuple[float, int]] | None = None, dia_antigo: str | None = None) -> int:
    """`dia_antigo` (0.1.10): mais um dia, além de hoje e ontem, para conferir se os arquivos ainda
    existem. Antes, o que o legado apagava antes de ontem continuava "disponível" e dava erro."""
    agora = agora or datetime.now()
    novos = 0
    for dia in dias_para_olhar(agora.date()):
        if cancelado():
            break
        conhecidos = {s.path for s in listar_segmentos_do_dia(conn, canal.slug, dia, incluir_purgados=True)}
        # o catálogo é organizado pelo início real; o bloco pode ter começado na véspera
        vespera = (date.fromisoformat(dia) - timedelta(days=1)).isoformat()
        conhecidos |= {s.path for s in listar_segmentos_do_dia(conn, canal.slug, vespera, incluir_purgados=True)}
        novos += indexar_pasta(conn, canal, canal.pasta_do_dia(dia), dia, agora_ts=agora.timestamp(),
                               conhecidos=conhecidos, medir_fn=medir_fn, cancelado=cancelado, recusados=recusados)
        reconciliar(conn, canal.slug, dia)
    if dia_antigo and not cancelado():
        reconciliar(conn, canal.slug, dia_antigo)
    return novos


class IndexadorCanal:
    """Laço de UM canal (o equivalente do supervisor do gravador, para o GerenteLeitor). Cada ciclo
    roda numa thread com a PRÓPRIA conexão SQLite (o sqlite3 não compartilha conexão entre threads;
    o catálogo está em WAL, então leitura e escrita concorrentes convivem)."""

    def __init__(self, canal: CanalLegado, caminho_db: Path, *, intervalo_s: float = INTERVALO_S,
                 medir_fn: Callable[..., Medida | None] = medir):
        self.source = canal
        self.caminho_db = caminho_db
        self.intervalo_s = intervalo_s
        self.medir_fn = medir_fn
        self.estado = "parado"
        self.ultimo_erro = ""
        self._cancelar = threading.Event()
        self.recusados: dict[str, tuple[float, int]] = {}
        self._dias_antigos: list[str] = []  # um por volta; quando acaba, a lista é refeita

    def _um_ciclo(self) -> int:
        conn = conectar(self.caminho_db)
        try:
            if not self._dias_antigos:
                ontem = (date.today() - timedelta(days=1)).isoformat()
                self._dias_antigos = dias_antigos(conn, self.source.slug, ontem)
            dia_antigo = self._dias_antigos.pop(0) if self._dias_antigos else None
            return ciclo(conn, self.source, medir_fn=self.medir_fn, cancelado=self._cancelar.is_set,
                         recusados=self.recusados, dia_antigo=dia_antigo)
        finally:
            conn.close()

    async def run_forever(self, parar: asyncio.Event) -> None:
        self.estado = "rodando"
        vigia = asyncio.ensure_future(parar.wait())
        vigia.add_done_callback(lambda _: self._cancelar.set())  # interrompe o lote no próximo arquivo
        while not parar.is_set():
            try:
                novos = await asyncio.to_thread(self._um_ciclo)
                if novos:
                    logger.info("%s: %d bloco(s) novo(s) do legado", self.source.slug, novos)
                pasta = self.source.pasta_do_dia(date.today().isoformat())
                self.estado = "rodando" if pasta.parent.exists() else "sem_pasta"
                self.ultimo_erro = ""
            except Exception as exc:  # um canal com problema nunca derruba os outros
                logger.exception("%s: erro ao ler o legado", self.source.slug)
                self.estado, self.ultimo_erro = "erro", str(exc)[:300]
            try:
                await asyncio.wait_for(parar.wait(), timeout=self.intervalo_s)
            except TimeoutError:
                pass
        self.estado = "parado"
