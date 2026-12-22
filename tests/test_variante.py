"""Qualidade do canal HLS (0.3.45): escolher a variante da playlist principal."""

from __future__ import annotations

import asyncio
import shutil
import subprocess

import pytest

from lupa_recorder.capture.strategies.hls import HlsStrategy
from lupa_recorder.config import SourceConfig
from lupa_recorder.resolve import StaticResolver, criar_resolver
from lupa_recorder.resolve.base import ResolvedInput
from lupa_recorder.resolve.variante import VarianteResolver, altura_maxima, escolher_programa

# como a da Globo DF (22/12): 360p primeiro, duas de 720p
GLOBO = """#EXTM3U
#EXT-X-STREAM-INF:BANDWIDTH=1218000,RESOLUTION=640x360,CODECS="avc1.4d401e,mp4a.40.2"
v360.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=1700000,RESOLUTION=768x432,CODECS="avc1.4d401e,mp4a.40.2"
v432.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=2500000,RESOLUTION=1280x720,CODECS="avc1.4d401f,mp4a.40.2"
v720a.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=3800000,RESOLUTION=1280x720,CODECS="avc1.4d401f,mp4a.40.2"
v720b.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=6000000,RESOLUTION=1920x1080,CODECS="avc1.640028,mp4a.40.2"
v1080.m3u8
#EXT-X-I-FRAME-STREAM-INF:BANDWIDTH=200000,RESOLUTION=1920x1080,URI="iframe.m3u8"
"""
TV = {"id": 1, "slug": "tv-globo-df", "kind": "tv", "protocol": "hls", "url": "https://x.exemplo/master.m3u8"}


@pytest.mark.parametrize(("perfil", "altura"), [("720p", 720), ("1080", 1080), (" 480P ", 480), ("", None),
                                                 (None, None), ("alta", None), ("best", None)])
def test_altura_maxima(perfil, altura):
    assert altura_maxima(perfil) == altura


def test_escolhe_a_maior_ate_a_altura_e_desempata_pelo_bitrate():
    assert escolher_programa(GLOBO, 720) == 3  # a 720p de 3,8 Mb/s
    assert escolher_programa(GLOBO, 1080) == 4
    assert escolher_programa(GLOBO, 480) == 1
    assert escolher_programa(GLOBO, 240) == 0  # nenhuma cabe: a menor


def test_sem_o_que_escolher():
    uma = "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1,RESOLUTION=640x360\na.m3u8\n"
    sem_resolucao = "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1\na.m3u8\n#EXT-X-STREAM-INF:BANDWIDTH=2\nb.m3u8\n"
    variante = "#EXTM3U\n#EXT-X-TARGETDURATION:6\n#EXTINF:6,\nseg1.ts\n"
    assert escolher_programa(uma, 720) is None
    assert escolher_programa(sem_resolucao, 720) is None
    assert escolher_programa(variante, 720) is None


def test_mapa_do_ffmpeg():
    tv = HlsStrategy(SourceConfig(**TV))
    assert tv.map_args_do_link(ResolvedInput(urls=["u"], programa=3)) == ["-map", "0:p:3:v:0", "-map", "0:p:3:a:0"]
    assert tv.map_args_do_link(ResolvedInput(urls=["u"])) == ["-map", "0:v:0", "-map", "0:a:0"]
    radio = HlsStrategy(SourceConfig(**{**TV, "slug": "radio-x", "kind": "radio"}))
    assert radio.map_args_do_link(ResolvedInput(urls=["u"], programa=1)) == ["-map", "0:p:1:a:0"]


def test_so_canal_hls_com_qualidade_escolhe():
    assert isinstance(criar_resolver(SourceConfig(**TV, quality_profile="720p")), VarianteResolver)
    assert isinstance(criar_resolver(SourceConfig(**TV)), StaticResolver)
    yt = SourceConfig(id=2, slug="tv-sbt", kind="tv", protocol="youtube", url_resolver="yt_dlp",
                      url="https://www.youtube.com/@SBT/live", quality_profile="720p")
    assert not isinstance(criar_resolver(yt), VarianteResolver)


def test_resolvedor_marca_o_programa_e_falha_fica_na_primeira():
    fonte = SourceConfig(**TV, quality_profile="720p")
    lidos = []

    def ler(resolved):
        lidos.append(resolved.headers)
        return GLOBO

    interno = StaticResolver()
    r = asyncio.run(VarianteResolver(interno, ler=ler).resolve(fonte))
    assert r.programa == 3 and r.urls == [TV["url"]]

    def quebrar(_):
        raise OSError("HTTP 403 em https://x.exemplo/master.m3u8?token=SEGREDO")

    r = asyncio.run(VarianteResolver(interno, ler=quebrar).resolve(fonte))
    assert r.programa is None


def test_aviso_de_falha_nao_leva_o_link(caplog):
    fonte = SourceConfig(**TV, quality_profile="720p")

    def quebrar(_):
        raise OSError("HTTP 403 em https://x.exemplo/master.m3u8?token=SEGREDO")

    asyncio.run(VarianteResolver(StaticResolver(), ler=quebrar).resolve(fonte))
    assert "primeira variante" in caplog.text and "SEGREDO" not in caplog.text


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="sem ffmpeg nesta máquina")
def test_ffmpeg_de_verdade_grava_a_variante_escolhida(tmp_path):
    # o defeito do campo só aparece com o ffmpeg de verdade: 360p listada primeiro, `0:v:0` a pegava
    for nome, tamanho in (("pequena", "160x90"), ("grande", "320x180")):
        subprocess.run(
            ["ffmpeg", "-v", "error", "-nostdin", "-f", "lavfi", "-i", f"testsrc=size={tamanho}:rate=10",
             "-f", "lavfi", "-i", "sine=frequency=440", "-t", "4", "-c:v", "libx264", "-g", "10", "-c:a", "aac",
             "-f", "hls", "-hls_time", "2", "-hls_list_size", "0", str(tmp_path / f"{nome}.m3u8")],
            check=True,
        )
    (tmp_path / "master.m3u8").write_text(
        "#EXTM3U\n"
        "#EXT-X-STREAM-INF:BANDWIDTH=200000,RESOLUTION=160x90\npequena.m3u8\n"
        "#EXT-X-STREAM-INF:BANDWIDTH=600000,RESOLUTION=320x180\ngrande.m3u8\n"
    )
    programa = escolher_programa((tmp_path / "master.m3u8").read_text(), 720)
    assert programa == 1
    estrategia = HlsStrategy(SourceConfig(**{**TV, "url": str(tmp_path / "master.m3u8")}))
    resolved = ResolvedInput(urls=[str(tmp_path / "master.m3u8")], programa=programa)
    saida = tmp_path / "saida.ts"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-nostdin", "-allowed_extensions", "ALL", *estrategia.build_input(resolved)[:-2],
         "-i", resolved.urls[0], *estrategia.map_args_do_link(resolved), "-c", "copy", "-f", "mpegts", str(saida)],
        check=True,
    )
    medida = subprocess.run(["ffmpeg", "-hide_banner", "-nostdin", "-i", str(saida)], capture_output=True, text=True)
    videos = [linha for linha in medida.stderr.splitlines() if "Video:" in linha]
    assert len(videos) == 1 and "320x180" in videos[0]
    assert any("Audio:" in linha for linha in medida.stderr.splitlines())
