import pytest

from lupa_recorder.capture.strategies import (
    HlsStrategy,
    HttpProgressiveStrategy,
    RtspStrategy,
    StrategyError,
    YoutubeStrategy,
    criar_estrategia,
)
from lupa_recorder.config import SourceConfig
from lupa_recorder.resolve.base import ResolvedInput

FONTE_RADIO_HTTP = {
    "id": 1,
    "slug": "radio-teste",
    "kind": "radio",
    "protocol": "http",
    "url": "http://exemplo.com/stream",
}

FONTE_TV_HLS = {
    "id": 2,
    "slug": "tv-teste",
    "kind": "tv",
    "protocol": "hls",
    "url": "https://exemplo.com/live.m3u8",
}

FONTE_TV_YOUTUBE = {
    "id": 3,
    "slug": "tv-youtube-teste",
    "kind": "tv",
    "protocol": "youtube",
    "url": "https://youtube.com/watch?v=abc",
    "url_resolver": "yt_dlp",
}


class TestHlsStrategy:
    def test_nunca_usa_reconnect(self):
        estrategia = HlsStrategy(SourceConfig(**FONTE_TV_HLS))
        cmd = estrategia.build_input(ResolvedInput(urls=["https://x.com/live.m3u8"]))
        assert "-reconnect" not in cmd
        assert cmd == ["-i", "https://x.com/live.m3u8"]

    def test_map_args_tv(self):
        estrategia = HlsStrategy(SourceConfig(**FONTE_TV_HLS))
        assert estrategia.map_args() == ["-map", "0:v:0", "-map", "0:a:0"]


class TestHttpProgressiveStrategy:
    def test_usa_reconnect(self):
        estrategia = HttpProgressiveStrategy(SourceConfig(**FONTE_RADIO_HTTP))
        cmd = estrategia.build_input(ResolvedInput(urls=["http://exemplo.com/stream"]))
        assert "-reconnect" in cmd
        assert cmd[-2:] == ["-i", "http://exemplo.com/stream"]

    def test_map_args_radio_so_audio(self):
        estrategia = HttpProgressiveStrategy(SourceConfig(**FONTE_RADIO_HTTP))
        assert estrategia.map_args() == ["-map", "0:a:0"]


class TestRtspStrategy:
    def test_usa_rtsp_transport_tcp(self):
        fonte = SourceConfig(**{**FONTE_TV_HLS, "protocol": "rtsp", "url": "rtsp://exemplo.com/canal"})
        estrategia = RtspStrategy(fonte)
        cmd = estrategia.build_input(ResolvedInput(urls=["rtsp://exemplo.com/canal"]))
        assert "-rtsp_transport" in cmd
        assert "tcp" in cmd


class TestYoutubeStrategy:
    def test_duas_entradas_com_thread_queue_size(self):
        estrategia = YoutubeStrategy(SourceConfig(**FONTE_TV_YOUTUBE))
        cmd = estrategia.build_input(ResolvedInput(urls=["https://video.url", "https://audio.url"]))
        assert cmd.count("-thread_queue_size") == 2
        assert cmd[cmd.index("https://video.url") - 2] == "1024"
        assert cmd[cmd.index("https://audio.url") - 2] == "4096"  # o áudio espera o vídeo na fila
        # 0.3.37: tempo real de cada entrada, senão o som sai adiantado (SBT, 22/12/2026)
        assert cmd[0] == "-copyts"
        assert "https://video.url" in cmd
        assert "https://audio.url" in cmd

    def test_map_args_video_e_audio_de_inputs_diferentes(self):
        estrategia = YoutubeStrategy(SourceConfig(**FONTE_TV_YOUTUBE))
        assert estrategia.map_args() == ["-map", "0:v:0", "-map", "1:a:0", "-max_interleave_delta", "0"]

    def test_numero_errado_de_urls_levanta_erro(self):
        estrategia = YoutubeStrategy(SourceConfig(**FONTE_TV_YOUTUBE))
        with pytest.raises(ValueError, match="2 URLs"):
            estrategia.build_input(ResolvedInput(urls=["só-uma-url"]))


class TestCriarEstrategia:
    @pytest.mark.parametrize(
        ("protocolo", "fonte_base", "classe_esperada"),
        [
            ("hls", FONTE_TV_HLS, HlsStrategy),
            ("http", FONTE_RADIO_HTTP, HttpProgressiveStrategy),
            ("rtsp", {**FONTE_TV_HLS, "url": "rtsp://x.com/c"}, RtspStrategy),
            ("youtube", FONTE_TV_YOUTUBE, YoutubeStrategy),
        ],
    )
    def test_mapeia_protocolo_pra_estrategia_certa(self, protocolo, fonte_base, classe_esperada):
        fonte = SourceConfig(**{**fonte_base, "protocol": protocolo})
        assert isinstance(criar_estrategia(fonte), classe_esperada)

    def test_protocolo_sem_estrategia_levanta_erro_claro(self):
        # dvb é rejeitado no cadastro (SourceConfig) antes de chegar aqui — simulamos um
        # protocolo desconhecido só pra confirmar que criar_estrategia() não engole em
        # silêncio um caso não mapeado.
        fonte = SourceConfig(**FONTE_TV_HLS).model_copy(update={"protocol": "desconhecido"})
        with pytest.raises(StrategyError, match="sem estratégia"):
            criar_estrategia(fonte)


async def test_preflight_e_teardown_sao_no_op_por_padrao():
    estrategia = HlsStrategy(SourceConfig(**FONTE_TV_HLS))
    await estrategia.preflight()
    await estrategia.teardown()


# ── cabeçalhos do link até o ffmpeg (0.3.32, E3 do plano de renovação de link) ──

CABECALHOS = {"User-Agent": "Mozilla/5.0", "Referer": "https://site/", "Origin": "https://site", "Cookie": "a=1"}


def test_hls_passa_os_cabecalhos_antes_do_i():
    cmd = HlsStrategy(SourceConfig(**FONTE_TV_HLS)).build_input(
        ResolvedInput(urls=["https://x.com/live.m3u8"], headers=CABECALHOS)
    )
    assert cmd == [
        "-user_agent", "Mozilla/5.0",
        "-referer", "https://site/",
        "-headers", "Origin: https://site\r\nCookie: a=1\r\n",
        "-i", "https://x.com/live.m3u8",
    ]
    assert "-reconnect" not in cmd


def test_http_passa_os_cabecalhos_e_mantem_o_reconnect():
    cmd = HttpProgressiveStrategy(SourceConfig(**FONTE_RADIO_HTTP)).build_input(
        ResolvedInput(urls=["http://exemplo.com/stream"], headers={"referer": "https://radio/"})
    )
    assert "-reconnect" in cmd
    assert cmd[-4:] == ["-referer", "https://radio/", "-i", "http://exemplo.com/stream"]


@pytest.mark.parametrize(
    "cabecalhos",
    [{"X-A": "1\r\nX-Injetado: 2"}, {"X-A\nB": "1"}, {"Com:Dois-Pontos": "1"}, {"": "1"}],
)
def test_cabecalho_com_quebra_de_linha_e_recusado(cabecalhos):
    with pytest.raises(StrategyError, match="cabeçalho inválido"):
        HlsStrategy(SourceConfig(**FONTE_TV_HLS)).build_input(ResolvedInput(urls=["https://x"], headers=cabecalhos))
