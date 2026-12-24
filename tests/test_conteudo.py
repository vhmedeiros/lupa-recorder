"""Defeitos no conteúdo (0.3.9): silêncio, imagem preta e congelada, e os avisos do ffmpeg."""

from __future__ import annotations

import asyncio
import json

from test_supervisor import LauncherFalso, ProcessoFalso, RelogioFalso, _supervisor

from lupa_recorder.capture import conteudo
from lupa_recorder.capture.segments import pasta_do_dia
from lupa_recorder.catalog.db import conectar
from lupa_recorder.catalog.models import Segment, inserir_segmento, marcar_conteudo
from lupa_recorder.sync import saude

# Trechos reais da saída do ffmpeg 5.1 (Docker Debian 12, 04/12/2026).
SAIDA_SOM = "[silencedetect @ 0x1] silence_start: 3.2\n[silencedetect @ 0x1] silence_end: 15.4 | silence_duration: 12.2\n"
SAIDA_IMAGEM = (
    "[blackdetect @ 0x2] black_start:0 black_end:238.5 black_duration:238.5\n"
    "[freezedetect @ 0x3] lavfi.freezedetect.freeze_start: 20\n"
    "[freezedetect @ 0x3] lavfi.freezedetect.freeze_duration: 32\n"
    "[freezedetect @ 0x3] lavfi.freezedetect.freeze_end: 52\n"
    "[freezedetect @ 0x3] lavfi.freezedetect.freeze_start: 200\n"  # congelado até o fim do bloco
)


def test_le_a_saida_dos_detectores():
    assert conteudo.segundos_mudo(SAIDA_SOM) == 12.2
    assert conteudo.segundos_preto(SAIDA_IMAGEM) == 238.5
    assert conteudo.segundos_congelado(SAIDA_IMAGEM, 240) == 32 + 40
    assert conteudo.segundos_mudo("") == 0


def _blocos(*medidas):
    """Do mais novo para o mais antigo, um bloco de 4 min a cada item."""
    return [(f"2026-12-04T10:{56 - 4 * i:02d}:00", 240_000, json.dumps(m)) for i, m in enumerate(medidas)]


MUDO = {"mudo": 240, "preto": None, "parado": None}
BOM = {"mudo": 0, "preto": None, "parado": None}
PRETO = {"mudo": 240, "preto": 238, "parado": 240}


def test_defeito_so_com_3_blocos_seguidos_ate_o_mais_novo():
    d = saude.defeitos_do_canal(_blocos(MUDO, MUDO, MUDO, MUDO, BOM))
    assert [(x["tipo"], x["blocos"]) for x in d] == [("mudo", 4)]
    assert d[0]["desde"].startswith("2026-12-04T10:44:00")  # o mais antigo da sequência, com fuso
    assert saude.defeitos_do_canal(_blocos(MUDO, MUDO, BOM, MUDO)) == []  # só 2 seguidos
    assert saude.defeitos_do_canal(_blocos(BOM, MUDO, MUDO, MUDO)) == []  # já voltou
    pausa = {"mudo": 12, "preto": None, "parado": None}  # tve-cultura, 04/12: pausa normal
    assert saude.defeitos_do_canal(_blocos(pausa, pausa, pausa)) == []


def test_preto_tambem_e_parado_mas_so_preto_vai():
    tipos = [x["tipo"] for x in saude.defeitos_do_canal(_blocos(PRETO, PRETO, PRETO))]
    assert tipos == ["mudo", "preto"]


def test_bloco_ilegivel_e_ignorado():
    blocos = _blocos(MUDO, MUDO, MUDO) + [("2026-12-04T10:40:00", 240_000, "{quebrado")]
    assert len(saude.defeitos_do_canal(blocos)) == 1


def test_defeitos_do_catalogo(tmp_path):
    conn = conectar(tmp_path / "c.sqlite3")
    for slug, medida in [("tv-band", PRETO), ("radio-x", BOM)]:
        for i in range(3):
            ini = f"2026-12-04T10:{4 * i:02d}:00"
            inserir_segmento(conn, Segment(slug, f"/a/{slug}{i}.ts", ini, 9, duration_ms=240_000))
            marcar_conteudo(conn, slug, ini, json.dumps(medida))
    inserir_segmento(conn, Segment("tv-band", "/a/novo.ts", "2026-12-04T10:12:00", 9, duration_ms=240_000))
    # o bloco mais novo ainda não foi analisado: não esconde o defeito
    assert [x["tipo"] for x in saude.defeitos(conn)["tv-band"]] == ["mudo", "preto"]
    assert "radio-x" not in saude.defeitos(conn)


async def test_coletor_junta_defeitos_e_avisos(tmp_path):
    conn = conectar(tmp_path / "c.sqlite3")
    for i in range(3):
        ini = f"2026-12-04T10:{4 * i:02d}:00"
        inserir_segmento(conn, Segment("radio-x", f"/a/{i}.ts", ini, 9, duration_ms=240_000))
        marcar_conteudo(conn, "radio-x", ini, json.dumps(MUDO))
    aviso = {"em": "2026-12-04T10:00:00-03:00", "texto": "Non-monotonous DTS"}
    coletor = saude.ColetorDeSaude(tmp_path, tmp_path, None, avisos=lambda: {"tv-y": aviso},
                                   rodando_desde=lambda: {"tv-y": "2026-12-24T13:27:46-03:00"})
    fontes = (await coletor.coletar(conn))["fontes"]
    assert fontes["radio-x"]["defeitos"][0]["tipo"] == "mudo"
    assert fontes["tv-y"]["ultimo_aviso"] == aviso
    assert fontes["tv-y"]["reinicios_24h"] == 0
    assert fontes["tv-y"]["rodando_desde"] == "2026-12-24T13:27:46-03:00"
    assert "rodando_desde" not in fontes["radio-x"]


def test_janela_de_imagem_parada_acompanha_os_quadros_chave():
    # 24/12/2026: Band pelo site, um quadro-chave a cada 10 s; com janela de 10 s todo intervalo
    # parecia congelado (no bloco real: d=10 → 23 congelamentos; d=21 → nenhum)
    assert "freezedetect=n=0.003:d=10" in conteudo.filtro_imagem(None)
    assert "freezedetect=n=0.003:d=10" in conteudo.filtro_imagem(1.6)  # Globo
    assert "freezedetect=n=0.003:d=25" in conteudo.filtro_imagem(10.0)  # Band
    assert "blackdetect=d=10" in conteudo.filtro_imagem(10.0)  # preto não muda


def test_intervalo_entre_chaves_pelos_pacotes(monkeypatch, tmp_path):
    class Saida:
        stdout = "K__\n___\n___\nK__\n___\nK_D\n"  # 3 quadros-chave

    monkeypatch.setattr(conteudo, "localizar", lambda nome: "/usr/bin/ffprobe")
    monkeypatch.setattr(conteudo.subprocess, "run", lambda *a, **k: Saida())
    assert conteudo.intervalo_entre_chaves(tmp_path / "x.ts", 30.0) == 10.0
    Saida.stdout = "___\n"
    assert conteudo.intervalo_entre_chaves(tmp_path / "x.ts", 30.0) is None


async def test_avisos_do_ffmpeg_sem_link_e_lidos_ate_o_fim():
    sup = _supervisor()
    stream = asyncio.StreamReader(limit=1024)
    stream.feed_data(b"[hls @ 0x1] Opening 'https://cdn.x.com/a/b.ts?token=SEGREDO' for reading\n")
    stream.feed_data(b"x" * 5000 + b"\n")  # linha maior que o limite: não pode parar a leitura
    stream.feed_data(b"[aac @ 0x2] Queue input is backward in time\n\n")
    stream.feed_eof()
    await asyncio.wait_for(sup._ler_avisos(stream), timeout=2)
    assert sup.ultimo_aviso["texto"] == "[aac @ 0x2] Queue input is backward in time"
    assert stream.at_eof()


async def test_bloco_novo_e_analisado_e_guardado(tmp_path):
    conn = conectar(tmp_path / "s" / "c.sqlite3")
    pasta = pasta_do_dia(tmp_path / "data", "radio-teste", None)
    pasta.mkdir(parents=True)
    (pasta / "170000.ts.part").write_bytes(b"x" * 1000)
    await asyncio.sleep(0.01)
    (pasta / "170400.ts.part").write_bytes(b"y")
    relogio, stop = RelogioFalso(), asyncio.Event()

    async def uma_volta(segundos):
        relogio.agora_valor += segundos
        stop.set()
        await asyncio.sleep(0)

    sup = _supervisor(data_root=tmp_path / "data", launcher=LauncherFalso(ProcessoFalso), agora=relogio.agora,
                      sleep=uma_volta, catalog_conn=conn, watchdog_timeout_s=999999)
    sup.medir_duracao_ms = lambda _c: 240_000
    chamadas = []
    sup.analisar_conteudo = lambda arq, dur, tem_video: chamadas.append((dur, tem_video)) or json.dumps(MUDO)
    await sup._ciclo(stop)
    await asyncio.gather(*sup._tarefas_background)
    assert chamadas == [(240.0, False)]  # rádio: só o som
    linha = conn.execute("SELECT conteudo FROM segment").fetchone()
    assert json.loads(linha[0]) == MUDO


async def test_processo_que_escreve_avisos_sem_parar_nunca_trava():
    """Pipe que ninguém esvazia enche (64 KB) e trava quem escreve. Aqui são ~10 MB de avisos."""
    import sys

    from lupa_recorder.capture.supervisor import AsyncioSubprocessLauncher

    sup = _supervisor()
    codigo = "import sys\nfor i in range(200000): sys.stderr.write(f'aviso {i}: Non-monotonous DTS\\n')"
    processo = await AsyncioSubprocessLauncher().iniciar([sys.executable, "-c", codigo])
    leitor = asyncio.ensure_future(sup._ler_avisos(processo.stderr))
    assert await asyncio.wait_for(processo.wait(), timeout=20) == 0
    await sup._encerrar_leitor(leitor)
    assert sup.ultimo_aviso["texto"] == "aviso 199999: Non-monotonous DTS"
