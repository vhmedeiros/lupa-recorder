import sqlite3

import pytest

from lupa_recorder.catalog.db import conectar
from lupa_recorder.catalog.models import (
    Event,
    OutboxEntry,
    Segment,
    SegmentState,
    enfileirar_outbox,
    inserir_segmento,
    listar_eventos,
    listar_segmentos,
    marcar_estado,
    registrar_evento,
)


@pytest.fixture
def conn(tmp_path):
    conexao = conectar(tmp_path / "catalogo.sqlite3")
    yield conexao
    conexao.close()


def test_conectar_cria_arquivo_e_wal(tmp_path):
    caminho = tmp_path / "sub" / "catalogo.sqlite3"
    conexao = conectar(caminho)

    assert caminho.exists()
    modo = conexao.execute("PRAGMA journal_mode").fetchone()[0]
    assert modo == "wal"
    conexao.close()


def test_conectar_e_idempotente(tmp_path):
    caminho = tmp_path / "catalogo.sqlite3"
    conectar(caminho).close()
    conexao2 = conectar(caminho)  # não pode levantar "table already exists"
    conexao2.close()


def test_migracao_adiciona_coluna_em_banco_pre_existente(tmp_path):
    # achado ao vivo (2026-08-28): um catálogo criado antes da migração 2 (hold_until)
    # nunca ganhava a coluna, porque CREATE TABLE IF NOT EXISTS não altera tabela que já
    # existe. Simula exatamente esse banco "antigo" (só migração 1 aplicada) e confirma
    # que conectar() de novo aplica a 2 sem perder dado nenhum.
    from lupa_recorder.catalog.db import MIGRACOES

    caminho = tmp_path / "catalogo.sqlite3"
    banco_antigo = sqlite3.connect(caminho)
    banco_antigo.executescript(MIGRACOES[0])
    banco_antigo.execute("PRAGMA user_version = 1")
    banco_antigo.execute(
        "INSERT INTO segment (source_slug, path, started_at, bytes, state) "
        "VALUES ('radio-x', '/x.ts', '2026-08-28T10:00:00', 1000, 'ready')"
    )
    banco_antigo.commit()
    banco_antigo.close()

    conexao = conectar(caminho)

    colunas = [linha[1] for linha in conexao.execute("PRAGMA table_info(segment)").fetchall()]
    assert "hold_until" in colunas
    linha = conexao.execute("SELECT * FROM segment WHERE source_slug = 'radio-x'").fetchone()
    assert linha["bytes"] == 1000  # o dado que já existia não se perdeu
    assert linha["hold_until"] is None
    conexao.close()


class TestSegment:
    def test_insere_e_lista(self, conn):
        seg = Segment(
            source_slug="tv-cultura",
            path="/data/tv-cultura/2026-08-28/170000.ts",
            started_at="2026-08-28T17:00:00",
            bytes=27_000_000,
            duration_ms=240_000,
        )
        id_inserido = inserir_segmento(conn, seg)

        segmentos = listar_segmentos(conn, source_slug="tv-cultura")

        assert len(segmentos) == 1
        assert segmentos[0].id == id_inserido
        assert segmentos[0].state == SegmentState.ready
        assert segmentos[0].bytes == 27_000_000

    def test_insercao_duplicada_e_idempotente(self, conn):
        seg = Segment(
            source_slug="radio-x",
            path="/data/radio-x/2026-08-28/170000.ts",
            started_at="2026-08-28T17:00:00",
            bytes=1000,
        )
        id1 = inserir_segmento(conn, seg)
        id2 = inserir_segmento(conn, seg)  # mesmo (source_slug, started_at) — não duplica

        assert id1 == id2
        assert len(listar_segmentos(conn, source_slug="radio-x")) == 1

    def test_marcar_estado(self, conn):
        seg = Segment(
            source_slug="radio-x",
            path="/data/radio-x/2026-08-28/170000.ts",
            started_at="2026-08-28T17:00:00",
            bytes=1000,
        )
        inserir_segmento(conn, seg)

        marcar_estado(conn, "radio-x", "2026-08-28T17:00:00", SegmentState.partial)

        segmentos = listar_segmentos(conn, source_slug="radio-x")
        assert segmentos[0].state == SegmentState.partial

    def test_filtra_por_estado(self, conn):
        for i, estado in enumerate([SegmentState.ready, SegmentState.partial, SegmentState.ready]):
            seg = Segment(
                source_slug="radio-x",
                path=f"/data/radio-x/2026-08-28/{i}.ts",
                started_at=f"2026-08-28T17:0{i}:00",
                bytes=1000,
                state=estado,
            )
            inserir_segmento(conn, seg)

        prontos = listar_segmentos(conn, source_slug="radio-x", estado=SegmentState.ready)

        assert len(prontos) == 2

    def test_started_at_precisa_ser_unico_por_fonte_mas_nao_entre_fontes(self, conn):
        inserir_segmento(
            conn,
            Segment(source_slug="a", path="/a.ts", started_at="2026-08-28T17:00:00", bytes=1),
        )
        inserir_segmento(
            conn,
            Segment(source_slug="b", path="/b.ts", started_at="2026-08-28T17:00:00", bytes=1),
        )

        assert len(listar_segmentos(conn)) == 2

    def test_state_invalido_e_rejeitado_pelo_banco(self, conn):
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO segment (source_slug, path, started_at, bytes, state) "
                "VALUES ('x', '/x.ts', 'agora', 1, 'estado-invalido')"
            )


class TestEvent:
    def test_registra_e_lista(self, conn):
        registrar_evento(conn, Event(source_slug="tv-cultura", kind="restart", message="processo morreu"))
        registrar_evento(conn, Event(source_slug="radio-x", kind="flapping", message="6+ restarts/h"))

        todos = listar_eventos(conn)
        so_tv_cultura = listar_eventos(conn, source_slug="tv-cultura")

        assert len(todos) == 2
        assert len(so_tv_cultura) == 1
        assert so_tv_cultura[0].kind == "restart"

    def test_limite_de_linhas(self, conn):
        for i in range(5):
            registrar_evento(conn, Event(kind="x", message=str(i)))

        assert len(listar_eventos(conn, limite=3)) == 3


class TestOutbox:
    def test_enfileira_sem_erro(self, conn):
        id_ = enfileirar_outbox(conn, OutboxEntry(kind="segment", payload={"path": "/x.ts"}))

        assert id_ is not None
        linha = conn.execute("SELECT kind, payload FROM outbox WHERE id = ?", (id_,)).fetchone()
        assert linha["kind"] == "segment"
        assert '"path"' in linha["payload"]


def test_migracao_3_remove_tabela_day(tmp_path):
    """Achado de campo 01/12/2026: `day` existia no schema 1 mas nunca era escrita."""
    conn = conectar(tmp_path / "c.sqlite3")
    tabelas = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "day" not in tabelas
    assert {"segment", "event", "outbox"} <= tabelas
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 3
    conn.close()
