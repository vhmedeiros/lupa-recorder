"""Placa de captura HDMI→USB (UVC) — `protocol=v4l2`.

Achados do teste de campo de 01/12/2026 (placa MacroSilicon MS2109, servidor de casa):

- A placa é **USB 2.0** (480 Mbit/s) apesar do anúncio "3.0" e só entrega resolução cheia em
  **MJPEG**. O áudio é uma placa ALSA separada da própria captura (`hw:CARD=MS2109,DEV=0`).
- O MJPEG chega com cor "full range" 4:2:2 (`yuvj422p`); o x264 mantém isso e gera H.264
  **High 4:2:2**, que **nenhum navegador decodifica** (o Estúdio e o portal veriam tela
  preta). Por isso o filtro converte para `yuv420p` "tv range" — obrigatório, não estética.
- Custo medido: x264 veryfast 720p30 2 Mbit/s ≈ 0,94 núcleo do i9-11900F com entrada 1080p.
  Pedir 720p direto à placa (`video_size`) poupa decodificar 1080p só para reduzir.
- Keyframe a cada 2 s, sem keyframe extra em troca de cena: deixa o corte `-c copy` do
  clipe com precisão de ~2 s e as bordas de segmento previsíveis.
- `aresample=async=1`: vídeo (v4l2) e áudio (ALSA) são dois relógios — corrige a deriva.
- `-ts abs` + `-isync 0` (0.3.2): o ffmpeg zera o início de cada entrada em separado, e o som abre
  depois da imagem (65 a 325 ms na placa, valor diferente a cada início — medido em 04/12/2026). A
  diferença sumia e o som saía adiantado. Agora as duas usam o relógio da máquina.
- A placa só abre para **um processo por vez**: o ao vivo sai deste mesmo ffmpeg (`tee`).
"""

from __future__ import annotations

from pathlib import Path

from lupa_recorder.capture.strategies.base import SourceStrategy, StrategyError
from lupa_recorder.resolve.base import ResolvedInput

KEYFRAME_A_CADA_S = 2


class V4l2Strategy(SourceStrategy):
    async def preflight(self) -> None:
        dev = self.source.video_device or ""
        if not Path(dev).exists():
            raise StrategyError(
                f"fonte {self.source.slug!r}: {dev} não existe — placa desconectada ou em "
                "outra porta USB (o cadastro é por porta, /dev/v4l/by-path)."
            )

    def build_input(self, resolved: ResolvedInput) -> list[str]:
        fonte = self.source
        args = [
            "-thread_queue_size",
            "1024",
            "-f",
            "v4l2",
            "-ts",
            "abs",  # relógio da máquina, o mesmo do ALSA — sem isto o -isync não tem base comum
            "-input_format",
            fonte.input_format,
            "-video_size",
            fonte.video_size,
            "-framerate",
            str(fonte.framerate),
            "-i",
            resolved.urls[0],
        ]
        if len(resolved.urls) > 1:
            # -isync 0: o início do som conta a partir do início da imagem (ver topo do arquivo)
            args += ["-thread_queue_size", "1024", "-f", "alsa", "-isync", "0", "-i", resolved.urls[1]]
        return args

    def map_args(self) -> list[str]:
        if self.source.audio_device:
            return ["-map", "0:v:0", "-map", "1:a:0"]
        return ["-map", "0:v:0"]

    def codec_args(self) -> list[str]:
        perfil = self.source.perfil_encode
        if perfil is None:  # SourceConfig já impede — defesa em profundidade
            raise StrategyError(f"fonte {self.source.slug!r}: v4l2 sem perfil de encode.")
        gop = self.source.framerate * KEYFRAME_A_CADA_S
        # MJPEG chega em "full range" (yuvj*); YUYV já vem em "tv range".
        faixa = "in_range=pc:out_range=tv:" if self.source.input_format == "mjpeg" else ""
        args = [
            "-vf",
            f"scale={perfil.largura}:{perfil.altura}:{faixa}flags=bicubic,format=yuv420p",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-profile:v",
            "high",
            "-b:v",
            perfil.bitrate,
            "-maxrate",
            perfil.maxrate,
            "-bufsize",
            perfil.bufsize,
            "-g",
            str(gop),
            "-keyint_min",
            str(gop),
            "-sc_threshold",
            "0",
        ]
        if self.source.audio_device:
            args += ["-c:a", "aac", "-b:a", "128k", "-af", "aresample=async=1"]
        return args
