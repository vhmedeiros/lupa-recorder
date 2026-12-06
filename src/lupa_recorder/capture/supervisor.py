"""O supervisor — um `ffmpeg` por fonte, vigiado (plano §1.2). É a peça que automatiza o
que a Fase 0 fazia na mão: perceber que caiu/travou e reiniciar sozinho.

Duas formas de falha, tratadas diferente (achado de campo, 2026-08-27):
- **O processo morre de vez** (ex.: DNS falhou, `-reconnect*` se esgotou) → reinicia com
  backoff. Aconteceu de verdade com 3 rádios simultâneas na Fase 0.
- **O processo fica "vivo mas mudo"** (travado num loop de reconexão morto, sem produzir
  segmento novo) → o watchdog mata (`SIGTERM` com prazo curto, escalando pra `SIGKILL`) e
  reinicia. Aconteceu de verdade com o Bloomberg e, depois, com a TV Cultura.

Dependências (launcher, relógio, sleep) são injetáveis de propósito — dá pra testar o
laço inteiro (backoff, flapping, watchdog matando processo travado) com um processo falso,
sem precisar de rede nem `ffmpeg` de verdade.
"""

from __future__ import annotations

import asyncio
import enum
import logging
import signal
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Protocol

from lupa_recorder.capture import conteudo
from lupa_recorder.capture.fatias import indexar as indexar_fatias
from lupa_recorder.capture.policy import BackoffPolicy, FlappingTracker
from lupa_recorder.capture.segments import (
    garantir_pastas_do_dia,
    padrao_saida_ffmpeg,
    promover_segmentos_prontos,
    started_at_do_arquivo,
    ultimo_progresso_em,
)
from lupa_recorder.capture.strategies import criar_estrategia
from lupa_recorder.capture.strategies.base import SourceStrategy, StrategyError
from lupa_recorder.catalog.models import (
    Event,
    Segment,
    inserir_segmento,
    marcar_conteudo,
    marcar_has_thumbnails,
    registrar_evento,
)
from lupa_recorder.catalog.recover import obter_duracao_ms_via_ffprobe
from lupa_recorder.config import SourceConfig, SourceKind, UrlResolver
from lupa_recorder.ferramentas import localizar
from lupa_recorder.resolve import criar_resolver
from lupa_recorder.resolve.base import ResolvedInput, ResolveError, Resolver
from lupa_recorder.sync.saude import sem_links
from lupa_recorder.thumbs.extract import extrair_miniaturas_do_segmento
from lupa_recorder.thumbs.manager import pasta_thumbs_do_dia

logger = logging.getLogger(__name__)

WATCHDOG_TIMEOUT_S = 90.0  # "sem byte novo em 90s com o processo vivo" — plano §1.2
POLL_INTERVAL_S = 5.0
SIGTERM_GRACE_S = 5.0  # achado de campo (Bloomberg): SIGTERM sozinho não basta, escalar
# 2º pedido de parada (0.3.11). O ffmpeg só olha o 1º pedido quando chega o próximo dado: num HLS de
# pedaços de 10 s, isso leva até ~10 s (Docker, 04/12/2026: até 6,2 s). O 2º pedido corta a espera, e
# ele sai na hora. Nada se perde: desde a 0.3.6 cada pacote já está gravado (`flush_packets=1`).
SEGUNDO_PEDIDO_GRACE_S = 3.0
YOUTUBE_RESTART_INTERVAL_S = 3 * 3600  # ajuste 2026-08-28 — metade da janela medida (~6h)
TEMPO_SAUDAVEL_PRA_RESETAR_BACKOFF_S = 300.0
# Defeitos no conteúdo (0.3.9): no máximo 2 análises ao mesmo tempo na máquina toda. Os 26 canais
# fecham blocos em horários próximos; sem o limite, ocupariam as threads que medem a duração e as
# fatias dos blocos novos.
ANALISES_AO_MESMO_TEMPO = 2
_semaforos: dict[asyncio.AbstractEventLoop, asyncio.Semaphore] = {}


def _limite_de_analises() -> asyncio.Semaphore:
    """Um limite por laço de eventos (o `run` tem um só; os testes, vários)."""
    laco = asyncio.get_running_loop()
    if laco not in _semaforos:
        _semaforos.clear()
        _semaforos[laco] = asyncio.Semaphore(ANALISES_AO_MESMO_TEMPO)
    return _semaforos[laco]


class EstadoSupervisor(enum.StrEnum):
    parado = "parado"
    resolvendo = "resolvendo"
    rodando = "rodando"
    reiniciando = "reiniciando"
    flapping = "flapping"


class MotivoParada(enum.StrEnum):
    processo_morreu = "processo_morreu"
    travado = "travado"
    parado_externamente = "parado_externamente"
    reinicio_planejado = "reinicio_planejado"


class SupervisorError(Exception):
    """Erro não recuperável (bug de programação, não falha de rede) — propaga de verdade."""


# ── abstração de processo, pra dar pra testar sem ffmpeg de verdade ────────────


class ProcessoAsync(Protocol):
    @property
    def returncode(self) -> int | None: ...
    def send_signal(self, sig: int) -> None: ...
    async def wait(self) -> int: ...


class Launcher(Protocol):
    async def iniciar(self, comando: list[str]) -> ProcessoAsync: ...


class AsyncioSubprocessLauncher:
    async def iniciar(self, comando: list[str]) -> ProcessoAsync:
        return await asyncio.create_subprocess_exec(
            *comando,
            stdout=asyncio.subprocess.DEVNULL,
            # 0.3.9: os avisos do ffmpeg são lidos o tempo todo (`_ler_avisos`). Um pipe que
            # ninguém esvazia enche e trava o ffmpeg — por isso a leitura nunca para.
            stderr=asyncio.subprocess.PIPE,
        )


# ── o supervisor ────────────────────────────────────────────────────────────


@dataclass
class ResultadoCiclo:
    motivo: MotivoParada
    tentativas_desde_ultimo_sucesso: int


class SourceSupervisor:
    def __init__(
        self,
        source: SourceConfig,
        data_root: Path,
        *,
        strategy: SourceStrategy | None = None,
        resolver: Resolver | None = None,
        launcher: Launcher | None = None,
        watchdog_timeout_s: float = WATCHDOG_TIMEOUT_S,
        poll_interval_s: float = POLL_INTERVAL_S,
        sigterm_grace_s: float = SIGTERM_GRACE_S,
        segundo_pedido_grace_s: float = SEGUNDO_PEDIDO_GRACE_S,
        backoff: BackoffPolicy | None = None,
        flapping: FlappingTracker | None = None,
        catalog_conn: sqlite3.Connection | None = None,
        system_root: Path | None = None,
        live_root: Path | None = None,
        extrator_thumbnails=extrair_miniaturas_do_segmento,
        sleep=asyncio.sleep,
        agora=time.time,
    ) -> None:
        self.source = source
        self.data_root = data_root
        self.strategy = strategy or criar_estrategia(source)
        self.resolver = resolver or criar_resolver(source)
        self.launcher = launcher or AsyncioSubprocessLauncher()
        self.watchdog_timeout_s = watchdog_timeout_s
        self.poll_interval_s = poll_interval_s
        self.sigterm_grace_s = sigterm_grace_s
        self.segundo_pedido_grace_s = segundo_pedido_grace_s
        self.backoff = backoff or BackoffPolicy()
        self.flapping = flapping or FlappingTracker()
        # opcional de propósito: os testes do supervisor não passam catálogo nenhum, e o
        # laço continua funcionando igual — só não fica nada gravado (log ainda funciona).
        self.catalog_conn = catalog_conn
        # sem system_root, miniaturas simplesmente não são geradas (não é erro) — só
        # `kind=tv` gera de qualquer jeito (rádio não tem frame, plano §11.4).
        self.system_root = system_root
        # sem live_root (ou com `live: false` na fonte), o comando é o de sempre — só o
        # arquivo de 4 min, sem `tee`.
        self.live_root = live_root
        self._extrator_thumbnails = extrator_thumbnails
        self._sleep = sleep
        self._agora = agora

        self.estado = EstadoSupervisor.parado
        self.tentativas = 0
        # Último aviso do ffmpeg (0.3.9), sem link: `{"em": iso, "texto": ...}`. Vai no heartbeat.
        self.ultimo_aviso: dict | None = None
        # tarefas de background (extração de thumbnail) — precisa de referência forte, senão
        # o asyncio pode coletar a tarefa no meio antes dela rodar (pegadinha documentada:
        # "save a reference to the result of create_task/ensure_future").
        self._tarefas_background: set[asyncio.Future] = set()

    def _offset_restart_planejado_s(self) -> int:
        # "deslocado por fonte" (plano §7.4) — não faz todo mundo reiniciar junto.
        return hash(self.source.id) % max(self.source.segment_seconds, 1)

    def _evento(self, kind: str, message: str, *, nivel: int = logging.WARNING) -> None:
        """Loga (sempre) e grava no catálogo (se houver um configurado) — mesma linha de
        auditoria nos dois lugares, sem precisar chamar os dois toda vez."""
        logger.log(nivel, "fonte %s: %s", self.source.slug, message)
        if self.catalog_conn is not None:
            try:
                registrar_evento(self.catalog_conn, Event(source_slug=self.source.slug, kind=kind, message=message))
            except sqlite3.Error:
                logger.exception("fonte %s: falha gravando evento no catálogo", self.source.slug)

    async def run_forever(self, stop_event: asyncio.Event) -> None:
        while not stop_event.is_set():
            try:
                resultado = await self._ciclo(stop_event)
            except (ResolveError, StrategyError) as exc:
                # falha ESPERADA de fonte (live do YouTube que ainda não começou, URL que não
                # resolve, placa desconectada): uma linha de log, sem traceback — achado de
                # campo 01/12/2026, a TV Assembleia fora de sessão enchia o journal com um
                # traceback inteiro a cada tentativa. Segue o mesmo backoff de qualquer queda.
                self._evento("fonte_indisponivel", str(exc).strip().splitlines()[-1][:500])
                resultado = ResultadoCiclo(
                    motivo=MotivoParada.processo_morreu, tentativas_desde_ultimo_sucesso=self.tentativas
                )
            except Exception as exc:
                # qualquer coisa inesperada (ffmpeg ausente, bug de resolver, o que for)
                # não pode derrubar o processo inteiro — as outras fontes continuam
                # supervisionadas independente desta ter batido um erro que a gente não
                # previu. Achado de campo real (2026-08-28): ffmpeg faltando no PATH
                # subia como FileNotFoundError e matava o `asyncio.gather` de todo mundo.
                logger.exception("fonte %s: erro inesperado no ciclo de captura", self.source.slug)
                self._evento("erro_inesperado", str(exc), nivel=logging.ERROR)
                resultado = ResultadoCiclo(
                    motivo=MotivoParada.processo_morreu, tentativas_desde_ultimo_sucesso=self.tentativas
                )
            if stop_event.is_set():
                self.estado = EstadoSupervisor.parado
                return

            if resultado.motivo == MotivoParada.reinicio_planejado:
                # não é falha — reinicia na hora, sem contar pra backoff/flapping.
                self.estado = EstadoSupervisor.reiniciando
                continue

            self.tentativas += 1
            self.flapping.registrar_restart(self._agora())
            self.estado = (
                EstadoSupervisor.flapping
                if self.flapping.esta_flapping(self._agora())
                else EstadoSupervisor.reiniciando
            )
            atraso = self.backoff.atraso_para_tentativa(self.tentativas)
            self._evento(
                "restart",
                f"parou ({resultado.motivo}), tentativa {self.tentativas}, esperando {atraso:.0f}s",
            )
            if atraso:
                await self._dormir_ou_parar(atraso, stop_event)

    async def _ciclo(self, stop_event: asyncio.Event) -> ResultadoCiclo:
        self.estado = EstadoSupervisor.resolvendo
        await self.strategy.preflight()
        resolved = await self.resolver.resolve(self.source)

        garantir_pastas_do_dia(self.data_root, self.source.slug)
        self._preparar_ao_vivo()
        comando = self._montar_comando(resolved)
        processo = await self.launcher.iniciar(comando)
        self.estado = EstadoSupervisor.rodando
        inicio = self._agora()
        avisos = getattr(processo, "stderr", None)
        leitor = asyncio.ensure_future(self._ler_avisos(avisos)) if avisos is not None else None

        try:
            motivo = await self._monitorar(processo, inicio, stop_event)
        finally:
            # Vale também para erro inesperado ou cancelamento: sem isso o ffmpeg ficava vivo e o
            # próximo ciclo subia um segundo (ou achava a placa ocupada).
            try:
                await self._matar(processo)
            finally:
                try:
                    await self.strategy.teardown()
                finally:
                    if leitor is not None:
                        await self._encerrar_leitor(leitor)

        return ResultadoCiclo(motivo=motivo, tentativas_desde_ultimo_sucesso=self.tentativas)

    async def _ler_avisos(self, stream: asyncio.StreamReader) -> None:
        """Esvazia o stderr do ffmpeg até ele fechar, guardando só o último aviso. Nunca pode
        parar antes da hora: com o pipe cheio, o ffmpeg trava ao escrever e a gravação para."""
        while True:
            try:
                linha = await stream.readline()
            except ValueError:
                # linha maior que o limite do asyncio: o próprio `readline` já a descartou
                continue
            except Exception:
                logger.exception("fonte %s: erro lendo os avisos do ffmpeg", self.source.slug)
                linha = await stream.read(65536)
            if not linha:
                return  # o ffmpeg fechou o stderr: acabou
            texto = linha.decode(errors="replace").strip()
            if texto:
                self.ultimo_aviso = {"em": datetime.now().astimezone().isoformat(), "texto": sem_links(texto)}

    async def _encerrar_leitor(self, leitor: asyncio.Future) -> None:
        try:
            await asyncio.wait_for(leitor, timeout=2)
        except (TimeoutError, asyncio.CancelledError):
            leitor.cancel()
        except Exception:
            logger.exception("fonte %s: leitor de avisos falhou", self.source.slug)

    @property
    def pasta_ao_vivo(self) -> Path | None:
        if self.live_root is None or not self.source.live:
            return None
        return self.live_root / self.source.slug

    def _preparar_ao_vivo(self) -> None:
        """Pasta limpa a cada (re)start: segmentos de um ffmpeg anterior teriam numeração e
        timestamps de outra sessão e confundiriam o player."""
        pasta = self.pasta_ao_vivo
        if pasta is None:
            return
        try:
            pasta.mkdir(parents=True, exist_ok=True)
            for antigo in pasta.iterdir():
                if antigo.is_file():
                    antigo.unlink(missing_ok=True)
        except OSError:
            # sem pasta de ao vivo a gravação segue — o `onfail=ignore` do tee já cobre a
            # saída que não consegue abrir; só registra.
            logger.warning("fonte %s: não consegui preparar %s", self.source.slug, pasta)

    def _montar_comando(self, resolved: ResolvedInput) -> list[str]:
        entrada = (
            # 0.3.25: o mesmo ffmpeg que o corte, as miniaturas e o doctor usam
            [localizar("ffmpeg") or "ffmpeg", "-hide_banner", "-loglevel", "warning", "-nostdin", "-nostats"]
            + self.strategy.build_input(resolved)
            + self.strategy.map_args()
            + self.strategy.codec_args()
        )
        acervo = padrao_saida_ffmpeg(self.data_root, self.source.slug)
        opcoes_segmento = [
            ("segment_time", str(self.source.segment_seconds)),
            ("segment_atclocktime", "1"),
            ("segment_format", "mpegts"),
            ("reset_timestamps", "1"),
            ("strftime", "1"),
            # Grava cada pacote assim que chega (0.3.6). Sem isso o ffmpeg junta até 256 KB na
            # memória, e um ffmpeg forçado a parar (link caído, tentando reconectar, não atende o
            # SIGTERM) perdia esse fim: até 16 s numa rádio de 128 kbps (teste de 04/12/2026).
            ("segment_format_options", "flush_packets=1"),
        ]
        pasta = self.pasta_ao_vivo
        if pasta is None:
            saida = ["-f", "segment"]
            for chave, valor in opcoes_segmento:
                saida += [f"-{chave}", valor]
            return entrada + saida + [str(acervo)]

        # Duas saídas do mesmo encode (o `tee` só reempacota — custo de CPU ~zero):
        # 1) o acervo de 4 min (o de sempre; se falhar, o ffmpeg cai e o supervisor reinicia);
        # 2) o ao vivo, HLS de 2 s com janela curta em tmpfs, `onfail=ignore` — falha aqui
        #    nunca derruba a gravação.
        slave_acervo = "[f=segment:" + ":".join(f"{k}={v}" for k, v in opcoes_segmento) + "]"
        slave_ao_vivo = (
            "[f=hls:hls_time=2:hls_list_size=6:"
            "hls_flags=delete_segments+omit_endlist+program_date_time+temp_file:"
            f"hls_segment_filename={pasta}/%d.ts:onfail=ignore]"
        )
        return entrada + [
            "-f",
            "tee",
            f"{slave_acervo}{acervo}|{slave_ao_vivo}{pasta}/index.m3u8",
        ]

    async def _monitorar(
        self, processo: ProcessoAsync, inicio: float, stop_event: asyncio.Event
    ) -> MotivoParada:
        ultimo_progresso = inicio
        restart_planejado_em = None
        if self.source.url_resolver == UrlResolver.yt_dlp:
            restart_planejado_em = inicio + YOUTUBE_RESTART_INTERVAL_S + self._offset_restart_planejado_s()
        elif self.source.url_resolver == UrlResolver.http_refresh:
            # 0.3.27: o link renovável é buscado de novo a cada `refresh_interval_seconds`, como
            # promete a opção. Antes, só era buscado quando o canal caía — com o token vencendo
            # no meio da gravação, o canal caía primeiro e só depois renovava.
            restart_planejado_em = inicio + self.source.refresh_interval_seconds + self._offset_restart_planejado_s()

        while True:
            if stop_event.is_set():
                await self._matar(processo)
                return MotivoParada.parado_externamente

            if processo.returncode is not None:
                return MotivoParada.processo_morreu

            garantir_pastas_do_dia(self.data_root, self.source.slug)
            for promovido in promover_segmentos_prontos(self.data_root, self.source.slug):
                # ffprobe numa thread: são ~100 ms por segmento de 4 min, mas o laço é
                # compartilhado por todas as fontes e não pode travar esperando subprocesso.
                duracao_ms = await asyncio.to_thread(self.medir_duracao_ms, promovido)
                fatias = await asyncio.to_thread(
                    self.indexar_fatias, promovido, tem_video=self.source.kind == SourceKind.tv
                )
                self._catalogar_segmento(promovido, duracao_ms, fatias)
                self._agendar_thumbnails(promovido)
                self._agendar_conteudo(promovido, duracao_ms)
            progresso = ultimo_progresso_em(self.data_root, self.source.slug)
            if progresso is not None:
                ultimo_progresso = max(ultimo_progresso, progresso)

            agora = self._agora()

            if agora - ultimo_progresso > self.watchdog_timeout_s:
                self._evento("watchdog", f"sem segmento novo há >{self.watchdog_timeout_s:.0f}s, matando processo travado")
                await self._matar(processo)
                return MotivoParada.travado

            if restart_planejado_em is not None and agora >= restart_planejado_em:
                await self._matar(processo)
                return MotivoParada.reinicio_planejado

            if agora - inicio > TEMPO_SAUDAVEL_PRA_RESETAR_BACKOFF_S:
                self.tentativas = 0

            await self._dormir_ou_parar(self.poll_interval_s, stop_event)

    async def _dormir_ou_parar(self, segundos: float, stop_event: asyncio.Event) -> None:
        """Espera `segundos` (via `self._sleep`, testável/fake) OU até `stop_event`
        disparar — o que vier primeiro. Sem isso, um `SIGTERM` chegando bem no meio de
        um backoff de até 60s (ou de um poll comum) só seria notado depois do atraso
        inteiro passar — achado real (2026-08-28): a parada graciosa demorava até um
        minuto pra responder."""
        if segundos <= 0:
            return
        tarefa_parar = asyncio.ensure_future(stop_event.wait())
        tarefa_dormir = asyncio.ensure_future(self._sleep(segundos))
        try:
            await asyncio.wait({tarefa_parar, tarefa_dormir}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for tarefa in (tarefa_parar, tarefa_dormir):
                if not tarefa.done():
                    tarefa.cancel()

    async def _matar(self, processo: ProcessoAsync) -> None:
        if processo.returncode is not None:
            return
        try:
            processo.send_signal(signal.SIGTERM)
            await asyncio.wait_for(processo.wait(), timeout=self.sigterm_grace_s)
        except ProcessLookupError:
            return  # morreu sozinho entre a checagem e o sinal
        except TimeoutError:
            pass
        else:
            return
        # Achado de campo 04/12/2026 (tv-camara, HLS): o 1º pedido só é visto quando chega o
        # próximo dado. O 2º corta a espera.
        logger.info("fonte %s: o ffmpeg não parou em %.0f s; pedindo de novo", self.source.slug, self.sigterm_grace_s)
        try:
            processo.send_signal(signal.SIGTERM)
            await asyncio.wait_for(processo.wait(), timeout=self.segundo_pedido_grace_s)
            return
        except ProcessLookupError:
            return
        except TimeoutError:
            pass
        # achado de campo (Bloomberg, TV Cultura): um ffmpeg preso em reconexão não atende
        # nem o 2º pedido — precisa forçar.
        self._evento("sigkill", "não parou com dois pedidos; forçado a parar (SIGKILL)")
        try:
            processo.send_signal(signal.SIGKILL)
        except ProcessLookupError:
            return
        await processo.wait()

    # Achado de campo 01/12/2026: só o `recover` media a duração; na captura normal o
    # `duration_ms` ficava NULL. A Fase 2 precisa da minutagem exata pra cortar clipe e a
    # playlist usa a duração medida no #EXTINF quando existe. Trocável no teste.
    medir_duracao_ms = staticmethod(obter_duracao_ms_via_ffprobe)
    # Pontos de corte em quadro-chave a cada ~6 s (capture/fatias.py) — a playlist entrega o
    # segmento em pedaços, e o Estúdio começa a tocar sem baixar os 4 min inteiros.
    indexar_fatias = staticmethod(indexar_fatias)

    def _catalogar_segmento(
        self, caminho: Path, duracao_ms: int | None = None, fatias: str | None = None
    ) -> None:
        if self.catalog_conn is None:
            return
        iniciado_em = started_at_do_arquivo(caminho)
        if iniciado_em is None:
            return
        try:
            inserir_segmento(
                self.catalog_conn,
                Segment(
                    source_slug=self.source.slug,
                    path=str(caminho),
                    started_at=iniciado_em,
                    duration_ms=duracao_ms,
                    fatias=fatias,
                    bytes=caminho.stat().st_size,
                    archive_profile=self.source.archive_profile,
                ),
            )
        except (sqlite3.Error, FileNotFoundError):
            # não pode derrubar a captura por causa de um problema no catálogo — o
            # arquivo em si já está seguro em disco, o catálogo é reconstruível dele
            # de qualquer jeito (`catalog/recover.py`).
            logger.exception("fonte %s: falha catalogando %s", self.source.slug, caminho)

    def _agendar_thumbnails(self, caminho: Path) -> None:
        """Roda em background (`asyncio.ensure_future`, não `await`) — miniatura nunca
        pode atrasar o laço de vigilância da captura (plano §11.4: "a captura sempre
        ganha"). Só `kind=tv` — rádio não tem frame."""
        if self.system_root is None or self.source.kind != SourceKind.tv or not self.source.thumbnails:
            return  # 0.3.23: a opção "Miniaturas" desligada era ignorada
        iniciado_em = started_at_do_arquivo(caminho)
        if iniciado_em is None:
            return
        tarefa = asyncio.ensure_future(self._gerar_thumbnails(caminho, iniciado_em))
        self._tarefas_background.add(tarefa)
        tarefa.add_done_callback(self._tarefas_background.discard)

    # Trocável no teste (sem ffmpeg de verdade).
    analisar_conteudo = staticmethod(conteudo.analisar)

    def _agendar_conteudo(self, caminho: Path, duracao_ms: int | None) -> None:
        """Defeitos no conteúdo do bloco (0.3.9), em background: nunca atrasa a vigilância."""
        if self.catalog_conn is None or not duracao_ms:
            return
        iniciado_em = started_at_do_arquivo(caminho)
        if iniciado_em is None:
            return
        tarefa = asyncio.ensure_future(self._analisar_conteudo(caminho, iniciado_em, duracao_ms / 1000))
        self._tarefas_background.add(tarefa)
        tarefa.add_done_callback(self._tarefas_background.discard)

    async def _analisar_conteudo(self, caminho: Path, started_at: str, duracao_s: float) -> None:
        try:
            async with _limite_de_analises():
                resultado = await asyncio.to_thread(
                    self.analisar_conteudo, caminho, duracao_s, tem_video=self.source.kind == SourceKind.tv
                )
            marcar_conteudo(self.catalog_conn, self.source.slug, started_at, resultado)
        except Exception:
            logger.exception("fonte %s: falha analisando o conteúdo de %s", self.source.slug, caminho)

    async def _gerar_thumbnails(self, caminho: Path, started_at: str) -> None:
        pasta = pasta_thumbs_do_dia(self.system_root, self.source.slug, datetime.fromisoformat(started_at))
        try:
            geradas = await asyncio.to_thread(
                self._extrator_thumbnails, caminho, pasta, self.source.segment_seconds
            )
        except Exception:
            logger.exception("fonte %s: falha extraindo miniaturas de %s", self.source.slug, caminho)
            return
        if self.catalog_conn is not None:
            try:
                marcar_has_thumbnails(self.catalog_conn, self.source.slug, started_at, bool(geradas))
            except sqlite3.Error:
                logger.exception("fonte %s: falha marcando has_thumbnails", self.source.slug)
