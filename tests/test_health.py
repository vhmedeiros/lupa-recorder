"""Checagens de pré-condição (`doctor` / gate de relógio do `run`) — sub-etapa 1.8."""

from __future__ import annotations

import socket
import subprocess
from datetime import date
from pathlib import Path

import pytest

from lupa_recorder.health import checks
from lupa_recorder.health.checks import (
    Status,
    _health_responde,
    _parsear_offset_chrony,
    _url_de_video_avulso,
    checar_config,
    checar_ferramentas,
    checar_porta_http,
    checar_relogio,
    linha_de_evento,
    resumir,
    rodar_todas,
)


def _porta_livre() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    porta = s.getsockname()[1]
    s.close()
    return porta


def _cfg_minima(tmp_path, *, porta: int | None = None):
    from lupa_recorder.config import Config

    agent = tmp_path / "agent.toml"
    agent.write_text(f"""
[agent]
name = "x"
[paths]
data_root = "{tmp_path}"
system_root = "{tmp_path}"
[security]
hmac_secret = "segredo-de-teste-com-mais-de-16"
[http]
port = {porta or _porta_livre()}
""")
    (tmp_path / "channels.yaml").write_text("sources: []")
    return Config.load(agent, tmp_path / "channels.yaml")


class _FakeResp:
    def __init__(self, corpo: bytes):
        self._corpo = corpo

    def read(self) -> bytes:
        return self._corpo

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


class TestPortaHttp:
    def test_porta_livre_e_ok(self, tmp_path):
        c = checar_porta_http(_cfg_minima(tmp_path))
        assert c.status == Status.ok
        assert "livre" in c.detalhe

    def test_porta_ocupada_pelo_servico_e_ok(self, tmp_path, monkeypatch):
        ocupa = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        ocupa.bind(("127.0.0.1", 0))
        ocupa.listen(1)
        cfg = _cfg_minima(tmp_path, porta=ocupa.getsockname()[1])
        try:
            monkeypatch.setattr(checks, "_health_responde", lambda _p: True)
            assert checar_porta_http(cfg).status == Status.ok

            monkeypatch.setattr(checks, "_health_responde", lambda _p: False)
            c = checar_porta_http(cfg)
            assert c.status == Status.aviso
            assert "outro processo" in c.detalhe
        finally:
            ocupa.close()

    def test_health_responde_reconhece_o_agente(self):
        assert _health_responde(
            9999, abrir=lambda *a, **k: _FakeResp(b'{"uptime_s": 3, "status": "ok"}')
        )
        assert not _health_responde(9999, abrir=lambda *a, **k: _FakeResp(b"<html>nginx</html>"))

TRACKING_OK = """Reference ID    : 0A0A0A0A (a.b.c)
Stratum         : 3
System time     : 0.000123456 seconds slow of NTP time
Last offset     : -0.000001 seconds
"""
TRACKING_RUIM = "System time     : 5.400000000 seconds fast of NTP time\n"


def _cp(returncode=0, stdout="") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args=["chronyc"], returncode=returncode, stdout=stdout, stderr="")


class TestFerramentas:
    def test_ffmpeg_ausente_e_falha(self):
        cs = checar_ferramentas(which=lambda _: None)
        assert {c.nome: c.status for c in cs}["ffmpeg"] == Status.falha
        assert {c.nome: c.status for c in cs}["yt-dlp"] == Status.aviso  # yt-dlp é só aviso

    def test_tudo_presente(self):
        cs = checar_ferramentas(
            which=lambda nome: f"/usr/bin/{nome}",
            rodar=lambda cmd: _cp(0, _VERSOES[Path(cmd[0]).name]),
            hoje=date(2026, 12, 1),
        )
        assert all(c.status == Status.ok for c in cs)
        detalhes = {c.nome: c.detalhe for c in cs}
        assert detalhes["ffmpeg"].startswith("ffmpeg version 5.1.6")
        assert detalhes["yt-dlp"] == "2026.11.23"

    def test_yt_dlp_velho_e_aviso(self):
        """Achado de campo 01/12/2026: a máquina rodava o yt-dlp de 19/08 e o YouTube quebrou."""
        cs = checar_ferramentas(
            which=lambda nome: f"/usr/bin/{nome}",
            rodar=lambda cmd: _cp(0, "2026.08.19" if "yt-dlp" in cmd[0] else "x 1"),
            hoje=date(2026, 12, 1),
        )
        c = {c.nome: c for c in cs}["yt-dlp"]
        assert c.status == Status.aviso
        assert "104 dias" in c.detalhe

    def test_versao_ilegivel_nao_reprova(self):
        def rodar(_cmd):
            raise FileNotFoundError

        cs = checar_ferramentas(which=lambda nome: f"/usr/bin/{nome}", rodar=rodar)
        assert all(c.status == Status.ok for c in cs)

    def test_deno_ausente_com_fonte_youtube_e_falha(self):
        cfg = _cfg_youtube("https://www.youtube.com/@canal/live")
        cs = checar_ferramentas(
            cfg,
            which=lambda nome: None if nome == "deno" else f"/usr/bin/{nome}",
            rodar=lambda cmd: _cp(0, "2026.11.23"),
            hoje=date(2026, 12, 1),
        )
        assert {c.nome: c.status for c in cs}["deno"] == Status.falha

    def test_yt_dlp_ausente_com_fonte_youtube_e_falha(self):
        cfg = _cfg_youtube("https://www.youtube.com/watch?v=abc")
        cs = checar_ferramentas(cfg, which=lambda _: None)
        assert {c.nome: c.status for c in cs}["yt-dlp"] == Status.falha


class TestUrlYoutube:
    @pytest.mark.parametrize(
        "url",
        [
            "https://www.youtube.com/watch?v=v8Si0D8OOH4",
            "https://youtu.be/v8Si0D8OOH4",
            "https://www.youtube.com/live/v8Si0D8OOH4",
        ],
    )
    def test_url_de_video_avulso_e_aviso(self, url):
        assert _url_de_video_avulso(url)

    @pytest.mark.parametrize(
        "url", ["https://www.youtube.com/@canal/live", "https://youtube.com/@canal/live/"]
    )
    def test_url_fixa_do_canal_passa(self, url):
        assert not _url_de_video_avulso(url)


_VERSOES = {
    "ffmpeg": "ffmpeg version 5.1.6-0+deb12u1 Copyright (c) 2000-2024\nmais linhas",
    "ffprobe": "ffprobe version 5.1.6-0+deb12u1",
    "yt-dlp": "2026.11.23",
    "deno": "deno 2.9.8 (stable, release, x86_64-unknown-linux-gnu)",
}


def _cfg_youtube(url):
    from lupa_recorder.config import ChannelsConfig, Config, SourceConfig

    fonte = SourceConfig(
        id=1, slug="tv-x", kind="tv", protocol="youtube", url=url, url_resolver="yt_dlp"
    )
    return Config.model_construct(agent=None, channels=ChannelsConfig(sources=[fonte]))


class TestParsearOffsetChrony:
    def test_slow(self):
        assert _parsear_offset_chrony(TRACKING_OK) == pytest.approx(0.000123456)

    def test_fast(self):
        assert _parsear_offset_chrony(TRACKING_RUIM) == pytest.approx(5.4)

    def test_sem_a_linha(self):
        assert _parsear_offset_chrony("Stratum : 3\n") is None


class TestChecarRelogio:
    def test_chrony_ausente_e_aviso(self):
        c = checar_relogio(which=lambda _: None)
        assert c.status == Status.aviso

    def test_sincronizado_e_ok(self):
        c = checar_relogio(which=lambda _: "/usr/bin/chronyc", rodar=lambda _: _cp(0, TRACKING_OK))
        assert c.status == Status.ok

    def test_offset_grande_e_falha(self):
        c = checar_relogio(which=lambda _: "/usr/bin/chronyc", rodar=lambda _: _cp(0, TRACKING_RUIM))
        assert c.status == Status.falha
        assert "5.4" in c.detalhe

    def test_chronyc_com_erro_e_aviso(self):
        c = checar_relogio(which=lambda _: "/usr/bin/chronyc", rodar=lambda _: _cp(1, ""))
        assert c.status == Status.aviso


class TestChecarConfig:
    def test_config_none_e_falha(self):
        cs = checar_config(None, "agent.toml inválido: ...")
        assert cs[0].status == Status.falha

    def test_config_ok_mas_volume_faltando(self, tmp_path):
        from lupa_recorder.config import Config

        agent = tmp_path / "agent.toml"
        agent.write_text(f"""
[agent]
name = "x"
[paths]
data_root = "{tmp_path / 'nao-existe'}"
system_root = "{tmp_path}"
[security]
hmac_secret = "segredo-de-teste-com-mais-de-16"
""")
        (tmp_path / "channels.yaml").write_text("sources: []")
        cfg = Config.load(agent, tmp_path / "channels.yaml")

        cs = checar_config(cfg, None)
        assert cs[0].status == Status.ok  # config em si válida
        assert any(c.status == Status.falha and c.nome == "volumes" for c in cs)


def test_rodar_todas_e_resumo(monkeypatch):
    monkeypatch.setattr(checks, "checar_relogio", lambda: checks.Checagem("relógio", Status.ok, "ok"))
    # o Chromium de verdade fica nos testes do navegador
    monkeypatch.setattr(checks, "checar_navegador", lambda cfg: checks.Checagem("navegador", Status.ok, "ok"))
    cs = rodar_todas(None, erro_carga_config="boom", incluir_rede=False)

    ok, avisos, falhas = resumir(cs)
    assert falhas >= 1  # config None
    assert ok + avisos + falhas == len(cs)
    assert "falha" in linha_de_evento(cs)


def test_linha_de_evento_verde():
    cs = [checks.Checagem("a", Status.ok, ""), checks.Checagem("b", Status.aviso, "")]
    assert linha_de_evento(cs).startswith("doctor: verde")


def test_doctor_avisa_sobras_antigas_sem_apagar(tmp_path):
    import os
    import time

    cfg = _cfg_minima(tmp_path)
    pasta = cfg.agent.paths.data_root / "radio-x" / "2026-12-01"
    pasta.mkdir(parents=True)
    velho, novo = pasta / "100000.ts.part", pasta / "100400.ts.part"
    velho.write_bytes(b"x")
    novo.write_bytes(b"x")
    dois_dias = time.time() - 2 * 24 * 3600
    os.utime(velho, (dois_dias, dois_dias))

    [c] = checks.checar_sobras(cfg)
    assert c.status == Status.aviso and "1 .part/.remux" in c.detalhe
    assert velho.exists()  # só avisa
    velho.unlink()
    assert checks.checar_sobras(cfg)[0].status == Status.ok


def test_ffmpeg_fora_da_linha_5_1_vira_aviso():
    """06/12/2026: o ffmpeg do apt não é travado; o doctor avisa se a linha mudar."""
    from lupa_recorder.health.checks import checar_ferramentas

    versoes = {**_VERSOES, "ffmpeg": "ffmpeg version 7.1.1 Copyright (c) 2000-2025"}
    cs = checar_ferramentas(which=lambda n: f"/usr/bin/{n}", rodar=lambda cmd: _cp(0, versoes[Path(cmd[0]).name]),
                            hoje=date(2026, 12, 1))
    ffmpeg = next(c for c in cs if c.nome == "ffmpeg")
    assert ffmpeg.status == Status.aviso and "esperado 5.1.x" in ffmpeg.detalhe


# Saída real do chronyc no Debian 12 sem servidor de hora (conferida no Docker em 06/12/2026).
TRACKING_NAO_SINCRONIZADO = """Reference ID    : 00000000 ()
Stratum         : 0
Ref time (UTC)  : Thu Jan 01 00:00:00 1970
System time     : 0.000000000 seconds fast of NTP time
Last offset     : +0.000000000 seconds
RMS offset      : 0.000000000 seconds
Frequency       : 0.000 ppm slow
Residual freq   : +0.000 ppm
Skew            : 0.000 ppm
Root delay      : 1.000000000 seconds
Root dispersion : 1.000000000 seconds
Update interval : 0.0 seconds
Leap status     : Not synchronised
"""


def test_relogio_nao_sincronizado_e_falha_mesmo_com_offset_zero(monkeypatch):
    """Item 34: o chrony sem servidor mostra offset 0, e a checagem dizia "sincronizado"."""
    from lupa_recorder.sync import heartbeat

    c = checar_relogio(which=lambda _: "/usr/bin/chronyc", rodar=lambda _: _cp(0, TRACKING_NAO_SINCRONIZADO))
    assert c.status == Status.falha and "não sincronizado" in c.detalhe
    assert checar_relogio(which=lambda _: "/usr/bin/chronyc", rodar=lambda _: _cp(0, TRACKING_OK)).status == Status.ok

    monkeypatch.setattr(heartbeat.shutil, "which", lambda _: "/usr/bin/chronyc")
    monkeypatch.setattr(heartbeat.subprocess, "run", lambda *a, **k: _cp(0, TRACKING_NAO_SINCRONIZADO))
    assert heartbeat._offset_relogio_ms() is None  # "—" na Lupa, não "0 ms"
