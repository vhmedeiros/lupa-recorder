from datetime import datetime, timedelta
from pathlib import Path

from lupa_recorder.catalog.db import conectar
from lupa_recorder.catalog.models import (
    Segment,
    SegmentState,
    definir_hold_until,
    inserir_segmento,
    listar_eventos,
    listar_segmentos,
)
from lupa_recorder.config import Tier
from lupa_recorder.retention.gc import (
    executar_ciclo,
    purgar_expirados_por_idade,
    purgar_por_pressao,
)

AGORA = datetime(2026, 8, 28, 12, 0, 0)


def _seg(base, slug, dias_atras, tamanho=1000, hold_until=None):
    return Segment(
        source_slug=slug,
        path=str(base / slug / f"{dias_atras}.ts"),
        started_at=(AGORA - timedelta(days=dias_atras)).isoformat(),
        bytes=tamanho,
        hold_until=hold_until,
    )


def _criar_arquivo_do_segmento(seg: Segment) -> None:
    caminho = Path(seg.path)
    caminho.parent.mkdir(parents=True, exist_ok=True)
    caminho.write_bytes(b"x" * seg.bytes)


def _conn(tmp_path):
    return conectar(tmp_path / "catalogo.sqlite3")


class TestPurgarExpiradosPorIdade:
    def test_apaga_segmento_mais_velho_que_o_tier(self, tmp_path):
        conn = _conn(tmp_path)
        seg = _seg(tmp_path, "radio-x", dias_atras=6)  # standard = 5 dias
        _criar_arquivo_do_segmento(seg)
        inserir_segmento(conn, seg)

        apagados = purgar_expirados_por_idade(conn, {"radio-x": Tier.standard}, AGORA)

        assert len(apagados) == 1
        assert not Path(seg.path).exists()
        assert listar_segmentos(conn, "radio-x")[0].state == SegmentState.purged

    def test_nao_apaga_dentro_do_prazo(self, tmp_path):
        conn = _conn(tmp_path)
        seg = _seg(tmp_path, "radio-x", dias_atras=3)  # standard = 5 dias, ainda dentro
        _criar_arquivo_do_segmento(seg)
        inserir_segmento(conn, seg)

        apagados = purgar_expirados_por_idade(conn, {"radio-x": Tier.standard}, AGORA)

        assert apagados == []
        assert Path(seg.path).exists()

    def test_respeita_tier_diferente_por_fonte(self, tmp_path):
        conn = _conn(tmp_path)
        critico = _seg(tmp_path, "tv-critica", dias_atras=6)  # critical = 7 dias, ainda dentro
        padrao = _seg(tmp_path, "radio-padrao", dias_atras=6)  # standard = 5 dias, expirado
        _criar_arquivo_do_segmento(critico)
        _criar_arquivo_do_segmento(padrao)
        inserir_segmento(conn, critico)
        inserir_segmento(conn, padrao)

        apagados = purgar_expirados_por_idade(
            conn, {"tv-critica": Tier.critical, "radio-padrao": Tier.standard}, AGORA
        )

        assert [s.source_slug for s in apagados] == ["radio-padrao"]
        assert Path(critico.path).exists()

    def test_hold_until_no_futuro_protege(self, tmp_path):
        conn = _conn(tmp_path)
        seg = _seg(tmp_path, "radio-x", dias_atras=10, hold_until=(AGORA + timedelta(days=1)).isoformat())
        _criar_arquivo_do_segmento(seg)
        inserir_segmento(conn, seg)

        apagados = purgar_expirados_por_idade(conn, {"radio-x": Tier.standard}, AGORA)

        assert apagados == []
        assert Path(seg.path).exists()

    def test_hold_until_no_passado_nao_protege_mais(self, tmp_path):
        conn = _conn(tmp_path)
        seg = _seg(tmp_path, "radio-x", dias_atras=10, hold_until=(AGORA - timedelta(days=1)).isoformat())
        _criar_arquivo_do_segmento(seg)
        inserir_segmento(conn, seg)

        apagados = purgar_expirados_por_idade(conn, {"radio-x": Tier.standard}, AGORA)

        assert len(apagados) == 1

    def test_gera_evento_gc_purge(self, tmp_path):
        conn = _conn(tmp_path)
        seg = _seg(tmp_path, "radio-x", dias_atras=6)
        _criar_arquivo_do_segmento(seg)
        inserir_segmento(conn, seg)

        purgar_expirados_por_idade(conn, {"radio-x": Tier.standard}, AGORA)

        eventos = listar_eventos(conn, source_slug="radio-x")
        assert any(e.kind == "gc_purge" for e in eventos)

    def test_arquivo_ja_ausente_ainda_marca_purged(self, tmp_path):
        # o registro no catálogo não pode depender do arquivo existir — já pode ter sumido
        # por outro motivo (disco limpo à mão, por exemplo).
        conn = _conn(tmp_path)
        seg = _seg(tmp_path, "radio-x", dias_atras=6)
        inserir_segmento(conn, seg)  # nunca criou o arquivo de verdade

        apagados = purgar_expirados_por_idade(conn, {"radio-x": Tier.standard}, AGORA)

        assert len(apagados) == 1


class TestPurgarPorPressao:
    def test_sacrifica_background_antes_de_standard(self, tmp_path):
        conn = _conn(tmp_path)
        bg = _seg(tmp_path, "radio-bg", dias_atras=1, tamanho=500)
        std = _seg(tmp_path, "radio-std", dias_atras=1, tamanho=500)
        _criar_arquivo_do_segmento(bg)
        _criar_arquivo_do_segmento(std)
        inserir_segmento(conn, bg)
        inserir_segmento(conn, std)

        apagados = purgar_por_pressao(
            conn, {"radio-bg": Tier.background, "radio-std": Tier.standard}, bytes_a_liberar=500, agora=AGORA
        )

        assert [s.source_slug for s in apagados] == ["radio-bg"]
        assert Path(std.path).exists()  # standard não foi tocado, background já bastou

    def test_mais_antigo_primeiro_dentro_do_tier(self, tmp_path):
        conn = _conn(tmp_path)
        antigo = _seg(tmp_path, "radio-x", dias_atras=3, tamanho=500)
        recente = _seg(tmp_path, "radio-x", dias_atras=1, tamanho=500)
        _criar_arquivo_do_segmento(antigo)
        _criar_arquivo_do_segmento(recente)
        inserir_segmento(conn, antigo)
        inserir_segmento(conn, recente)

        apagados = purgar_por_pressao(conn, {"radio-x": Tier.standard}, bytes_a_liberar=500, agora=AGORA)

        assert len(apagados) == 1
        assert apagados[0].started_at == antigo.started_at
        assert Path(recente.path).exists()

    def test_para_assim_que_libera_o_suficiente(self, tmp_path):
        conn = _conn(tmp_path)
        for i in range(5):
            seg = _seg(tmp_path, "radio-x", dias_atras=i + 1, tamanho=1000)
            _criar_arquivo_do_segmento(seg)
            inserir_segmento(conn, seg)

        apagados = purgar_por_pressao(conn, {"radio-x": Tier.standard}, bytes_a_liberar=2500, agora=AGORA)

        assert len(apagados) == 3  # 3 × 1000 >= 2500, não precisa dos outros 2

    def test_hold_until_protege_mesmo_sob_pressao(self, tmp_path):
        conn = _conn(tmp_path)
        protegido = _seg(tmp_path, "radio-x", dias_atras=5, tamanho=1000, hold_until=(AGORA + timedelta(days=1)).isoformat())
        livre = _seg(tmp_path, "radio-x", dias_atras=1, tamanho=1000)
        _criar_arquivo_do_segmento(protegido)
        _criar_arquivo_do_segmento(livre)
        inserir_segmento(conn, protegido)
        inserir_segmento(conn, livre)

        apagados = purgar_por_pressao(conn, {"radio-x": Tier.standard}, bytes_a_liberar=1000, agora=AGORA)

        assert [s.started_at for s in apagados] == [livre.started_at]
        assert Path(protegido.path).exists()

    def test_nunca_toca_em_segmento_marcado_via_definir_hold_until(self, tmp_path):
        conn = _conn(tmp_path)
        seg = _seg(tmp_path, "radio-x", dias_atras=5, tamanho=1000)
        _criar_arquivo_do_segmento(seg)
        inserir_segmento(conn, seg)
        definir_hold_until(conn, "radio-x", seg.started_at, (AGORA + timedelta(hours=72)).isoformat())

        apagados = purgar_por_pressao(conn, {"radio-x": Tier.standard}, bytes_a_liberar=1000, agora=AGORA)

        assert apagados == []


class TestExecutarCiclo:
    def test_sem_pressao_so_roda_idade(self, tmp_path):
        conn = _conn(tmp_path)
        data_root = tmp_path / "data"
        expirado = _seg(tmp_path, "radio-x", dias_atras=6)
        expirado = Segment(**{**expirado.__dict__, "path": str(data_root / "radio-x" / "velho.ts")})
        _criar_arquivo_do_segmento(expirado)
        inserir_segmento(conn, expirado)

        resultado = executar_ciclo(
            conn, data_root, {"radio-x": Tier.standard}, agora=AGORA, medir_uso_pct=lambda p: 0.10
        )

        assert len(resultado.apagados_por_idade) == 1
        assert resultado.apagados_por_pressao == []
        assert resultado.bytes_liberados == expirado.bytes

    def test_pressao_alta_dispara_sacrificio_extra(self, tmp_path):
        conn = _conn(tmp_path)
        data_root = tmp_path / "data"
        seg = _seg(tmp_path, "radio-x", dias_atras=1, tamanho=1000)  # dentro do prazo, só pressão pega
        seg = Segment(**{**seg.__dict__, "path": str(data_root / "radio-x" / "recente.ts")})
        _criar_arquivo_do_segmento(seg)
        inserir_segmento(conn, seg)

        resultado = executar_ciclo(
            conn,
            data_root,
            {"radio-x": Tier.standard},
            agora=AGORA,
            watermark_high=0.85,
            watermark_low=0.70,
            medir_uso_pct=lambda p: 0.90,  # acima do watermark_high
            medir_total_bytes=lambda p: 10_000,
        )

        assert resultado.apagados_por_idade == []
        assert len(resultado.apagados_por_pressao) == 1

    def test_pressao_baixa_nao_sacrifica_nada_alem_da_idade(self, tmp_path):
        conn = _conn(tmp_path)
        data_root = tmp_path / "data"

        resultado = executar_ciclo(
            conn, data_root, {"radio-x": Tier.standard}, agora=AGORA, medir_uso_pct=lambda p: 0.50
        )

        assert resultado.apagados_por_pressao == []


class TestExecutarLoop:
    async def test_roda_periodicamente_ate_parar(self, tmp_path):
        import asyncio

        from lupa_recorder.retention.gc import executar_loop

        conn = _conn(tmp_path)
        data_root = tmp_path / "data"
        stop = asyncio.Event()
        chamadas = {"n": 0}

        async def sleep_que_para_apos_3(segundos):
            chamadas["n"] += 1
            if chamadas["n"] >= 3:
                stop.set()
            await asyncio.sleep(0)

        await executar_loop(
            conn,
            data_root,
            {"radio-x": Tier.standard},
            stop,
            poll_interval_s=1.0,
            sleep=sleep_que_para_apos_3,
            medir_uso_pct=lambda p: 0.10,
        )

        assert chamadas["n"] == 3

    async def test_erro_no_ciclo_nao_derruba_o_loop(self, tmp_path):
        import asyncio

        from lupa_recorder.retention.gc import executar_loop

        conn = _conn(tmp_path)
        stop = asyncio.Event()
        chamadas = {"n": 0}

        async def sleep_que_para_apos_2(segundos):
            chamadas["n"] += 1
            if chamadas["n"] >= 2:
                stop.set()
            await asyncio.sleep(0)

        def uso_que_explode(p):
            raise RuntimeError("disco inacessível, simulado")

        # não pode levantar — essa é a asserção principal
        await executar_loop(
            conn,
            tmp_path / "data",
            {"radio-x": Tier.standard},
            stop,
            poll_interval_s=1.0,
            sleep=sleep_que_para_apos_2,
            medir_uso_pct=uso_que_explode,
        )

        assert chamadas["n"] == 2


# ── limpeza do resto (0.3.7, achado de 04/12/2026) ────────────────────────────


class TestLimpezaDoResto:
    def test_partial_segue_o_prazo_do_canal(self, tmp_path):
        conn = _conn(tmp_path)
        for dias in (6, 1):
            seg = _seg(tmp_path, "radio-x", dias)
            seg.state = SegmentState.partial
            _criar_arquivo_do_segmento(seg)
            inserir_segmento(conn, seg)
        apagados = purgar_expirados_por_idade(conn, {"radio-x": Tier.standard}, AGORA)
        assert [s.started_at for s in apagados] == [(AGORA - timedelta(days=6)).isoformat()]

    def test_canal_fora_da_configuracao_usa_o_maior_prazo(self, tmp_path):
        conn = _conn(tmp_path)
        for dias in (8, 6):
            seg = _seg(tmp_path, "removido", dias)
            _criar_arquivo_do_segmento(seg)
            inserir_segmento(conn, seg)
        apagados = purgar_expirados_por_idade(conn, {}, AGORA)
        assert len(apagados) == 1 and apagados[0].started_at == (AGORA - timedelta(days=8)).isoformat()

    def test_pressao_sacrifica_canal_removido_primeiro(self, tmp_path):
        conn = _conn(tmp_path)
        for slug, dias in (("radio-x", 4), ("removido", 1)):
            seg = _seg(tmp_path, slug, dias)
            _criar_arquivo_do_segmento(seg)
            inserir_segmento(conn, seg)
        apagados = purgar_por_pressao(conn, {"radio-x": Tier.background}, 1000, AGORA)
        assert [s.source_slug for s in apagados] == ["removido"]

    def test_arquivo_que_nao_sai_nao_para_os_outros(self, tmp_path, monkeypatch):
        conn = _conn(tmp_path)
        for dias in (9, 8):
            seg = _seg(tmp_path, "radio-x", dias)
            _criar_arquivo_do_segmento(seg)
            inserir_segmento(conn, seg)
        original = Path.unlink

        def unlink_falha_no_9(self, *a, **k):
            if self.name == "9.ts":
                raise PermissionError("sem permissão")
            return original(self, *a, **k)

        monkeypatch.setattr(Path, "unlink", unlink_falha_no_9)
        apagados = purgar_expirados_por_idade(conn, {"radio-x": Tier.standard}, AGORA)
        assert [Path(s.path).name for s in apagados] == ["8.ts"]
        estados = {Path(s.path).name: s.state for s in listar_segmentos(conn)}
        assert estados == {"9.ts": SegmentState.ready, "8.ts": SegmentState.purged}


def test_quarentena_vazia_sai_na_hora_e_cheia_com_7_dias(tmp_path):
    import os

    from lupa_recorder.retention.gc import limpar_arquivos

    pasta = tmp_path / "acervo" / "radio-x" / "2026-08-20"
    pasta.mkdir(parents=True)
    vazio = pasta / "100000.ts.part.quarentena"
    vazio.write_bytes(b"")
    nova, velha = pasta / "100400.ts.part.quarentena", pasta / "100800.ts.part.quarentena"
    nova.write_bytes(b"x")
    velha.write_bytes(b"x")
    oito_dias = (AGORA - timedelta(days=8)).timestamp()
    os.utime(velha, (oito_dias, oito_dias))
    (pasta / "101200.ts").write_bytes(b"gravacao")

    r = limpar_arquivos(tmp_path / "acervo", None, {}, AGORA)
    assert r.quarentena == 2
    assert sorted(p.name for p in pasta.iterdir()) == ["100400.ts.part.quarentena", "101200.ts"]


def test_miniaturas_saem_com_o_dia(tmp_path):
    from lupa_recorder.retention.gc import limpar_arquivos

    thumbs = tmp_path / "sistema" / "thumbs"
    for slug, dia in (("tv-a", "2026-08-22"), ("tv-a", "2026-08-23"), ("tv-a", "2026-08-28"),
                      ("removida", "2026-08-20"), ("removida", "2026-08-21")):
        (thumbs / slug / dia / "sprites").mkdir(parents=True)
        (thumbs / slug / dia / "sprites" / "10.jpg").write_bytes(b"x")
    (thumbs / "tv-a" / "nao-e-dia").mkdir()

    # tv-a: 5 dias → 23/08 ainda tem bloco no prazo (23:56 + 5 d > 28/08 12:00); removida: 7 dias
    r = limpar_arquivos(tmp_path / "acervo", tmp_path / "sistema", {"tv-a": Tier.standard}, AGORA)
    assert r.dias_de_miniaturas == 2
    assert sorted(p.name for p in (thumbs / "tv-a").iterdir()) == ["2026-08-23", "2026-08-28", "nao-e-dia"]
    assert [p.name for p in (thumbs / "removida").iterdir()] == ["2026-08-21"]


def test_eventos_com_mais_de_30_dias_saem(tmp_path):
    from lupa_recorder.catalog.models import Event, registrar_evento
    from lupa_recorder.retention.gc import apagar_eventos_antigos

    conn = _conn(tmp_path)
    registrar_evento(conn, Event(kind="restart", message="velho"))
    registrar_evento(conn, Event(kind="restart", message="novo"))
    conn.execute("UPDATE event SET created_at = '2026-07-01T10:00:00.000Z' WHERE message = 'velho'")
    from datetime import UTC
    assert apagar_eventos_antigos(conn, datetime(2026, 8, 28, 12, tzinfo=UTC)) == 1
    assert [e.message for e in listar_eventos(conn)] == ["novo"]


def test_registro_de_bloco_apagado_sai_depois_de_30_dias(tmp_path):
    """06/12/2026: as linhas `purged` ficavam para sempre no catálogo."""
    from lupa_recorder.retention.gc import apagar_registros_de_blocos_apagados

    conn = _conn(tmp_path)
    for dias, estado in ((40, SegmentState.purged), (40, SegmentState.ready), (10, SegmentState.purged)):
        seg = _seg(tmp_path, f"tv-{dias}-{estado.value}", dias)
        seg.started_at = (AGORA - timedelta(days=dias)).astimezone().isoformat()  # com fuso, como na máquina
        seg.state = estado
        inserir_segmento(conn, seg)
    assert apagar_registros_de_blocos_apagados(conn, AGORA) == 1
    restantes = sorted(s.source_slug for s in listar_segmentos(conn))
    assert restantes == ["tv-10-purged", "tv-40-ready"]  # bloco que existe nunca sai daqui


class TestDiscoDoSistema:
    """0.3.13: antes, `watermark_*_system` não tinha efeito nenhum."""

    def _miniaturas(self, raiz, dias):
        for canal, dia in dias:
            pasta = raiz / "thumbs" / canal / dia
            pasta.mkdir(parents=True)
            (pasta / "a.jpg").write_bytes(b"x")

    def test_apaga_o_dia_mais_antigo_ate_o_limite_baixo(self, tmp_path):
        from lupa_recorder.retention.gc import aliviar_disco_do_sistema

        self._miniaturas(tmp_path, [("tv-a", "2026-12-01"), ("tv-b", "2026-11-30"), ("tv-a", "2026-12-02"),
                                    ("tv-a", "2026-12-04")])
        usos = iter([0.90, 0.80, 0.65])  # cada dia apagado libera espaço

        r = aliviar_disco_do_sistema(tmp_path, 0.85, 0.70, agora=datetime(2026, 12, 4, 10),
                                     medir_uso_pct=lambda p: next(usos))

        assert (r.uso_antes, r.uso_depois, r.dias_de_miniaturas, r.ainda_cheio) == (0.90, 0.65, 2, False)
        restantes = sorted(p.parent.name + "/" + p.name for p in (tmp_path / "thumbs").glob("*/*"))
        assert restantes == ["tv-a/2026-12-02", "tv-a/2026-12-04"]  # os 2 mais antigos saíram

    def test_abaixo_do_limite_nao_faz_nada(self, tmp_path):
        from lupa_recorder.retention.gc import aliviar_disco_do_sistema

        self._miniaturas(tmp_path, [("tv-a", "2026-12-01")])
        assert aliviar_disco_do_sistema(tmp_path, 0.85, 0.70, medir_uso_pct=lambda p: 0.85) is None
        assert (tmp_path / "thumbs/tv-a/2026-12-01").exists()

    def test_nunca_apaga_as_de_hoje_e_avisa_que_continua_cheio(self, tmp_path):
        from lupa_recorder.retention.gc import aliviar_disco_do_sistema

        self._miniaturas(tmp_path, [("tv-a", "2026-12-04")])
        r = aliviar_disco_do_sistema(tmp_path, 0.85, 0.70, agora=datetime(2026, 12, 4, 10),
                                     medir_uso_pct=lambda p: 0.95)
        assert r.dias_de_miniaturas == 0 and r.ainda_cheio
        assert (tmp_path / "thumbs/tv-a/2026-12-04").exists()

    async def test_o_laco_usa_os_limites_e_registra_o_evento(self, tmp_path):
        import asyncio

        from lupa_recorder.retention.gc import executar_loop

        conn = _conn(tmp_path)
        self._miniaturas(tmp_path / "sis", [("tv-a", "2020-01-01")])
        stop = asyncio.Event()

        async def dorme_e_para(segundos):
            stop.set()

        await executar_loop(conn, tmp_path / "data", {}, stop, sleep=dorme_e_para, system_root=tmp_path / "sis",
                            watermark_high_system=0.5, watermark_low_system=0.4,
                            medir_uso_sistema=lambda p: 0.6, medir_uso_pct=lambda p: 0.1)

        mensagens = [m for (m,) in conn.execute("SELECT message FROM event WHERE kind = 'disk_pressure_system'")]
        assert len(mensagens) == 1 and "1 dia(s) de miniaturas apagado(s)" in mensagens[0]
        assert "Continua cheio" in mensagens[0]  # o uso medido não caiu
