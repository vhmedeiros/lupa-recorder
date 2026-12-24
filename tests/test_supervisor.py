import asyncio
import signal
import time

import pytest

from lupa_recorder.capture.policy import BackoffPolicy, FlappingTracker
from lupa_recorder.capture.segments import pasta_do_dia
from lupa_recorder.capture.supervisor import (
    YOUTUBE_RESTART_INTERVAL_S,
    EstadoSupervisor,
    MotivoParada,
    SourceSupervisor,
)
from lupa_recorder.catalog.db import conectar
from lupa_recorder.catalog.models import SegmentState, listar_eventos, listar_segmentos
from lupa_recorder.config import SourceConfig
from lupa_recorder.resolve.base import ResolvedInput

FONTE_RADIO = {
    "id": 1,
    "slug": "radio-teste",
    "kind": "radio",
    "protocol": "http",
    "url": "http://exemplo.com/stream",
}

FONTE_YOUTUBE = {
    "id": 7,
    "slug": "tv-youtube-teste",
    "kind": "tv",
    "protocol": "youtube",
    "url": "https://youtube.com/watch?v=abc",
    "url_resolver": "yt_dlp",
}


class RelogioFalso:
    """Substitui `time.time()`/`asyncio.sleep()` no supervisor — o tempo só passa quando
    alguém manda passar, não precisa esperar de verdade nos testes.

    Começa perto de `time.time()` real de propósito: `ultimo_progresso_em` usa `mtime` de
    arquivo de verdade (real, não fake) — se o relógio falso começasse numa época arbitrária
    longe da real, a comparação `agora - ultimo_progresso` ficaria sempre absurdamente
    negativa assim que um arquivo real entrasse na conta, mascarando bug em vez de testar
    a interação de verdade.
    """

    def __init__(self, inicio: float | None = None) -> None:
        self.agora_valor = inicio if inicio is not None else time.time()
        self.chamadas_sleep: list[float] = []

    def agora(self) -> float:
        return self.agora_valor

    async def sleep(self, segundos: float) -> None:
        self.chamadas_sleep.append(segundos)
        self.agora_valor += segundos
        await asyncio.sleep(0)  # cede o event loop de verdade — sem isso o laço do
        # supervisor gira síncrono pra sempre e nunca deixa outra tarefa (ex.: o próprio
        # teste, esperando um `stop.set()`) rodar junto.


class ResolverFalso:
    def __init__(self, urls: list[str] | None = None) -> None:
        self.urls = urls or ["http://exemplo.com/stream"]
        self.chamadas = 0

    async def resolve(self, source: SourceConfig) -> ResolvedInput:
        self.chamadas += 1
        return ResolvedInput(urls=self.urls)


class ProcessoFalso:
    def __init__(self, ignora_sigterm: bool = False, morto_desde_o_inicio: bool = False) -> None:
        self.returncode: int | None = 1 if morto_desde_o_inicio else None
        self.sinais: list[int] = []
        self.ignora_sigterm = ignora_sigterm
        self._morreu = asyncio.Event()
        if morto_desde_o_inicio:
            self._morreu.set()

    def send_signal(self, sig: int) -> None:
        self.sinais.append(sig)
        if sig == signal.SIGTERM and self.ignora_sigterm:
            return
        self.returncode = -sig
        self._morreu.set()

    async def wait(self) -> int:
        await self._morreu.wait()
        return self.returncode  # type: ignore[return-value]


class LauncherFalso:
    def __init__(self, fabrica) -> None:
        self.fabrica = fabrica
        self.comandos: list[list[str]] = []

    async def iniciar(self, comando: list[str]) -> ProcessoFalso:
        self.comandos.append(comando)
        return self.fabrica()


def _supervisor(source_overrides=None, data_root=None, **kwargs):
    source = SourceConfig(**{**FONTE_RADIO, **(source_overrides or {})})
    return SourceSupervisor(
        source,
        data_root,
        resolver=kwargs.pop("resolver", ResolverFalso()),
        watchdog_timeout_s=kwargs.pop("watchdog_timeout_s", 10.0),
        poll_interval_s=kwargs.pop("poll_interval_s", 2.0),
        sigterm_grace_s=kwargs.pop("sigterm_grace_s", 0.05),  # real, mas curto — não fake
        segundo_pedido_grace_s=kwargs.pop("segundo_pedido_grace_s", 0.05),
        # o teste do link novo (0.3.32) faria GET de verdade: aqui ele sempre passa
        testador=kwargs.pop("testador", lambda resolved, source: None),
        **kwargs,
    )


class TestCicloProcessoMorreSozinho:
    async def test_detecta_processo_morto_e_promove_pasta(self, tmp_path):
        relogio = RelogioFalso()
        launcher = LauncherFalso(lambda: ProcessoFalso(morto_desde_o_inicio=True))
        sup = _supervisor(
            data_root=tmp_path, launcher=launcher, agora=relogio.agora, sleep=relogio.sleep
        )

        resultado = await sup._ciclo(asyncio.Event())

        assert resultado.motivo == MotivoParada.processo_morreu
        assert pasta_do_dia(tmp_path, "radio-teste", None).exists()  # garantir_pastas_do_dia rodou


class TestCicloWatchdog:
    async def test_mata_processo_travado_sem_segmento_novo(self, tmp_path):
        relogio = RelogioFalso()
        launcher = LauncherFalso(lambda: ProcessoFalso())  # nunca morre sozinho
        sup = _supervisor(
            data_root=tmp_path,
            launcher=launcher,
            agora=relogio.agora,
            sleep=relogio.sleep,
            watchdog_timeout_s=10.0,
            poll_interval_s=2.0,
        )

        resultado = await sup._ciclo(asyncio.Event())

        assert resultado.motivo == MotivoParada.travado
        assert launcher.comandos  # confirma que chegou a montar/lançar o comando

    async def test_escala_pra_sigkill_quando_sigterm_e_ignorado(self, tmp_path):
        relogio = RelogioFalso()
        processos_criados = []

        def fabrica():
            p = ProcessoFalso(ignora_sigterm=True)
            processos_criados.append(p)
            return p

        launcher = LauncherFalso(fabrica)
        sup = _supervisor(
            data_root=tmp_path,
            launcher=launcher,
            agora=relogio.agora,
            sleep=relogio.sleep,
            watchdog_timeout_s=10.0,
            poll_interval_s=2.0,
            sigterm_grace_s=0.02,
            segundo_pedido_grace_s=0.02,
        )

        resultado = await sup._ciclo(asyncio.Event())

        assert resultado.motivo == MotivoParada.travado
        # dois pedidos de parada e só então o forçado (0.3.11)
        assert processos_criados[0].sinais == [signal.SIGTERM, signal.SIGTERM, signal.SIGKILL]

    async def test_segmento_novo_reseta_o_relogio_do_watchdog(self, tmp_path, monkeypatch):
        # progresso contínuo (um segmento novo a cada poll, acompanhando o relógio) não
        # pode disparar o watchdog, mesmo bem depois do tempo total decorrido já ter
        # passado watchdog_timeout_s muitas vezes. `ultimo_progresso_em` (mtime de
        # arquivo real) é isolado aqui de propósito — um relógio falso acelerado sempre
        # dispara mais rápido que o clock real do filesystem consegue acompanhar, então
        # testar a interação real exigiria tempo de parede de verdade. O que importa
        # (a lógica de comparação `agora - ultimo_progresso`) é testado isolado.
        relogio = RelogioFalso()
        chamadas = {"n": 0}
        stop = asyncio.Event()

        import lupa_recorder.capture.supervisor as mod

        monkeypatch.setattr(mod, "ultimo_progresso_em", lambda *a, **k: relogio.agora_valor)

        async def sleep_com_progresso_sincronizado(segundos):
            chamadas["n"] += 1
            relogio.agora_valor += segundos
            if chamadas["n"] == 10:  # 10 * poll_interval_s(2) = 20s, bem > watchdog_timeout_s(6)
                stop.set()
            await asyncio.sleep(0)

        launcher = LauncherFalso(lambda: ProcessoFalso())
        sup = _supervisor(
            data_root=tmp_path,
            launcher=launcher,
            agora=relogio.agora,
            sleep=sleep_com_progresso_sincronizado,
            watchdog_timeout_s=6.0,
            poll_interval_s=2.0,
        )

        resultado = await sup._ciclo(stop)

        assert resultado.motivo == MotivoParada.parado_externamente
        assert chamadas["n"] == 10


class TestCicloParadaExterna:
    async def test_stop_event_ja_setado_mata_e_para(self, tmp_path):
        relogio = RelogioFalso()
        processo = ProcessoFalso()
        launcher = LauncherFalso(lambda: processo)
        sup = _supervisor(data_root=tmp_path, launcher=launcher, agora=relogio.agora, sleep=relogio.sleep)

        stop = asyncio.Event()
        stop.set()
        resultado = await sup._ciclo(stop)

        assert resultado.motivo == MotivoParada.parado_externamente
        assert signal.SIGTERM in processo.sinais


class TestReinicioPlanejadoYoutube:
    async def test_reinicia_apos_3h_pra_fonte_youtube(self, tmp_path):
        relogio = RelogioFalso()
        launcher = LauncherFalso(lambda: ProcessoFalso())
        sup = _supervisor(
            source_overrides=FONTE_YOUTUBE,
            data_root=tmp_path,
            launcher=launcher,
            agora=relogio.agora,
            sleep=relogio.sleep,
            resolver=ResolverFalso(urls=["http://video", "http://audio"]),
            watchdog_timeout_s=999999,  # não deixa o watchdog disparar primeiro neste teste
            poll_interval_s=60.0,
        )

        resultado = await sup._ciclo(asyncio.Event())

        assert resultado.motivo == MotivoParada.reinicio_planejado

    async def test_link_renovavel_reinicia_no_intervalo_configurado(self, tmp_path):
        """0.3.27: `refresh_interval_seconds` era ignorado — o link só era buscado de novo quando
        o canal caía."""
        relogio = RelogioFalso()
        sup = _supervisor(
            source_overrides={"url_resolver": "http_refresh", "url_refresh_url": "https://api/x",
                              "refresh_interval_seconds": 600},
            data_root=tmp_path,
            launcher=LauncherFalso(lambda: ProcessoFalso()),
            agora=relogio.agora,
            sleep=relogio.sleep,
            resolver=ResolverFalso(urls=["http://fresco"]),
            watchdog_timeout_s=999999,
            poll_interval_s=60.0,
        )
        inicio = relogio.agora()
        resultado = await sup._ciclo(asyncio.Event())
        assert resultado.motivo == MotivoParada.reinicio_planejado
        assert 600 <= relogio.agora() - inicio < 600 + 240 + 61  # intervalo + deslocamento por canal

    async def test_fonte_nao_youtube_nunca_tem_reinicio_planejado(self, tmp_path):
        # sem url_resolver=yt_dlp, `restart_planejado_em` nem é calculado (fica None) —
        # não importa quanto tempo (fake) passe, nunca pode virar reinicio_planejado.
        # Determinístico via contagem de iteração, watchdog desligado de propósito
        # (timeout gigante) pra isolar só o comportamento sob teste.
        relogio = RelogioFalso()
        stop = asyncio.Event()
        chamadas = {"n": 0}

        async def sleep_que_para_depois_de_n(segundos):
            chamadas["n"] += 1
            relogio.agora_valor += segundos
            if chamadas["n"] == 5:
                stop.set()
            await asyncio.sleep(0)

        launcher = LauncherFalso(lambda: ProcessoFalso())
        sup = _supervisor(
            data_root=tmp_path,
            launcher=launcher,
            agora=relogio.agora,
            sleep=sleep_que_para_depois_de_n,
            watchdog_timeout_s=999999,  # isolado — não é o watchdog sob teste aqui
            poll_interval_s=YOUTUBE_RESTART_INTERVAL_S,  # se fosse youtube, dispararia já na 1ª iteração
        )

        resultado = await sup._ciclo(stop)

        assert resultado.motivo == MotivoParada.parado_externamente
        assert chamadas["n"] == 5


class TestRunForever:
    async def test_backoff_e_flapping_apos_varios_processos_morrendo(self, tmp_path):
        relogio = RelogioFalso()
        contador = {"n": 0}
        stop = asyncio.Event()

        def fabrica():
            contador["n"] += 1
            if contador["n"] > 7:
                stop.set()
            return ProcessoFalso(morto_desde_o_inicio=True)

        launcher = LauncherFalso(fabrica)
        sup = _supervisor(
            data_root=tmp_path,
            launcher=launcher,
            agora=relogio.agora,
            sleep=relogio.sleep,
            backoff=BackoffPolicy(base_s=1.0, max_s=60.0),
            flapping=FlappingTracker(janela_s=3600, limite=6),
        )

        await sup.run_forever(stop)

        assert sup.tentativas == 7
        assert sup.estado == EstadoSupervisor.parado  # parou limpo, não travou em flapping
        # mas os restarts 1..7 tiveram backoff crescente registrado
        assert relogio.chamadas_sleep[:4] == [1.0, 2.0, 4.0, 8.0]

    async def test_reinicio_planejado_nao_conta_pra_tentativas(self, tmp_path):
        relogio = RelogioFalso()
        stop = asyncio.Event()
        contador = {"n": 0}

        def fabrica():
            contador["n"] += 1
            if contador["n"] >= 2:
                stop.set()
            return ProcessoFalso()  # nunca morre sozinho — só via reinício planejado

        launcher = LauncherFalso(fabrica)
        sup = _supervisor(
            source_overrides=FONTE_YOUTUBE,
            data_root=tmp_path,
            launcher=launcher,
            agora=relogio.agora,
            sleep=relogio.sleep,
            resolver=ResolverFalso(urls=["http://video", "http://audio"]),
            watchdog_timeout_s=999999,
            poll_interval_s=60.0,
        )

        await sup.run_forever(stop)

        assert sup.tentativas == 0  # nenhum restart "de falha" — só planejado

    async def test_erro_fora_do_ciclo_nao_mata_o_canal(self, tmp_path):
        # 24/12/2026: o OverflowError do backoff saía fora do try do ciclo e a tarefa do canal morria
        # sem log (SBT e Record News parados até reiniciar o serviço). O laço tem de voltar sozinho.
        relogio = RelogioFalso()
        stop = asyncio.Event()
        contador = {"n": 0}

        class BackoffQueQuebraUmaVez(BackoffPolicy):
            def atraso_para_tentativa(self, tentativa):
                if tentativa == 2:
                    raise OverflowError("int too large to convert to float")
                return 1.0

        def fabrica():
            contador["n"] += 1
            if contador["n"] >= 4:
                stop.set()
            return ProcessoFalso(morto_desde_o_inicio=True)

        sup = _supervisor(
            data_root=tmp_path,
            launcher=LauncherFalso(fabrica),
            agora=relogio.agora,
            sleep=relogio.sleep,
            backoff=BackoffQueQuebraUmaVez(),
        )

        await sup.run_forever(stop)

        assert contador["n"] == 4  # seguiu tentando depois do erro
        assert 60.0 in relogio.chamadas_sleep  # esperou 60 s depois do erro, sem girar em falso
        assert sup.estado == EstadoSupervisor.parado

    async def test_rodando_desde_marca_ao_gravar_e_zera_na_falha(self, tmp_path):
        # 0.3.48: a Lupa separa "caiu agora" de "caiu de manhã e voltou" por este horário
        relogio = RelogioFalso()
        inicio = relogio.agora()
        stop = asyncio.Event()
        visto = {}
        contador = {"n": 0}

        def fabrica():
            contador["n"] += 1
            if contador["n"] == 1:
                return ProcessoFalso(morto_desde_o_inicio=True)  # 1ª tentativa falha
            return ProcessoFalso()  # a 2ª grava

        async def dormir(segundos):
            await relogio.sleep(segundos)
            if contador["n"] == 2 and sup.estado == EstadoSupervisor.rodando:
                visto["rodando_desde"] = sup.rodando_desde
                stop.set()

        sup = _supervisor(data_root=tmp_path, launcher=LauncherFalso(fabrica), agora=relogio.agora,
                          sleep=dormir, watchdog_timeout_s=999999)
        await sup.run_forever(stop)
        # marcado quando a 2ª tentativa subiu (depois do 1 s de espera da falha), não na 1ª
        assert visto["rodando_desde"] is not None and visto["rodando_desde"] > inicio
        assert sup.rodando_desde is None  # parado

    async def test_erro_inesperado_no_ciclo_nao_derruba_run_forever(self, tmp_path):
        # achado de campo real (2026-08-28): ffmpeg ausente no PATH subia como
        # FileNotFoundError direto do launcher e matava o asyncio.gather() de TODAS as
        # fontes, não só a com problema. Qualquer erro não previsto tem que virar mais
        # uma tentativa com backoff, nunca propagar.
        relogio = RelogioFalso()
        stop = asyncio.Event()
        contador = {"n": 0}

        class LauncherQuebrado:
            async def iniciar(self, comando):
                contador["n"] += 1
                if contador["n"] >= 3:
                    stop.set()
                raise FileNotFoundError("ffmpeg não encontrado")

        sup = _supervisor(
            data_root=tmp_path,
            launcher=LauncherQuebrado(),
            agora=relogio.agora,
            sleep=relogio.sleep,
        )

        await sup.run_forever(stop)  # não pode levantar — essa é a asserção principal

        # a 3ª chamada já seta `stop` antes de levantar — o laço vê stop=set logo em
        # seguida e sai sem contar mais uma tentativa (mesma regra de qualquer outra
        # parada externa), então só as duas primeiras contam.
        assert sup.tentativas == 2
        assert sup.estado == EstadoSupervisor.parado


class TestNuncaDeixaFfmpegOrfao:
    async def test_erro_na_vigilancia_mata_o_processo(self, tmp_path, monkeypatch):
        processo = ProcessoFalso()
        sup = _supervisor(data_root=tmp_path, launcher=LauncherFalso(lambda: processo))

        async def quebra(*a):
            raise RuntimeError("bug na vigilância")

        monkeypatch.setattr(sup, "_monitorar", quebra)
        with pytest.raises(RuntimeError):
            await sup._ciclo(asyncio.Event())
        assert processo.returncode is not None

    async def test_cancelamento_mata_o_processo(self, tmp_path):
        processo = ProcessoFalso()
        sup = _supervisor(data_root=tmp_path, launcher=LauncherFalso(lambda: processo))
        tarefa = asyncio.create_task(sup._ciclo(asyncio.Event()))
        while sup.estado != EstadoSupervisor.rodando:
            await asyncio.sleep(0)
        tarefa.cancel()
        with pytest.raises(asyncio.CancelledError):
            await tarefa
        assert processo.returncode is not None

    async def test_processo_que_morre_na_hora_do_sinal_nao_quebra(self, tmp_path):
        class Sumiu(ProcessoFalso):
            def send_signal(self, sig):
                raise ProcessLookupError

        await _supervisor(data_root=tmp_path)._matar(Sumiu())


class TestIntegracaoComCatalogo:
    async def test_segmento_promovido_vira_linha_no_catalogo(self, tmp_path):
        conn = conectar(tmp_path / "system" / "catalogo.sqlite3")
        pasta = pasta_do_dia(tmp_path / "data", "radio-teste", None)
        pasta.mkdir(parents=True, exist_ok=True)
        (pasta / "170000.ts.part").write_bytes(b"x" * 1000)
        await asyncio.sleep(0.01)  # mtime diferente do segundo .part
        (pasta / "170400.ts.part").write_bytes(b"y" * 500)  # o mais recente, não promove

        relogio = RelogioFalso()
        stop = asyncio.Event()
        chamadas = {"n": 0}

        async def sleep_que_para_apos_uma_iteracao(segundos):
            chamadas["n"] += 1
            relogio.agora_valor += segundos
            if chamadas["n"] == 1:
                stop.set()
            await asyncio.sleep(0)

        launcher = LauncherFalso(lambda: ProcessoFalso())
        sup = _supervisor(
            data_root=tmp_path / "data",
            launcher=launcher,
            agora=relogio.agora,
            sleep=sleep_que_para_apos_uma_iteracao,
            catalog_conn=conn,
            watchdog_timeout_s=999999,
            poll_interval_s=2.0,
        )

        sup.medir_duracao_ms = lambda _caminho: 240_016
        await sup._ciclo(stop)

        segmentos = listar_segmentos(conn, source_slug="radio-teste")
        assert len(segmentos) == 1
        assert segmentos[0].path.endswith("170000.ts")
        assert segmentos[0].state == SegmentState.ready
        assert segmentos[0].bytes == 1000
        # achado de campo 01/12/2026: duração medida na promoção, não só no recover
        assert segmentos[0].duration_ms == 240_016
        conn.close()

    async def test_restart_e_watchdog_viram_evento_no_catalogo(self, tmp_path):
        conn = conectar(tmp_path / "system" / "catalogo.sqlite3")
        relogio = RelogioFalso()
        launcher = LauncherFalso(lambda: ProcessoFalso(morto_desde_o_inicio=True))
        sup = _supervisor(
            data_root=tmp_path / "data",
            launcher=launcher,
            agora=relogio.agora,
            sleep=relogio.sleep,
            catalog_conn=conn,
        )

        stop = asyncio.Event()
        await sup._ciclo(stop)  # processo já morre no início — nada de watchdog aqui

        eventos = listar_eventos(conn, source_slug="radio-teste")
        assert eventos == []  # o evento "restart" só é gravado em run_forever, não em _ciclo isolado
        conn.close()

    async def test_sem_catalog_conn_nao_quebra_nada(self, tmp_path):
        # catalog_conn é opcional de propósito — a captura não pode depender de banco.
        relogio = RelogioFalso()
        launcher = LauncherFalso(lambda: ProcessoFalso(morto_desde_o_inicio=True))
        sup = _supervisor(
            data_root=tmp_path / "data", launcher=launcher, agora=relogio.agora, sleep=relogio.sleep
        )

        resultado = await sup._ciclo(asyncio.Event())

        assert resultado.motivo == MotivoParada.processo_morreu


class TestIntegracaoComThumbnails:
    @pytest.mark.parametrize("ligada", [True, False])
    async def test_fonte_tv_gera_thumbnails_e_marca_no_catalogo(self, tmp_path, ligada):
        """0.3.23: com a opção "Miniaturas" desligada, a TV não gera (antes, gerava sempre)."""
        conn = conectar(tmp_path / "system" / "catalogo.sqlite3")
        pasta = pasta_do_dia(tmp_path / "data", "tv-teste", None)
        pasta.mkdir(parents=True, exist_ok=True)
        (pasta / "170000.ts.part").write_bytes(b"x" * 1000)
        await asyncio.sleep(0.01)
        (pasta / "170400.ts.part").write_bytes(b"y" * 500)  # o mais recente, não promove

        chamadas_extrator = []

        def extrator_falso(caminho, destino_dir, segment_seconds):
            chamadas_extrator.append((caminho, segment_seconds))
            return [destino_dir / "fake.jpg"]  # não-vazio == sucesso

        relogio = RelogioFalso()
        stop = asyncio.Event()

        async def sleep_que_para_apos_1(segundos):
            stop.set()
            await asyncio.sleep(0)

        launcher = LauncherFalso(lambda: ProcessoFalso())
        sup = _supervisor(
            source_overrides={"slug": "tv-teste", "kind": "tv", "protocol": "hls", "url": "https://x.com/live.m3u8",
                              "thumbnails": ligada},
            data_root=tmp_path / "data",
            launcher=launcher,
            agora=relogio.agora,
            sleep=sleep_que_para_apos_1,
            catalog_conn=conn,
            system_root=tmp_path / "system",
            extrator_thumbnails=extrator_falso,
            watchdog_timeout_s=999999,
        )

        await sup._ciclo(stop)
        await asyncio.sleep(0.05)  # dá tempo da tarefa de background (ensure_future) rodar

        assert len(chamadas_extrator) == (1 if ligada else 0)
        segmentos = listar_segmentos(conn, source_slug="tv-teste")
        if ligada:
            assert segmentos[0].has_thumbnails is True
        conn.close()

    async def test_fonte_radio_nunca_gera_thumbnails(self, tmp_path):
        conn = conectar(tmp_path / "system" / "catalogo.sqlite3")
        pasta = pasta_do_dia(tmp_path / "data", "radio-teste", None)
        pasta.mkdir(parents=True, exist_ok=True)
        (pasta / "170000.ts.part").write_bytes(b"x" * 1000)
        await asyncio.sleep(0.01)
        (pasta / "170400.ts.part").write_bytes(b"y" * 500)

        chamadas_extrator = []

        def extrator_falso(caminho, destino_dir, segment_seconds):
            chamadas_extrator.append(caminho)
            return [destino_dir / "fake.jpg"]

        relogio = RelogioFalso()
        stop = asyncio.Event()

        async def sleep_que_para_apos_1(segundos):
            stop.set()
            await asyncio.sleep(0)

        launcher = LauncherFalso(lambda: ProcessoFalso())
        sup = _supervisor(
            data_root=tmp_path / "data",  # FONTE_RADIO por padrão
            launcher=launcher,
            agora=relogio.agora,
            sleep=sleep_que_para_apos_1,
            catalog_conn=conn,
            system_root=tmp_path / "system",
            extrator_thumbnails=extrator_falso,
            watchdog_timeout_s=999999,
        )

        await sup._ciclo(stop)
        await asyncio.sleep(0.05)

        assert chamadas_extrator == []
        conn.close()


class ProcessoQueSoVeOSegundoPedido(ProcessoFalso):
    """Como o ffmpeg lendo um HLS de pedaços de 10 s: o 1º pedido só seria visto no próximo dado."""

    def send_signal(self, sig: int) -> None:
        self.sinais.append(sig)
        if self.sinais.count(signal.SIGTERM) >= 2 or sig == signal.SIGKILL:
            self.returncode = -sig
            self._morreu.set()


async def test_segundo_pedido_para_sem_forcar(tmp_path):
    """Achado de campo 04/12/2026 (tv-camara): forçada a parar em quase todo reinício."""
    from lupa_recorder.catalog.db import conectar
    from lupa_recorder.catalog.models import listar_eventos

    conn = conectar(tmp_path / "c.sqlite3")
    processo = ProcessoQueSoVeOSegundoPedido()
    sup = _supervisor(data_root=tmp_path, catalog_conn=conn, sigterm_grace_s=0.02, segundo_pedido_grace_s=0.5)
    await sup._matar(processo)
    assert processo.sinais == [signal.SIGTERM, signal.SIGTERM]
    assert listar_eventos(conn, source_slug="radio-teste") == []  # não conta como parada forçada


# ── troca segura do link (0.3.32, E3 do plano de renovação de link) ──

FONTE_RENOVAVEL = {"url_resolver": "http_refresh", "url_refresh_url": "https://api/x", "refresh_interval_seconds": 600}


class ReprovaLinks:
    """Reprova as `falhas` primeiras tentativas (com o link no erro, para ver que ele some)."""

    def __init__(self, falhas: int) -> None:
        self.falhas = falhas
        self.chamadas = 0

    def __call__(self, resolved, source) -> None:
        from lupa_recorder.resolve.base import ResolveError

        self.chamadas += 1
        if self.chamadas <= self.falhas:
            raise ResolveError("o link novo respondeu HTTP 403 em https://cdn.exemplo/x.m3u8?token=SEGREDO")


def _renovavel(tmp_path, relogio, processos, **kwargs):
    def fabrica():
        processos.append(ProcessoFalso())
        return processos[-1]

    kwargs.setdefault("sleep", relogio.sleep)
    return _supervisor(
        source_overrides=FONTE_RENOVAVEL,
        data_root=tmp_path,
        launcher=LauncherFalso(fabrica),
        agora=relogio.agora,
        watchdog_timeout_s=999999,
        poll_interval_s=30.0,
        **kwargs,
    )


async def test_link_novo_que_falha_mantem_o_ffmpeg_antigo_ate_dar_certo(tmp_path):
    relogio, processos = RelogioFalso(), []
    resolver = ResolverFalso(urls=["http://fresco"])
    testador = ReprovaLinks(falhas=2)
    catalogo = conectar(tmp_path / "c.sqlite3")
    sup = _renovavel(tmp_path, relogio, processos, resolver=resolver, testador=testador, catalog_conn=catalogo)

    resultado = await sup._ciclo(asyncio.Event())

    assert resultado.motivo == MotivoParada.reinicio_planejado
    assert testador.chamadas == 3
    assert len(processos) == 1 and processos[0].sinais[0] == signal.SIGTERM  # só parou depois do 3º teste
    assert [e.kind for e in listar_eventos(catalogo, "radio-teste")].count("link_renovado") == 1
    eventos = [e.message for e in listar_eventos(catalogo, "radio-teste") if e.kind == "renovacao_falhou"]
    assert len(eventos) == 2
    assert sorted("60s" in e for e in eventos) == [False, True]  # 1ª falha: 60 s; 2ª: 120 s
    assert any("tenta de novo em 120s" in e for e in eventos)
    assert all("SEGREDO" not in e for e in eventos)
    situacao = sup.situacao_link.para_heartbeat()
    assert situacao["falhas_seguidas"] == 0 and situacao["renovado_em"]
    assert "SEGREDO" not in (situacao["ultimo_erro"] or "")


async def test_troca_planejada_pede_de_novo_em_1s(tmp_path):
    """0.3.41: na troca planejada o 2º pedido sai em 1 s; a parada comum continua esperando 5 s."""
    import time

    relogio, processos = RelogioFalso(), []

    def fabrica():
        processos.append(ProcessoQueSoVeOSegundoPedido())
        return processos[-1]

    sup = _supervisor(
        source_overrides=FONTE_RENOVAVEL,
        data_root=tmp_path,
        launcher=LauncherFalso(fabrica),
        agora=relogio.agora,
        sleep=relogio.sleep,
        watchdog_timeout_s=999999,
        poll_interval_s=30.0,
        resolver=ResolverFalso(urls=["http://fresco"]),
        sigterm_grace_s=30.0,
        segundo_pedido_grace_s=0.5,
    )
    inicio = time.monotonic()
    resultado = await sup._ciclo(asyncio.Event())
    gasto = time.monotonic() - inicio

    assert resultado.motivo == MotivoParada.reinicio_planejado
    assert processos[0].sinais == [signal.SIGTERM, signal.SIGTERM]
    assert 0.9 <= gasto < 5


async def test_proximo_ciclo_usa_o_link_ja_testado_sem_buscar_de_novo(tmp_path):
    relogio, processos = RelogioFalso(), []
    resolver = ResolverFalso(urls=["http://fresco"])
    sup = _renovavel(tmp_path, relogio, processos, resolver=resolver)

    await sup._ciclo(asyncio.Event())
    assert resolver.chamadas == 2  # partida + renovação
    stop = asyncio.Event()
    stop.set()
    await sup._ciclo(stop)
    assert resolver.chamadas == 2  # o 2º ffmpeg subiu com o link da renovação
    assert sup.launcher.comandos[1][sup.launcher.comandos[1].index("-i") + 1] == "http://fresco"


async def test_ffmpeg_que_cai_durante_a_renovacao_nao_aproveita_link_pela_metade(tmp_path):
    relogio, processos = RelogioFalso(), []

    class ResolverLento(ResolverFalso):
        async def resolve(self, source):
            self.chamadas += 1
            if self.chamadas > 1:  # a renovação fica pendurada
                processos[0].returncode = 1  # e o ffmpeg cai nesse meio-tempo
                await asyncio.sleep(3600)
            return ResolvedInput(urls=self.urls)

    sup = _renovavel(tmp_path, relogio, processos, resolver=ResolverLento())
    resultado = await sup._ciclo(asyncio.Event())

    assert resultado.motivo == MotivoParada.processo_morreu
    assert sup._proximo_resolvido is None and sup._renovacao_em_curso is None


async def test_link_fixo_nao_tem_situacao_nem_teste(tmp_path):
    relogio = RelogioFalso()
    testador = ReprovaLinks(falhas=99)
    sup = _supervisor(data_root=tmp_path, launcher=LauncherFalso(lambda: ProcessoFalso()), agora=relogio.agora,
                      sleep=relogio.sleep, testador=testador)
    stop = asyncio.Event()
    stop.set()
    await sup._ciclo(stop)
    assert sup.situacao_link is None and testador.chamadas == 0


async def test_falha_na_partida_conta_na_situacao_do_link(tmp_path):
    from lupa_recorder.resolve.base import ResolveError

    class ResolverQueFalha(ResolverFalso):
        async def resolve(self, source):
            raise ResolveError("https://api/x?chave=SEGREDO não respondeu")

    relogio, stop = RelogioFalso(), asyncio.Event()

    async def sleep_que_para(segundos):
        stop.set()
        await asyncio.sleep(0)

    sup = _renovavel(tmp_path, relogio, [], resolver=ResolverQueFalha(), sleep=sleep_que_para)
    await sup.run_forever(stop)
    situacao = sup.situacao_link.para_heartbeat()
    assert situacao["falhas_seguidas"] == 1 and situacao["renovado_em"] is None
    assert "SEGREDO" not in situacao["ultimo_erro"]


# ── resolvedor navegador (0.3.34, E4): validade do link e espera entre tentativas ──

FONTE_NAVEGADOR = {"protocol": "hls", "kind": "tv", "url": None, "url_resolver": "navegador",
                   "pagina_url": "https://tv.exemplo/ao-vivo", "refresh_interval_seconds": 5400}


class ResolverComValidade(ResolverFalso):
    def __init__(self, expira_em):
        super().__init__(urls=["https://cdn/x.m3u8"])
        self.expira_em = expira_em

    async def resolve(self, source):
        self.chamadas += 1
        return ResolvedInput(urls=self.urls, expira_em=self.expira_em)


async def test_link_com_validade_renova_30_min_antes_de_vencer(tmp_path):
    relogio = RelogioFalso()
    stop = asyncio.Event()
    stop.set()
    for vence_em_min, esperado_min in [(60, 30), (600, None), (20, 5)]:
        sup = _supervisor(source_overrides=FONTE_NAVEGADOR, data_root=tmp_path, agora=relogio.agora,
                          sleep=relogio.sleep, launcher=LauncherFalso(lambda: ProcessoFalso()),
                          resolver=ResolverComValidade(relogio.agora() + vence_em_min * 60))
        await sup._ciclo(stop)
        situacao = sup.situacao_link
        intervalo = situacao.proxima_renovacao - relogio.agora()
        if esperado_min is None:  # vence depois do intervalo do canal: vale o intervalo
            assert 5400 <= intervalo < 5400 + 240
        else:
            assert intervalo == esperado_min * 60
        assert situacao.para_heartbeat()["expira_em"]


async def test_navegador_que_falha_espera_a_escada_e_manda_o_codigo(tmp_path):
    from lupa_recorder.resolve.navegador import SessaoExpirada

    class ResolverSemLogin(ResolverFalso):
        async def resolve(self, source):
            raise SessaoExpirada("sessão expirada: a página tv.exemplo pediu login de novo")

    relogio, stop, esperas = RelogioFalso(), asyncio.Event(), []

    async def sleep_que_conta(segundos):
        esperas.append(segundos)
        if len(esperas) >= 2:
            stop.set()
        await asyncio.sleep(0)

    sup = _supervisor(source_overrides=FONTE_NAVEGADOR, data_root=tmp_path, agora=relogio.agora,
                      sleep=sleep_que_conta, resolver=ResolverSemLogin())
    await sup.run_forever(stop)
    assert esperas[:2] == [60.0, 120.0]  # não abre o Chromium de novo em segundos
    situacao = sup.situacao_link.para_heartbeat()
    assert situacao["ultimo_erro_codigo"] == "sessao_expirada" and situacao["resolvedor"] == "navegador"


async def test_navegador_sem_link_tenta_de_novo_logo_na_primeira_falha(tmp_path):
    # 0.3.46: canal parado porque a página não deu o link (anúncio comprido): 15 s, depois a escada
    from lupa_recorder.resolve.navegador import LinkNaoEncontrado

    class ResolverSemLink(ResolverFalso):
        async def resolve(self, source):
            raise LinkNaoEncontrado("nenhum m3u8 apareceu em 105 s na página tv.exemplo")

    relogio, stop, esperas = RelogioFalso(), asyncio.Event(), []

    async def sleep_que_conta(segundos):
        esperas.append(segundos)
        if len(esperas) >= 3:
            stop.set()
        await asyncio.sleep(0)

    sup = _supervisor(source_overrides=FONTE_NAVEGADOR, data_root=tmp_path, agora=relogio.agora,
                      sleep=sleep_que_conta, resolver=ResolverSemLink())
    await sup.run_forever(stop)
    assert esperas[:3] == [15.0, 60.0, 120.0]
