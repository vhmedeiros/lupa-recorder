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
import contextlib
import enum
import logging
import signal
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Protocol

from lupa_recorder.capture import conteudo, plano_b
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
from lupa_recorder.config import Protocol as Origem
from lupa_recorder.config import SourceConfig, SourceKind, UrlResolver
from lupa_recorder.ferramentas import localizar
from lupa_recorder.resolve import criar_resolver
from lupa_recorder.resolve.base import ResolvedInput, ResolveError, Resolver
from lupa_recorder.resolve.teste_link import testar_link
from lupa_recorder.resolve.validade import parece_token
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
# Troca planejada (0.3.41): o link novo já está testado e o ffmpeg antigo vai sair de qualquer jeito, então
# o 2º pedido sai em 1 s, não em 5 s. Medido no campo (22/12/2026, E3): a espera de 5 s era a maior parte
# do buraco de 3 a 12 s de programa a cada troca. A parada comum (serviço, watchdog) segue com 5 s.
PRIMEIRO_PEDIDO_TROCA_S = 1.0
YOUTUBE_RESTART_INTERVAL_S = 3 * 3600  # ajuste 2026-08-28 — metade da janela medida (~6h)
# 0.3.34: link com validade legível (resolve/validade.py) renova 30 min antes de vencer, nunca em
# menos de 5 min (link que já chega quase vencido não pode virar renovação sem fim).
MARGEM_ANTES_DE_VENCER_S = 30 * 60
INTERVALO_MINIMO_RENOVACAO_S = 5 * 60
TEMPO_SAUDAVEL_PRA_RESETAR_BACKOFF_S = 300.0
# Troca segura do link (0.3.32, E3 do plano de renovação de link). No reinício planejado, o link
# novo é buscado e testado com o ffmpeg antigo ainda gravando; só se der certo o ffmpeg é trocado.
# Se falhar, o antigo segue e a busca é refeita depois destas esperas (a última se repete).
ESPERAS_RENOVACAO_S = (60.0, 120.0, 300.0, 600.0)
# 0.3.46: canal parado cuja página não deu o link (anúncio comprido, player lento) tenta de novo em 15 s
# na 1ª falha, e só depois segue a escada (60, 120…): cada minuto ali é um minuto sem gravar. Sessão
# expirada e conta em uso seguem a escada desde o início.
ESPERA_APOS_ERRO_NO_LACO_S = 60.0  # 0.3.47: erro fora do ciclo (run_forever)
ESPERA_CURTA_NAVEGADOR_S = 15.0
# Plano B da rádio (0.3.35): a procura do link novo na página (Chromium + 20 s de áudio) tem este teto.
PRAZO_PLANO_B_S = 240.0
# Busca + teste juntos: o yt-dlp leva até 2 × 30 s, o teste até 15 s por link.
PRAZO_RENOVACAO_S = 150.0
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


def _iso(instante: float | None) -> str | None:
    return datetime.fromtimestamp(instante).astimezone().isoformat(timespec="seconds") if instante else None


@dataclass
class SituacaoLink:
    """Como anda o link de um canal renovável (0.3.32), para o heartbeat. **Nunca** o link."""

    resolvedor: str
    renovado_em: float | None = None
    proxima_renovacao: float | None = None
    falhas_seguidas: int = 0
    ultimo_erro: str | None = None
    ultimo_erro_em: float | None = None
    # 0.3.34: validade lida do link (se der) e o tipo do último erro (ex.: `sessao_expirada`)
    expira_em: float | None = None
    ultimo_erro_codigo: str | None = None

    def deu_certo(self, agora: float, expira_em: float | None = None) -> None:
        self.renovado_em, self.falhas_seguidas, self.expira_em = agora, 0, expira_em
        self.ultimo_erro_codigo = None

    def falhou(self, agora: float, erro: str, codigo: str = "erro") -> None:
        self.falhas_seguidas += 1
        self.ultimo_erro, self.ultimo_erro_em = sem_links(erro)[:300], agora
        self.ultimo_erro_codigo = codigo

    def para_heartbeat(self) -> dict:
        return {
            "resolvedor": self.resolvedor,
            "renovado_em": _iso(self.renovado_em),
            "proxima_renovacao": _iso(self.proxima_renovacao),
            "falhas_seguidas": self.falhas_seguidas,
            "ultimo_erro": self.ultimo_erro,
            "ultimo_erro_em": _iso(self.ultimo_erro_em),
            "ultimo_erro_codigo": self.ultimo_erro_codigo,
            "expira_em": _iso(self.expira_em),
        }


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
        testador: Callable[[ResolvedInput, SourceConfig], None] = testar_link,
        sleep=asyncio.sleep,
        agora=time.time,
        procurar_link: Callable | None = None,
        classificar: Callable[[str], str] = plano_b.classificar_queda,
        confirmar: Callable[[str], None] | None = None,
        ao_trocar_link: Callable[[SourceConfig, str, str, bool], None] | None = None,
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
        self._testador = testador
        self._sleep = sleep
        self._agora = agora

        self.estado = EstadoSupervisor.parado
        self.tentativas = 0
        # 0.3.48: desde quando grava sem cair (o reinício planejado não zera; falha zera). Vai no heartbeat
        # para a Lupa separar "caiu agora" de "caiu de manhã e voltou"
        self.rodando_desde: float | None = None
        # Último aviso do ffmpeg (0.3.9), sem link: `{"em": iso, "texto": ...}`. Vai no heartbeat.
        self.ultimo_aviso: dict | None = None
        # Link renovável (YouTube, http_refresh): situação para o heartbeat e o link já testado
        # que o próximo ciclo usa (troca segura, 0.3.32). Link fixo e placa: sem situação.
        self.situacao_link: SituacaoLink | None = (
            SituacaoLink(resolvedor=str(source.url_resolver)) if self._renovavel else None
        )
        # Plano B da rádio que muda de servidor (0.3.35, E4b): link fixo com a página da rádio.
        self.plano_b: plano_b.EstadoPlanoB | None = (
            plano_b.EstadoPlanoB()
            if source.url_resolver == UrlResolver.static and source.pagina_url
            and source.protocol in (Origem.http, Origem.hls)
            else None
        )
        self._procurar_link = procurar_link
        self._classificar = classificar
        self._confirmar = confirmar
        self._ao_trocar_link = ao_trocar_link
        self._proximo_resolvido: ResolvedInput | None = None
        # validade do link que o ffmpeg está usando agora (0.3.34), para agendar a renovação
        self._expira_em: float | None = None
        self._renovacao_em_curso: asyncio.Future | None = None
        # tarefas de background (extração de thumbnail) — precisa de referência forte, senão
        # o asyncio pode coletar a tarefa no meio antes dela rodar (pegadinha documentada:
        # "save a reference to the result of create_task/ensure_future").
        self._tarefas_background: set[asyncio.Future] = set()

    @property
    def _renovavel(self) -> bool:
        return self.source.url_resolver in (UrlResolver.yt_dlp, UrlResolver.http_refresh, UrlResolver.navegador)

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
        """O laço do canal, que **nunca** termina antes do `stop_event` (0.3.47). Um erro fora do try de
        cada ciclo (na conta da espera, no registro do evento) matava a tarefa sem log, e o canal ficava
        parado até reiniciar o serviço; agora vira `erro_inesperado` e o laço volta em 60 s."""
        while not stop_event.is_set():
            try:
                await self._laco(stop_event)
            except Exception as exc:
                logger.exception("fonte %s: erro inesperado no laço do canal", self.source.slug)
                with contextlib.suppress(Exception):
                    self._evento("erro_inesperado", f"laço do canal: {type(exc).__name__}: {exc}"[:500],
                                 nivel=logging.ERROR)
                self.estado = EstadoSupervisor.reiniciando
                self.rodando_desde = None
                await self._dormir_ou_parar(ESPERA_APOS_ERRO_NO_LACO_S, stop_event)
        self.estado = EstadoSupervisor.parado
        self.rodando_desde = None

    async def _laco(self, stop_event: asyncio.Event) -> None:
        while not stop_event.is_set():
            espera_minima = 0.0
            try:
                resultado = await self._ciclo(stop_event)
            except (ResolveError, StrategyError) as exc:
                # falha ESPERADA de fonte (live do YouTube que ainda não começou, URL que não
                # resolve, placa desconectada): uma linha de log, sem traceback — achado de
                # campo 01/12/2026, a TV Assembleia fora de sessão enchia o journal com um
                # traceback inteiro a cada tentativa. Segue o mesmo backoff de qualquer queda.
                texto = sem_links(str(exc).strip().splitlines()[-1])[:500] if str(exc).strip() else type(exc).__name__
                if self.situacao_link is not None:
                    self.situacao_link.falhou(self._agora(), texto, getattr(exc, "codigo", "erro"))
                self._evento("fonte_indisponivel", texto)
                espera_minima = self._espera_do_navegador()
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

            if self.plano_b is not None and await self._tentar_plano_b():
                # link novo achado e testado: sobe já com ele, sem backoff
                self.rodando_desde = None
                self.tentativas = 0
                self.estado = EstadoSupervisor.reiniciando
                continue

            self.rodando_desde = None
            self.tentativas += 1
            self.flapping.registrar_restart(self._agora())
            self.estado = (
                EstadoSupervisor.flapping
                if self.flapping.esta_flapping(self._agora())
                else EstadoSupervisor.reiniciando
            )
            atraso = max(self.backoff.atraso_para_tentativa(self.tentativas), espera_minima)
            self._evento(
                "restart",
                f"parou ({resultado.motivo}), tentativa {self.tentativas}, esperando {atraso:.0f}s",
            )
            if atraso:
                await self._dormir_ou_parar(atraso, stop_event)

    async def _ciclo(self, stop_event: asyncio.Event) -> ResultadoCiclo:
        self.estado = EstadoSupervisor.resolvendo
        await self.strategy.preflight()
        # troca segura (0.3.32): o reinício planejado já deixou o link novo buscado e testado
        resolved, self._proximo_resolvido = self._proximo_resolvido, None
        if resolved is None:
            resolved = await self.resolver.resolve(self.source)
            if self.situacao_link is not None:
                self.situacao_link.deu_certo(self._agora(), resolved.expira_em)
        self._expira_em = resolved.expira_em

        garantir_pastas_do_dia(self.data_root, self.source.slug)
        self._preparar_ao_vivo()
        comando = self._montar_comando(resolved)
        processo = await self.launcher.iniciar(comando)
        self.estado = EstadoSupervisor.rodando
        if self.rodando_desde is None:
            self.rodando_desde = self._agora()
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
            + self.strategy.map_args_do_link(resolved)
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
        elif self.source.url_resolver in (UrlResolver.http_refresh, UrlResolver.navegador):
            # 0.3.27: o link renovável é buscado de novo a cada `refresh_interval_seconds`, como
            # promete a opção. Antes, só era buscado quando o canal caía — com o token vencendo
            # no meio da gravação, o canal caía primeiro e só depois renovava.
            restart_planejado_em = inicio + self._intervalo_renovacao(inicio)

        if self.situacao_link is not None:
            self.situacao_link.proxima_renovacao = restart_planejado_em
        try:
            return await self._vigiar(processo, inicio, stop_event, restart_planejado_em, ultimo_progresso)
        finally:
            renovacao = self._renovacao_em_curso
            self._renovacao_em_curso = None
            if renovacao is not None and not renovacao.done():
                renovacao.cancel()

    async def _tentar_plano_b(self) -> bool:
        """O link fixo morreu de vez? Procura o novo na página da rádio (E4b, decisão D8). True = trocou."""
        from lupa_recorder.resolve.navegador import capturar, servidor

        estado, agora, antigo = self.plano_b, self._agora(), self.source.url or ""
        classe = await asyncio.to_thread(self._classificar, antigo)
        estado.registrar(classe)
        if not estado.pode_procurar(agora):
            if estado.esgotou(agora) and not estado.esgotado_avisado:
                estado.esgotado_avisado = True
                self._evento("plano_b_esgotado", f"o link morreu de novo e já houve {plano_b.TROCAS_POR_DIA} trocas "
                             "em 24 h: não procuro mais por hoje; confira a rádio", nivel=logging.ERROR)
            return False
        self._evento("plano_b_procura", f"o link fixo morreu ({estado.erros_seguidos} erros de endereço seguidos em "
                     f"{servidor(antigo)}); procurando o novo na página da rádio", nivel=logging.INFO)
        procurar = self._procurar_link or capturar
        confirmar = self._confirmar or (
            lambda url: plano_b.confirmar_ao_vivo(url, testar=lambda r: self._testador(r, self.source))
        )

        async def buscar() -> str:
            captura = await asyncio.to_thread(procurar, self.source)
            if captura.url == antigo:
                raise ResolveError("a página ainda toca o mesmo link")
            await asyncio.to_thread(confirmar, captura.url)
            return captura.url

        try:
            novo = await asyncio.wait_for(buscar(), timeout=PRAZO_PLANO_B_S)
        except Exception as exc:  # noqa: BLE001 - qualquer falha da procura: segue tentando o link antigo
            estado.procura_falhou(agora)
            texto = sem_links(str(exc).strip().splitlines()[-1])[:300] if str(exc).strip() else type(exc).__name__
            self._evento("plano_b_falhou", f"não achei um link novo que sirva ({texto}); procuro de novo em 1 h e "
                         "sigo tentando o link antigo")
            return False

        fixo = not parece_token(novo)
        self.source = self.source.model_copy(update={"url": novo})
        estado.trocou(agora)
        motivo = f"plano B: {servidor(antigo)} deu erro de endereço {plano_b.ERROS_PARA_PROCURAR} vezes seguidas"
        self._evento("plano_b_trocou", f"link novo achado na página e testado ({servidor(antigo)} → {servidor(novo)}); "
                     "gravando com ele" + ("" if fixo else ". Ele tem token e vai vencer: troque o canal para "
                                           "url_resolver=navegador"), nivel=logging.INFO)
        if self._ao_trocar_link is not None:
            try:
                self._ao_trocar_link(self.source, antigo, motivo, fixo)
            except Exception:  # o aviso não pode derrubar a gravação
                logger.exception("fonte %s: falha avisando a troca do link", self.source.slug)
        return True

    def _espera_do_navegador(self) -> float:
        """0.3.34: a página que não deu o link não é aberta de novo em segundos (cada vez é um Chromium e
        um acesso ao site): segue a escada da renovação, pelas falhas seguidas. 0.3.46: sem link na página
        (não é login), a 1ª repetição sai antes (`ESPERA_CURTA_NAVEGADOR_S`)."""
        if self.source.url_resolver != UrlResolver.navegador or self.situacao_link is None:
            return 0.0
        falhas = max(self.situacao_link.falhas_seguidas, 1)
        escada = ESPERAS_RENOVACAO_S
        if self.situacao_link.ultimo_erro_codigo == "link_nao_encontrado":
            escada = (ESPERA_CURTA_NAVEGADOR_S, *ESPERAS_RENOVACAO_S)
        return escada[min(falhas, len(escada)) - 1]

    def _intervalo_renovacao(self, agora: float) -> float:
        """`refresh_interval_seconds` (com o deslocamento por canal), ou 30 min antes de o link vencer,
        se a validade for conhecida e vier antes (0.3.34)."""
        intervalo = self.source.refresh_interval_seconds + self._offset_restart_planejado_s()
        if self._expira_em is not None:
            ate_vencer = self._expira_em - MARGEM_ANTES_DE_VENCER_S - agora
            intervalo = min(intervalo, max(ate_vencer, INTERVALO_MINIMO_RENOVACAO_S))
        return intervalo

    async def _buscar_e_testar(self) -> ResolvedInput:
        """O link novo, já testado. Roda em segundo plano, com o ffmpeg antigo gravando."""

        async def buscar() -> ResolvedInput:
            novo = await self.resolver.resolve(self.source)
            await asyncio.to_thread(self._testador, novo, self.source)
            return novo

        try:
            return await asyncio.wait_for(buscar(), timeout=PRAZO_RENOVACAO_S)
        except TimeoutError as exc:
            raise ResolveError(f"a busca do link novo passou de {PRAZO_RENOVACAO_S:.0f} s") from exc

    async def _vigiar(
        self,
        processo: ProcessoAsync,
        inicio: float,
        stop_event: asyncio.Event,
        restart_planejado_em: float | None,
        ultimo_progresso: float,
    ) -> MotivoParada:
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

            if restart_planejado_em is not None and agora >= restart_planejado_em and self._renovacao_em_curso is None:
                self._renovacao_em_curso = asyncio.ensure_future(self._buscar_e_testar())
            renovacao = self._renovacao_em_curso
            if renovacao is not None and renovacao.done():
                self._renovacao_em_curso = None
                erro = renovacao.exception()
                if erro is None:
                    # link novo pronto e respondendo: agora sim troca o ffmpeg
                    self._proximo_resolvido = renovacao.result()
                    if self.situacao_link is not None:
                        self.situacao_link.deu_certo(agora, self._proximo_resolvido.expira_em)
                    # 0.3.33: o sucesso também fica no journal e no catálogo (antes, só a falha
                    # aparecia, e não dava para conferir se a troca aconteceu). Não conta como problema.
                    self._evento("link_renovado", "link novo testado; trocando o ffmpeg", nivel=logging.INFO)
                    await self._matar(processo, primeiro_grace_s=min(PRIMEIRO_PEDIDO_TROCA_S, self.sigterm_grace_s))
                    return MotivoParada.reinicio_planejado
                # sem o link: o erro do resolvedor ou do teste pode trazer o token (0.3.20: nunca no log)
                texto = sem_links(str(erro).strip().splitlines()[-1])[:300] if str(erro).strip() else type(erro).__name__
                falhas = self.situacao_link.falhas_seguidas + 1 if self.situacao_link is not None else 1
                espera = ESPERAS_RENOVACAO_S[min(falhas, len(ESPERAS_RENOVACAO_S)) - 1]
                restart_planejado_em = agora + espera
                if self.situacao_link is not None:
                    self.situacao_link.falhou(agora, texto, getattr(erro, "codigo", "erro"))
                    self.situacao_link.proxima_renovacao = restart_planejado_em
                self._evento(
                    "renovacao_falhou",
                    f"link novo não ficou pronto ({texto}); segue com o atual, tenta de novo em {espera:.0f}s",
                )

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

    async def _matar(self, processo: ProcessoAsync, *, primeiro_grace_s: float | None = None) -> None:
        if processo.returncode is not None:
            return
        espera = self.sigterm_grace_s if primeiro_grace_s is None else primeiro_grace_s
        try:
            processo.send_signal(signal.SIGTERM)
            await asyncio.wait_for(processo.wait(), timeout=espera)
        except ProcessLookupError:
            return  # morreu sozinho entre a checagem e o sinal
        except TimeoutError:
            pass
        else:
            return
        # Achado de campo 04/12/2026 (tv-camara, HLS): o 1º pedido só é visto quando chega o
        # próximo dado. O 2º corta a espera.
        logger.info("fonte %s: o ffmpeg não parou em %.0f s; pedindo de novo", self.source.slug, espera)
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
