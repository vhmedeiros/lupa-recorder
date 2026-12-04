"""Placa de captura HDMI (`protocol=v4l2`) e a saída ao vivo via `tee` — MVP 20/12/2026.

O ffmpeg de verdade (placa, muxer `tee`/`hls`) é validado na máquina de gravação (limitação
conhecida do sandbox, ver CLAUDE.md); aqui fica a montagem do comando e as regras de config.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

import pytest
from pydantic import ValidationError

from lupa_recorder.capture.strategies import V4l2Strategy, criar_estrategia
from lupa_recorder.capture.strategies.base import StrategyError
from lupa_recorder.capture.supervisor import SourceSupervisor
from lupa_recorder.config import ChannelsConfig, Config, SourceConfig
from lupa_recorder.health.checks import Status, checar_placas_captura
from lupa_recorder.http.dia import TrechoSegmento, resumir_dia
from lupa_recorder.resolve.base import ResolvedInput
from lupa_recorder.resolve.static import StaticResolver

DEV = "/dev/v4l/by-path/pci-0000:00:14.0-usb-0:4:1.0-video-index0"
PLACA = {
    "id": 9,
    "slug": "tv-band",
    "kind": "tv",
    "protocol": "v4l2",
    "video_device": DEV,
    "audio_device": "hw:CARD=MS2109,DEV=0",
    "archive_profile": "x264-720p",
}
REDE = {
    "id": 1,
    "slug": "tv-cultura",
    "kind": "tv",
    "protocol": "hls",
    "url": "https://exemplo/live.m3u8",
}


# ── config ────────────────────────────────────────────────────────────────────


def test_placa_valida():
    fonte = SourceConfig(**PLACA)
    assert fonte.perfil_encode is not None and fonte.perfil_encode.altura == 720
    assert fonte.input_format == "mjpeg" and fonte.video_size == "1280x720"


@pytest.mark.parametrize(
    ("override", "mensagem"),
    [
        ({"archive_profile": "copy"}, "perfil de encode"),
        ({"video_device": None}, "video_device"),
        ({"url": "https://x"}, "não usa url"),
        ({"kind": "radio", "thumbnails": False}, "kind=tv"),
        ({"video_size": "grande"}, "video_size"),
    ],
)
def test_placa_invalida(override, mensagem):
    with pytest.raises(ValidationError, match=mensagem):
        SourceConfig(**{**PLACA, **override})


def test_fonte_de_rede_nao_aceita_perfil_de_encode_nem_device():
    with pytest.raises(ValidationError, match="não vale pra fonte de rede"):
        SourceConfig(**{**REDE, "archive_profile": "x264-720p"})
    with pytest.raises(ValidationError, match="só valem pra protocol=v4l2"):
        SourceConfig(**{**REDE, "video_device": DEV})


# ── estratégia ────────────────────────────────────────────────────────────────


def test_estrategia_monta_duas_entradas_e_encode_navegavel():
    est = criar_estrategia(SourceConfig(**PLACA))
    assert isinstance(est, V4l2Strategy)

    entrada = est.build_input(ResolvedInput(urls=[DEV, "hw:CARD=MS2109,DEV=0"]))
    assert entrada[entrada.index("-f") + 1] == "v4l2"
    assert entrada[entrada.index("-input_format") + 1] == "mjpeg"
    assert "alsa" in entrada and entrada.count("-thread_queue_size") == 2
    # som e imagem no mesmo relógio: -ts vale para a imagem, -isync para o som (posição importa)
    fim_video, inicio_som = entrada.index("-i"), entrada.index("alsa")
    assert entrada[entrada.index("-ts") + 1] == "abs" and entrada.index("-ts") < fim_video
    assert entrada[inicio_som + 1 : inicio_som + 4] == ["-isync", "0", "-i"]
    assert est.map_args() == ["-map", "0:v:0", "-map", "1:a:0"]

    codec = est.codec_args()
    filtro = codec[codec.index("-vf") + 1]
    # achado de campo 01/12: sem isso sai H.264 High 4:2:2, que navegador não toca
    assert "format=yuv420p" in filtro and "in_range=pc:out_range=tv" in filtro
    assert codec[codec.index("-c:v") + 1] == "libx264"
    assert codec[codec.index("-g") + 1] == "60"  # keyframe a cada 2 s a 30 fps
    assert codec[codec.index("-c:a") + 1] == "aac"


def test_estrategia_sem_audio():
    est = criar_estrategia(SourceConfig(**{**PLACA, "audio_device": None}))
    assert est.map_args() == ["-map", "0:v:0"]
    assert "-c:a" not in est.codec_args()


def test_estrategia_yuyv_nao_converte_faixa():
    est = criar_estrategia(SourceConfig(**{**PLACA, "input_format": "yuyv422"}))
    filtro = est.codec_args()[est.codec_args().index("-vf") + 1]
    assert "in_range" not in filtro and "format=yuv420p" in filtro


async def test_preflight_acusa_placa_desconectada(tmp_path):
    est = criar_estrategia(SourceConfig(**{**PLACA, "video_device": str(tmp_path / "nada")}))
    with pytest.raises(StrategyError, match="não existe"):
        await est.preflight()


async def test_resolver_estatico_devolve_os_devices():
    resolvido = await StaticResolver().resolve(SourceConfig(**PLACA))
    assert resolvido.urls == [DEV, "hw:CARD=MS2109,DEV=0"]


# ── comando: arquivo de 4 min + ao vivo via tee ───────────────────────────────


def test_comando_sem_ao_vivo_e_o_de_sempre(tmp_path):
    sup = SourceSupervisor(SourceConfig(**REDE), tmp_path / "acervo")
    cmd = sup._montar_comando(ResolvedInput(urls=[REDE["url"]]))
    assert cmd[cmd.index("-c") + 1] == "copy"
    assert cmd[cmd.index("-f", cmd.index("-c")) + 1] == "segment"
    assert "tee" not in cmd
    # grava cada pacote na hora: ffmpeg forçado a parar não perde o fim do bloco (0.3.6)
    assert cmd[cmd.index("-segment_format_options") + 1] == "flush_packets=1"


def test_comando_com_ao_vivo_usa_tee(tmp_path):
    sup = SourceSupervisor(SourceConfig(**REDE), tmp_path / "acervo", live_root=tmp_path / "live")
    cmd = sup._montar_comando(ResolvedInput(urls=[REDE["url"]]))
    assert cmd[-3:-1] == ["-f", "tee"]
    acervo, ao_vivo = cmd[-1].split("|")
    assert acervo.startswith("[f=segment:segment_time=240:segment_atclocktime=1")
    assert ":segment_format_options=flush_packets=1]" in acervo and acervo.endswith(".ts.part")
    assert ao_vivo.startswith("[f=hls:hls_time=2:")
    assert "onfail=ignore]" in ao_vivo  # ao vivo nunca derruba a gravação
    assert ao_vivo.endswith(f"{tmp_path / 'live' / 'tv-cultura'}/index.m3u8")


def test_comando_da_placa_codifica_antes_do_tee(tmp_path):
    sup = SourceSupervisor(SourceConfig(**PLACA), tmp_path / "acervo", live_root=tmp_path / "live")
    cmd = sup._montar_comando(ResolvedInput(urls=[DEV, "hw:CARD=MS2109,DEV=0"]))
    assert cmd.index("libx264") < cmd.index("tee")
    assert "copy" not in cmd


def test_fonte_com_live_false_nao_usa_tee(tmp_path):
    fonte = SourceConfig(**{**REDE, "live": False})
    sup = SourceSupervisor(fonte, tmp_path / "acervo", live_root=tmp_path / "live")
    assert sup.pasta_ao_vivo is None
    assert "tee" not in sup._montar_comando(ResolvedInput(urls=[REDE["url"]]))


def test_preparar_ao_vivo_limpa_sobra_de_sessao_anterior(tmp_path):
    sup = SourceSupervisor(SourceConfig(**REDE), tmp_path / "acervo", live_root=tmp_path / "live")
    pasta = tmp_path / "live" / "tv-cultura"
    pasta.mkdir(parents=True)
    (pasta / "3.ts").write_bytes(b"velho")
    sup._preparar_ao_vivo()
    assert pasta.is_dir() and list(pasta.iterdir()) == []


# ── doctor ────────────────────────────────────────────────────────────────────


def _cfg(*fontes):
    return Config.model_construct(
        agent=None, channels=ChannelsConfig(sources=[SourceConfig(**f) for f in fontes])
    )


def test_doctor_placa_presente_e_ausente():
    cs = checar_placas_captura(_cfg(PLACA), existe=lambda _: True)
    assert [c.status for c in cs] == [Status.ok]
    cs = checar_placas_captura(_cfg(PLACA), existe=lambda _: False)
    assert cs[0].status == Status.falha and "desconectada" in cs[0].detalhe


def test_doctor_duas_fontes_no_mesmo_device():
    outra = {**PLACA, "id": 10, "slug": "tv-outra"}
    cs = checar_placas_captura(_cfg(PLACA, outra), existe=lambda _: True)
    assert cs[1].status == Status.falha and "tv-band" in cs[1].detalhe


def test_doctor_sem_placa_nao_diz_nada():
    assert checar_placas_captura(_cfg(REDE)) == []


# ── resumo do dia ─────────────────────────────────────────────────────────────


def _t(h, m, dur_s=240):
    return TrechoSegmento(datetime(2026, 12, 1, h, m).astimezone(), dur_s * 1000)


def test_resumo_dia_junta_contiguos_e_aponta_buraco():
    r = resumir_dia([_t(10, 0), _t(10, 4), _t(10, 20), _t(10, 24)], segment_seconds=240)
    assert len(r["runs"]) == 2
    assert len(r["gaps"]) == 1
    assert r["gaps"][0]["inicio"].startswith("2026-12-01T10:08")
    assert r["gaps"][0]["fim"].startswith("2026-12-01T10:20")
    assert r["coberto_s"] == 4 * 240


def test_resumo_dia_corta_borda_ao_vivo_em_agora():
    agora = datetime(2026, 12, 1, 10, 1).astimezone()
    r = resumir_dia([TrechoSegmento(datetime(2026, 12, 1, 10, 0).astimezone(), None)],
                    segment_seconds=240, agora=agora)
    assert r["coberto_s"] == 60
    assert r["ultimo_fim"].startswith("2026-12-01T10:01")


def test_resumo_dia_vazio():
    r = resumir_dia([], segment_seconds=240)
    assert r["runs"] == [] and r["ultimo_fim"] is None


def test_pasta_by_path_e_aceita(tmp_path):
    # by-path tem ":" no nome — não pode quebrar o comando nem a validação
    assert ":" in Path(DEV).name
    assert SourceConfig(**PLACA).video_device == DEV




# ── falha esperada de fonte não vira traceback ────────────────────────────────


async def test_resolve_error_vira_evento_curto_sem_traceback(tmp_path, caplog):
    import asyncio

    from lupa_recorder.resolve.base import ResolveError

    class ResolverQueFalha:
        async def resolve(self, source):
            raise ResolveError("yt-dlp falhou: WARNING x\nERROR: This live event will begin soon.")

    stop = asyncio.Event()

    async def dorme_e_para(_segundos):
        stop.set()

    sup = SourceSupervisor(
        SourceConfig(**REDE), tmp_path / "acervo", resolver=ResolverQueFalha(), sleep=dorme_e_para
    )
    with caplog.at_level("WARNING"):
        await sup.run_forever(stop)

    assert "Traceback" not in caplog.text
    assert "This live event will begin soon." in caplog.text
    assert sup.tentativas == 1
