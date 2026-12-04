"""Saúde do gravador no heartbeat (0.3.8) — a tela Gravadores da Lupa."""

from __future__ import annotations

from datetime import UTC, datetime

from lupa_recorder.catalog.db import conectar
from lupa_recorder.catalog.models import (
    Event,
    Segment,
    SegmentState,
    inserir_segmento,
    registrar_evento,
)
from lupa_recorder.sync import saude
from lupa_recorder.sync.saude import (
    ColetorDeSaude,
    MedidorCpu,
    do_catalogo,
    medir_arquivos,
    memoria,
    sem_links,
)

AGORA = datetime(2026, 12, 4, 12, 0, tzinfo=UTC)


def test_erro_vai_sem_link():
    texto = "HTTP error 403 Forbidden: https://cdn.x.com/live/a.m3u8?token=SEGREDO&exp=1 e rtsp://u:s@10.0.0.5:554/s"
    limpo = sem_links(texto)
    assert "SEGREDO" not in limpo and "/live" not in limpo
    assert "rtsp://10.0.0.5:554/…" in limpo and "u:s" not in limpo  # usuário e senha do link, nunca
    assert limpo.startswith("HTTP error 403 Forbidden: https://cdn.x.com/…")
    assert len(sem_links("x" * 1000)) == saude.TAMANHO_MAXIMO_ERRO


def test_cpu_entre_duas_medidas(tmp_path):
    stat = tmp_path / "stat"
    medidor = MedidorCpu(stat)
    stat.write_text("cpu  100 0 100 700 100 0 0 0 0 0\ncpu0 1 2 3\n")
    assert medidor.medir() is None  # a 1ª só guarda o ponto de partida
    stat.write_text("cpu  200 0 200 1500 100 0 0 0 0 0\n")  # +200 trabalhando, +800 ocioso
    assert medidor.medir() == 20.0
    assert MedidorCpu(tmp_path / "nao-existe").medir() is None


def test_memoria(tmp_path):
    info = tmp_path / "meminfo"
    info.write_text("MemTotal:       1000 kB\nMemFree:  100 kB\nMemAvailable:    250 kB\n")
    assert memoria(info) == (75.0, 1000 * 1024)
    assert memoria(tmp_path / "nao-existe") is None


def test_arquivos_quarentena_e_miniaturas(tmp_path):
    (tmp_path / "acervo/radio-x/2026-12-04").mkdir(parents=True)
    (tmp_path / "acervo/radio-x/2026-12-04/100000.ts.part.quarentena").write_bytes(b"x" * 10)
    (tmp_path / "acervo/radio-x/2026-12-04/100400.ts").write_bytes(b"x" * 99)
    (tmp_path / "sis/thumbs/tv-a/2026-12-04/sprites").mkdir(parents=True)
    (tmp_path / "sis/thumbs/tv-a/2026-12-04/sprites/10.jpg").write_bytes(b"x" * 7)
    (tmp_path / "sis/thumbs/tv-a/2026-12-04/a.vtt").write_bytes(b"x" * 3)
    assert medir_arquivos(tmp_path / "acervo", tmp_path / "sis") == {
        "quarentena": {"n": 1, "bytes": 10}, "miniaturas_bytes": 10,
    }


def test_catalogo_conta_problemas_das_ultimas_24h(tmp_path):
    conn = conectar(tmp_path / "c.sqlite3")
    inserir_segmento(conn, Segment("radio-x", "/a/1.ts", "2026-12-04T10:00:00", 500, state=SegmentState.partial))
    inserir_segmento(conn, Segment("radio-x", "/a/2.ts", "2026-12-04T10:04:00", 900))
    for tipo, msg in [("restart", "parou"), ("restart", "parou"), ("sigkill", "forçado"),
                      ("fonte_indisponivel", "HTTP 403 em https://x.com/a?token=S"), ("restart", "velho")]:
        registrar_evento(conn, Event(source_slug="tv-a", kind=tipo, message=msg))
    registrar_evento(conn, Event(kind="doctor", message="14 ok · 1 aviso(s) · 0 falha(s)"))
    conn.execute("UPDATE event SET created_at = '2026-12-04T11:00:00.000Z'")
    conn.execute("UPDATE event SET created_at = '2026-12-01T11:00:00.000Z' WHERE message = 'velho'")

    r = do_catalogo(conn, tmp_path / "c.sqlite3", AGORA)
    assert r["acervo"]["partial"] == {"n": 1, "bytes": 500}
    assert r["acervo"]["eventos"] == 6 and r["acervo"]["catalogo_bytes"] > 0
    assert r["doctor"] == {"em": "2026-12-04T11:00:00.000Z", "resumo": "14 ok · 1 aviso(s) · 0 falha(s)"}
    tv = r["fontes"]["tv-a"]
    assert (tv["reinicios_24h"], tv["forcados_24h"]) == (2, 1)
    assert tv["ultimo_erro"]["tipo"] == "fonte_indisponivel" and "token" not in tv["ultimo_erro"]["texto"]


async def test_coletor_mede_arquivos_so_de_vez_em_quando(tmp_path, monkeypatch):
    medidas = []
    monkeypatch.setattr(saude, "medir_arquivos", lambda *a: medidas.append(1) or {"miniaturas_bytes": 0})
    agora = [0.0]
    coletor = ColetorDeSaude(tmp_path, tmp_path, None, relogio=lambda: agora[0])
    conn = conectar(tmp_path / "c.sqlite3")
    primeiro = await coletor.coletar(conn)
    agora[0] = 60
    await coletor.coletar(conn)
    agora[0] = 700
    await coletor.coletar(conn)
    assert len(medidas) == 2
    assert set(primeiro) == {"maquina", "acervo", "doctor", "fontes"}
    assert primeiro["maquina"]["ligado_desde"]
