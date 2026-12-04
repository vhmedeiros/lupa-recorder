import sqlite3
from datetime import datetime
from types import SimpleNamespace

from lupa_recorder import cli
from lupa_recorder.catalog.consertar import achar_errados, consertar, copiar_catalogo
from lupa_recorder.catalog.db import conectar
from lupa_recorder.catalog.models import Segment, SegmentState, inserir_segmento, listar_segmentos

AGORA = datetime(2026, 12, 4, 12, 0)


def _bloco(conn, tmp_path, hora, *, conteudo=b"x" * 10, bytes_=0, **kw):
    arquivo = tmp_path / f"{hora.replace(':', '')}.ts"
    if conteudo is not None:
        arquivo.write_bytes(conteudo)
    inserir_segmento(conn, Segment("tv-a", str(arquivo), f"2026-12-04T{hora}", bytes_, **kw))
    return arquivo


def test_acha_so_o_que_esta_errado(tmp_path):
    conn = conectar(tmp_path / "c.sqlite3")
    _bloco(conn, tmp_path, "10:00:00")  # errado
    _bloco(conn, tmp_path, "10:04:00", bytes_=10)  # certo
    _bloco(conn, tmp_path, "10:08:00", conteudo=b"", bytes_=5)  # arquivo vazio
    _bloco(conn, tmp_path, "10:12:00", conteudo=None)  # arquivo ausente
    _bloco(conn, tmp_path, "10:16:00", state=SegmentState.purged)
    _bloco(conn, tmp_path, "11:56:00")  # recente demais
    assert [(s.started_at[-8:], n) for s, n in achar_errados(conn, AGORA)] == [("10:00:00", 10)]


def test_conserta_o_registro_e_nao_o_arquivo(tmp_path):
    conn = conectar(tmp_path / "c.sqlite3")
    arquivo = _bloco(conn, tmp_path, "10:00:00", fatias="[[0,0.0]]")
    r = consertar(conn, achar_errados(conn, AGORA), {"tv-a"}, medir=lambda _p: 240_000,
                  indexar=lambda _p, tem_video: "[[0,0.0],[188,6.0]]" if tem_video else None)
    seg = listar_segmentos(conn)[0]
    assert (r.consertados, r.sem_medida) == (1, 0)
    assert (seg.bytes, seg.duration_ms, seg.fatias) == (10, 240_000, "[[0,0.0],[188,6.0]]")
    assert arquivo.read_bytes() == b"x" * 10
    assert achar_errados(conn, AGORA) == []  # rodar de novo não faz nada


def test_sem_medida_mantem_o_registro(tmp_path):
    conn = conectar(tmp_path / "c.sqlite3")
    _bloco(conn, tmp_path, "10:00:00")
    r = consertar(conn, achar_errados(conn, AGORA), set(), medir=lambda _p: None)
    assert (r.consertados, r.sem_medida) == (0, 1) and listar_segmentos(conn)[0].bytes == 0


def test_bloco_apagado_no_meio_nao_muda(tmp_path):
    conn = conectar(tmp_path / "c.sqlite3")
    _bloco(conn, tmp_path, "10:00:00")
    errados = achar_errados(conn, AGORA)
    conn.execute("UPDATE segment SET state = 'purged'")
    assert consertar(conn, errados, set(), medir=lambda _p: 1, indexar=lambda *a, **k: None).consertados == 0


def test_copia_do_catalogo(tmp_path):
    conn = conectar(tmp_path / "c.sqlite3")
    _bloco(conn, tmp_path, "10:00:00")
    copiar_catalogo(conn, tmp_path / "copia.sqlite3")
    assert sqlite3.connect(tmp_path / "copia.sqlite3").execute("select count(*) from segment").fetchone() == (1,)


def test_comando_so_grava_com_aplicar(tmp_path, monkeypatch, capsys):
    conn = conectar(tmp_path / "catalog.sqlite3")
    _bloco(conn, tmp_path, "10:00:00")
    inserir_segmento(conn, Segment("removido", str(tmp_path / "100000.ts"), "2026-12-04T10:00:00", 0))
    cfg = SimpleNamespace(
        agent=SimpleNamespace(paths=SimpleNamespace(system_root=tmp_path)),
        channels=SimpleNamespace(sources=[SimpleNamespace(slug="tv-a", kind="tv")]),
    )
    monkeypatch.setattr(cli, "_carregar_config_ou_falhar", lambda _a: cfg)
    monkeypatch.setattr(cli, "achar_errados", lambda c: achar_errados(c, AGORA))
    monkeypatch.setattr(
        cli, "consertar",
        lambda c, e, tv: consertar(c, e, tv, medir=lambda _p: 240_000, indexar=lambda *a, **k: None),
    )

    assert cli.main(["consertar-catalogo"]) == 0
    assert "1 registro(s) errado(s)" in capsys.readouterr().out
    assert {s.bytes for s in listar_segmentos(conn)} == {0}
    assert not list(tmp_path.glob("catalog-antes*"))

    assert cli.main(["consertar-catalogo", "--aplicar"]) == 0
    assert "1 consertado(s)" in capsys.readouterr().out
    assert {s.source_slug: s.bytes for s in listar_segmentos(conn)} == {"tv-a": 10, "removido": 0}
    assert len(list(tmp_path.glob("catalog-antes*"))) == 1
