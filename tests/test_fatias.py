"""Playlist em pedaços (#EXT-X-BYTERANGE) — achado em produção 01/12/2026: o Estúdio baixava
o segmento de 4 min inteiro (67 MB) antes de tocar."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime

from lupa_recorder.capture import fatias as modulo
from lupa_recorder.capture.fatias import calcular_cortes, preencher_pendentes
from lupa_recorder.catalog.db import conectar
from lupa_recorder.catalog.models import Segment, inserir_segmento, listar_segmentos
from lupa_recorder.http.playlist import EntradaSegmento, montar_playlist


def _pacotes_video(segundos=30, gop=2.0, fps=30):
    """um pacote por quadro; quadro-chave a cada `gop` s; posição cresce 188 por pacote"""
    lista = []
    for n in range(int(segundos * fps)):
        t = 1.4 + n / fps  # o 1º PTS do arquivo não é zero (-reset_timestamps deixa ~1,4 s)
        lista.append((376 + n * 188 * 10, t, n % int(gop * fps) == 0))
    return lista


def test_cortes_de_video_caem_em_quadro_chave_a_cada_6s():
    cortes = calcular_cortes(_pacotes_video(), so_chave=True)
    assert cortes[0] == [0, 0.0]  # sempre do começo (PAT/PMT)
    tempos = [t for _, t in cortes]
    assert tempos == [0.0, 6.0, 12.0, 18.0, 24.0]
    assert all(pos % 188 == 0 for pos, _ in cortes)


def test_audio_corta_em_qualquer_pacote():
    pacotes = [(n * 188, n * 0.5, False) for n in range(40)]
    cortes = calcular_cortes(pacotes, so_chave=False)
    assert [t for _, t in cortes] == [0.0, 6.0, 12.0, 18.0]


def test_sem_pacotes_vale_o_arquivo_inteiro():
    assert calcular_cortes([], so_chave=True) == [[0, 0.0]]


def test_playlist_entrega_pedacos_com_byterange():
    inicio = datetime.fromisoformat("2026-12-01T14:00:00-03:00")
    entrada = EntradaSegmento(
        started_at=inicio,
        url="../../seg/tv-band/2026-12-01/140000.ts?e=1&s=x",
        duration_ms=240_000,
        fatias=[[0, 0.0], [1_000_000, 6.0], [2_000_000, 12.0]],
        tamanho=67_000_000,
    )
    m3u8 = montar_playlist([entrada], dia_corrente=False, segment_seconds=240)
    assert "#EXT-X-VERSION:4" in m3u8
    assert m3u8.count("#EXT-X-BYTERANGE:") == 3
    assert "#EXT-X-BYTERANGE:1000000@0" in m3u8
    assert "#EXT-X-BYTERANGE:65000000@2000000" in m3u8  # o último vai até o fim do arquivo
    assert "#EXT-X-PROGRAM-DATE-TIME:2026-12-01T14:00:06.000-03:00" in m3u8
    assert "#EXTINF:228.000," in m3u8  # 240 - 12
    assert "#EXT-X-TARGETDURATION:228" in m3u8


def test_segmento_sem_indice_continua_inteiro():
    inicio = datetime.fromisoformat("2026-12-01T14:00:00-03:00")
    m3u8 = montar_playlist(
        [EntradaSegmento(started_at=inicio, url="a.ts", duration_ms=240_000)],
        dia_corrente=False,
        segment_seconds=240,
    )
    assert "#EXT-X-VERSION:3" in m3u8 and "BYTERANGE" not in m3u8


async def test_preenchimento_indexa_pendentes_e_nao_repete_falha(tmp_path, monkeypatch):
    conn = conectar(tmp_path / "c.sqlite3")
    hoje = datetime.now().strftime("%Y-%m-%d")
    for hhmmss in ("10:00:00", "10:04:00"):
        inserir_segmento(conn, Segment(source_slug="tv-x", path=str(tmp_path / hhmmss), started_at=f"{hoje}T{hhmmss}", bytes=10))
    chamadas = []

    def indexar_falso(caminho, *, tem_video):
        chamadas.append((caminho.name, tem_video))
        return json.dumps([[0, 0.0], [5, 6.0]]) if caminho.name == "10:04:00" else None

    monkeypatch.setattr(modulo, "indexar", indexar_falso)
    parar = asyncio.Event()

    async def dormir(_s):
        parar.set()

    await preencher_pendentes(conn, {"tv-x"}, parar, sleep=dormir)
    fatias = {s.started_at[-8:]: s.fatias for s in listar_segmentos(conn)}
    assert fatias["10:04:00"] == "[[0, 0.0], [5, 6.0]]"
    assert fatias["10:00:00"] == "[[0,0.0]]"  # falhou: marca "inteiro" e não tenta de novo
    assert {c[1] for c in chamadas} == {True}
    conn.close()


async def test_pedido_de_parada_nao_espera_o_intervalo(tmp_path):
    """Achado de 04/12/2026: a espera de 60 s sem olhar o pedido segurava a parada do gravador."""
    conn = conectar(tmp_path / "c.sqlite3")
    parar = asyncio.Event()
    tarefa = asyncio.ensure_future(preencher_pendentes(conn, set(), parar, intervalo_s=60))
    await asyncio.sleep(0.05)
    parar.set()
    await asyncio.wait_for(tarefa, timeout=1)
    conn.close()
