"""Índice de fatias de um segmento — onde cortar o `.ts` de 4 min em pedaços de ~6 s.

Achado em produção (01/12/2026): o Estúdio demorava dezenas de segundos para começar a tocar e
a cada clique na linha do tempo, porque o player baixava o segmento INTEIRO (67 MB na placa HDMI
a 2,25 Mbit/s) do servidor de casa, pela Tailscale e pelo repasse da VM1, antes de mostrar o
primeiro quadro. Com o índice, a playlist entrega cada segmento em pedaços `#EXT-X-BYTERANGE`
(HLS v4) do MESMO arquivo — nada é recodificado nem duplicado em disco.

Os cortes caem em **quadro-chave** de vídeo (cada pedaço começa decodificável); rádio corta em
qualquer pacote de áudio. O 1º corte é sempre o byte 0 (as tabelas PAT/PMT do MPEG-TS estão
no começo; o ffmpeg as repete a cada ~0,1 s, e o hls.js volta até elas quando um pedaço do meio
começa antes delas). Posições do ffprobe são múltiplas de 188 (pacote TS).

`calcular_cortes` é pura (testada sem ffmpeg); `indexar` roda o ffprobe.
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Collection
from pathlib import Path

from lupa_recorder.ferramentas import localizar

ALVO_S = 6.0


def calcular_cortes(
    pacotes: list[tuple[int, float, bool]], *, so_chave: bool, alvo_s: float = ALVO_S
) -> list[list[float]]:
    """`pacotes`: `(byte_pos, pts_s, é_quadro_chave)` na ordem do arquivo. Devolve
    `[[byte_offset, segundos_desde_o_início], ...]`, começando em `[0, 0.0]`."""
    validos = [(pos, pts, chave) for pos, pts, chave in pacotes if pos >= 0]
    if not validos:
        return [[0, 0.0]]
    t0 = min(pts for _, pts, _ in validos)
    cortes: list[list[float]] = [[0, 0.0]]
    for pos, pts, chave in validos:
        t = round(pts - t0, 3)
        if pos <= cortes[-1][0] or t - cortes[-1][1] < alvo_s:
            continue
        if so_chave and not chave:
            continue
        cortes.append([pos, t])
    return cortes


def indexar(caminho: Path, *, tem_video: bool, timeout: float = 30) -> str | None:
    """JSON das fatias, ou None se o ffprobe falhar (o segmento então vai inteiro na playlist,
    como antes — degrada, não quebra)."""
    ffprobe = localizar("ffprobe")
    if not ffprobe:
        return None
    fluxo = "v:0" if tem_video else "a:0"
    try:
        saida = subprocess.run(
            [ffprobe, "-v", "error", "-select_streams", fluxo, "-show_entries",
             "packet=pos,pts_time,flags", "-of", "json", str(caminho)],
            capture_output=True, text=True, timeout=timeout, check=True,
        ).stdout
        brutos = json.loads(saida).get("packets", [])
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    pacotes = []
    for p in brutos:
        try:
            pacotes.append((int(p["pos"]), float(p["pts_time"]), "K" in p.get("flags", "")))
        except (KeyError, ValueError, TypeError):
            continue
    if not pacotes:
        return None
    return json.dumps(calcular_cortes(pacotes, so_chave=tem_video), separators=(",", ":"))


async def preencher_pendentes(conn, fontes_tv: Collection[str], stop_event, *, dias: int = 2, intervalo_s: float = 60, sleep=None) -> None:
    """Indexa, em segundo plano, os segmentos gravados antes do índice existir (ou cujo ffprobe
    falhou na promoção): os dos últimos `dias`, do mais novo para o mais antigo, poucos por
    ciclo — nunca disputa CPU com a captura. Falha vira `[[0, 0.0]]` (segmento inteiro) para não
    tentar de novo para sempre."""
    import asyncio
    from datetime import date, timedelta

    from lupa_recorder.catalog.models import definir_fatias, listar_sem_fatias

    dormir = sleep or asyncio.sleep
    while not stop_event.is_set():
        desde = (date.today() - timedelta(days=dias)).isoformat()
        pendentes = listar_sem_fatias(conn, desde, limite=20)
        for seg in pendentes:
            if stop_event.is_set():
                return
            fatias = await asyncio.to_thread(indexar, Path(seg.path), tem_video=seg.source_slug in fontes_tv)
            definir_fatias(conn, seg.source_slug, seg.started_at, fatias or "[[0,0.0]]")
        await _dormir_ou_parar(dormir, 1 if pendentes else intervalo_s, stop_event)


async def _dormir_ou_parar(dormir, segundos: float, stop_event) -> None:
    """Espera `segundos` OU o pedido de parada, o que vier primeiro. Achado de 04/12/2026: com
    `sleep(60)` puro, o gravador levava de 11 a 40 s para parar (o serviço só espera 30 s)."""
    import asyncio

    parar = asyncio.ensure_future(stop_event.wait())
    esperar = asyncio.ensure_future(dormir(segundos))
    try:
        await asyncio.wait({parar, esperar}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for tarefa in (parar, esperar):
            if not tarefa.done():
                tarefa.cancel()
