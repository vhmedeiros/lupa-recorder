from __future__ import annotations

from lupa_recorder.capture.strategies.base import SourceStrategy
from lupa_recorder.resolve.base import ResolvedInput


class YoutubeStrategy(SourceStrategy):
    """YouTube ao vivo. Achado de campo (2026-08-26, canal SBT): não tem formato
    combinado — precisa de **duas** entradas (vídeo e áudio resolvidos separados via
    `yt-dlp`, ver `resolve/ytdlp.py`) e **`-thread_queue_size 1024` em cada uma**, senão a
    fila padrão (8) estoura e corrompe pacote de áudio. Plano §8.5.

    Restart planejado a cada 3h fica no supervisor (não aqui) — a estratégia só monta o
    comando, não decide quando reiniciar.

    **Sincronia (0.3.37, 22/12/2026):** o vídeo e o áudio são duas listas HLS que o ffmpeg abre
    uma depois da outra, e cada uma pode começar num pedaço diferente. Sem `-copyts`, o ffmpeg zera
    o relógio de **cada** entrada no primeiro pedaço que ela leu, e o som sai deslocado dessa
    diferença. Dentro de uma mesma versão da live, as duas listas usam o mesmo relógio (no áudio, a
    marca `transportStreamTimestamp` do ID3; no fMP4 do Dailymotion, o `tfdt`), então `-copyts`
    mantém o tempo real de cada pacote e a sincronia vem dele. Isso só vale se vídeo e áudio forem
    da **mesma versão** da live: o YouTube tem duas, com marcas 35–40 s diferentes para o mesmo
    conteúdo, e é o resolvedor que garante o par (0.3.38, `resolve/ytdlp.py`). O bloco continua começando perto
    de zero: o `reset_timestamps` do acervo desconta o mesmo início das duas trilhas.
    - `-max_interleave_delta 0`: o áudio chega adiantado e fica na fila até o vídeo alcançar; com
      o padrão (10 s) o ffmpeg desistia de esperar e gravava o som no bloco errado.
    - Fila do áudio de 4096 pacotes (~87 s de AAC): enquanto espera o vídeo, a entrada do áudio
      continua lendo; com a fila cheia ela pararia e perderia pedaços que saem da lista.
    Testado com pedaços reais do SBT (TS + AAC com ID3) e do CNT (fMP4): o áudio que entrou 10 s
    depois sai 10 s depois, e não colado ao início do vídeo.
    """

    def build_input(self, resolved: ResolvedInput) -> list[str]:
        if len(resolved.urls) != 2:
            raise ValueError(
                f"YoutubeStrategy precisa de 2 URLs (vídeo, áudio), recebeu {len(resolved.urls)}."
            )
        url_video, url_audio = resolved.urls
        return [
            "-copyts",
            "-thread_queue_size",
            "1024",
            "-i",
            url_video,
            "-thread_queue_size",
            "4096",
            "-i",
            url_audio,
        ]

    def map_args(self) -> list[str]:
        return ["-map", "0:v:0", "-map", "1:a:0", "-max_interleave_delta", "0"]
