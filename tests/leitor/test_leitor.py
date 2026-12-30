"""Lupa Leitor — config, indexador do legado, pedaços do player, descoberta e separação do gravador."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError

from lupa_leitor.config import CanaisConfig, CanalLegado, ConfigLeitor
from lupa_leitor.descoberta import descobrir, links_do_legado
from lupa_leitor.http_leitor import comando_fatia, cortes_do_segmento
from lupa_leitor.indexador import Medida, agrupar_cortes, blocos_prontos, ciclo, reconciliar
from lupa_recorder.catalog.db import conectar
from lupa_recorder.catalog.models import SegmentState, listar_segmentos_do_dia
from lupa_recorder.config import ChannelsConfig
from lupa_recorder.http.playlist import EntradaSegmento, montar_playlist


def _canal(tmp_path, slug="tv-band", kind="tv"):
    return CanalLegado(id=1, slug=slug, kind=kind, pasta=str(tmp_path / "stream" / "{data}" / "Band"))


def _bloco(pasta: Path, nome: str, idade_s: float, tamanho=1000):
    pasta.mkdir(parents=True, exist_ok=True)
    f = pasta / nome
    f.write_bytes(b"x" * tamanho)
    t = time.time() - idade_s
    os.utime(f, (t, t))
    return f


# ── separação gravador × leitor ──────────────────────────────────────────────

def test_leitor_recusa_origem_de_gravacao():
    with pytest.raises(ValidationError, match="só lê pastas do legado"):
        CanalLegado(id=1, slug="x", kind="radio", protocol="hls", pasta="a{data}")


def test_gravador_recusa_pasta_do_legado():
    with pytest.raises(ValidationError):
        ChannelsConfig(sources=[{"id": 1, "slug": "x", "kind": "tv", "protocol": "pasta_legado", "pasta": "a{data}"}])


def test_pasta_precisa_de_data_e_nominal_por_tipo(tmp_path):
    with pytest.raises(ValidationError, match="data"):
        CanalLegado(id=1, slug="x", kind="tv", pasta=r"D:\sem\dia")
    assert _canal(tmp_path).segment_seconds == 240
    assert _canal(tmp_path, "radio-x", "radio").segment_seconds == 600


def test_ids_e_slugs_unicos():
    with pytest.raises(ValidationError, match="duplicados"):
        CanaisConfig(sources=[{"id": 1, "slug": "a", "kind": "tv", "pasta": "x{data}"},
                              {"id": 1, "slug": "b", "kind": "tv", "pasta": "y{data}"}])


def test_carrega_leitor_toml_e_canais(tmp_path):
    (tmp_path / "leitor.toml").write_text(
        '[agent]\nname = "leitor-bov06"\n[security]\nhmac_secret = "segredo-de-teste-123456"\n'
        f'[paths]\nsystem_root = "{(tmp_path / "dados").as_posix()}"\ndata_root = "{(tmp_path / "temp").as_posix()}"\n'
    )
    (tmp_path / "canais.yaml").write_text("sources:\n  - {id: 1, slug: tv-band, kind: tv, pasta: 'D:/x/{data}/Band'}\n")
    cfg = ConfigLeitor.load(tmp_path / "leitor.toml", tmp_path / "canais.yaml")
    assert cfg.agent.agent.name == "leitor-bov06" and cfg.channels.sources[0].slug == "tv-band"
    assert cfg.validate_environment() == [] and (tmp_path / "dados").is_dir()


# ── indexador ────────────────────────────────────────────────────────────────

def test_agrupar_cortes_nos_quadros_chave():
    assert agrupar_cortes([0, 2, 4, 6, 8, 10, 12], 14) == [0.0, 6, 12]
    assert agrupar_cortes([0, 10, 20], 25) == [0.0, 10, 20]  # SPO08: quadro-chave a cada 10 s
    assert agrupar_cortes([], 30) == [0.0]


def test_so_entra_bloco_renomeado_e_parado(tmp_path):
    pasta = tmp_path / "p"
    ok = _bloco(pasta, "14.00.00-14.04.00.mp4", 120)
    _bloco(pasta, "14.04.00-14.08.00.mp4", 5)          # ainda sendo escrito (recente)
    _bloco(pasta, "stream-133-953792.mp4", 300)        # nome do ffmpeg em gravação
    _bloco(pasta, "14.00.00-14.04.00.jpg", 300)        # miniatura do legado
    assert blocos_prontos(pasta, time.time()) == [ok]


def test_ciclo_indexa_com_inicio_pelo_fim_da_escrita_e_reconcilia(tmp_path):
    canal = _canal(tmp_path)
    hoje = date.today().isoformat()
    f = _bloco(Path(canal.pasta_do_dia(hoje)), "14.00.00-14.04.00.mp4", 120)
    conn = conectar(tmp_path / "cat.sqlite3")
    medir = lambda arq, kind: Medida(237.5, [0.0, 6.0, 12.0])  # noqa: E731
    assert ciclo(conn, canal, medir_fn=medir) == 1
    assert ciclo(conn, canal, medir_fn=medir) == 0  # idempotente
    fim = datetime.fromtimestamp(f.stat().st_mtime)
    segs = [s for d in (hoje, (date.today() - timedelta(days=1)).isoformat()) for s in listar_segmentos_do_dia(conn, "tv-band", d)]
    assert len(segs) == 1
    seg = segs[0]
    assert abs((fim - datetime.fromisoformat(seg.started_at)).total_seconds() - 237.5) < 1.1
    assert seg.duration_ms == 237500 and json.loads(seg.fatias) == {"cortes_s": [0.0, 6.0, 12.0]}
    # o legado apagou o bloco: vira purged no catálogo, e o leitor nunca apaga nada
    f.unlink()
    dia_seg = seg.started_at[:10]
    assert reconciliar(conn, "tv-band", dia_seg) == 1
    assert listar_segmentos_do_dia(conn, "tv-band", dia_seg, incluir_purgados=True)[0].state == SegmentState.purged


# ── pedaços do player ────────────────────────────────────────────────────────

def test_cortes_do_segmento_e_playlist_com_url_propria():
    pedacos = cortes_do_segmento(json.dumps({"cortes_s": [0, 6, 12]}), 15.0)
    assert pedacos == [(0.0, 6.0), (6.0, 6.0), (12.0, 3.0)]
    assert cortes_do_segmento(None, 240.0) == [(0.0, 240.0)]
    assert cortes_do_segmento(json.dumps([[0, 0], [100, 2]]), 10.0) == [(0.0, 10.0)]  # formato do gravador: ignora
    inicio = datetime(2026, 12, 1, 14, 0).astimezone()
    m3u8 = montar_playlist(
        [EntradaSegmento(started_at=inicio, url="", duration_ms=15000,
                         pedacos_url=[(t0, d, f"p/{int(t0 * 1000)}.ts") for t0, d in pedacos])],
        dia_corrente=False, segment_seconds=240,
    )
    assert "#EXT-X-BYTERANGE" not in m3u8 and "p/6000.ts" in m3u8 and "#EXT-X-TARGETDURATION:6" in m3u8
    assert m3u8.count("#EXT-X-PROGRAM-DATE-TIME") == 3


def test_comando_do_pedaco_desloca_o_relogio():
    cmd = comando_fatia("ffmpeg", Path("b.mp4"), 120.0, 6.0, Path("o.ts"))
    # 1 ms depois do corte (o quadro-chave arredondado), o mesmo valor no salto e no relógio (+ a base de 10 s)
    assert cmd[cmd.index("-ss") + 1] == "120.001" and cmd[cmd.index("-output_ts_offset") + 1] == "130.001"
    assert cmd.index("-ss") < cmd.index("-i") and "-copyts" not in cmd  # -copyts + -t cortava quase tudo (F0)
    # TV fecha no quadro-chave seguinte; rádio, sem quadro-chave, segue pela duração
    assert cmd[cmd.index("-f") + 1] == "segment" and cmd[cmd.index("-segment_times") + 1] == "5.980"
    radio = comando_fatia("ffmpeg", Path("b.mp3"), 120.0, 6.0, Path("o.ts"))
    assert radio[radio.index("-f") + 1] == "mpegts" and radio[radio.index("-t") + 1] == "6.000"


@pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="precisa do ffmpeg")
def test_pedacos_de_tv_nao_repetem_imagem(tmp_path):
    """0.1.18: com quadros B (SPO08), o fim de um pedaço repetia o começo do seguinte e o player deixava
    a imagem 0,12 a 0,28 s atrás do som."""
    from lupa_leitor.http_leitor import gerar_pedaco

    bloco, chaves, fim = tmp_path / "b.mp4", [0.0, 6.72, 13.4], 20.0
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"testsrc2=s=160x120:r=25:d={fim}", "-f", "lavfi",
                    "-i", f"sine=r=48000:d={fim}", "-c:v", "libx264", "-preset", "veryfast", "-bf", "3", "-x264-params",
                    "b-pyramid=normal:b-adapt=0:keyint=250:scenecut=0", "-force_key_frames",
                    ",".join(map(str, chaves)), "-c:a", "aac", str(bloco)], check=True)

    def horarios(arq, tipo):
        r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", f"{tipo}:0", "-show_entries", "packet=pts_time",
                            "-of", "csv=p=0", str(arq)], capture_output=True, text=True, check=True)
        return sorted(float(x.strip(",")) for x in r.stdout.split())

    imagem, som_anterior = [], None
    for t0, t1 in zip(chaves, [*chaves[1:], fim], strict=True):
        alvo = tmp_path / "c" / f"{round(t0 * 1000)}.ts"
        assert gerar_pedaco(bloco, t0, t1 - t0, alvo) == ""
        imagem += horarios(alvo, "v")
        som = horarios(alvo, "a")
        assert som_anterior is None or som[0] - som_anterior < 0.03  # nenhum buraco no som
        som_anterior = som[-1]
    passos = [b - a for a, b in zip(imagem, imagem[1:], strict=False)]
    assert len(imagem) == 500 and min(passos) > 0.035 and max(passos) < 0.045  # todos, uma vez só, em ordem
    assert not list((tmp_path / "c").glob("*.parcial"))


# ── descoberta ───────────────────────────────────────────────────────────────

LINHA_BOV = ('"Resources\\ffmpeg\\Windows\\ffmpeg.exe"  -i "rtsp://192.168.1.168/6" -vcodec copy -f segment '
             '-segment_time 240 "D:\\Sistema\\ftp\\arquivos\\stream\\2026-12-01\\Band\\stream-%03d-553242.mp4"')
LINHA_SPO = ('"Resources\\ffmpeg\\Windows\\ffmpeg.exe"  -i "https://radio.x/stream?1656" -f segment -segment_time 600 '
             '-vn "D:\\sistema\\ftp\\arquivos\\192.168.0.225\\2026-12-01\\20039\\stream-%03d-818465.mp3"')


def test_links_do_legado_pela_linha_de_comando():
    mapa = links_do_legado([LINHA_BOV, LINHA_SPO, "outra coisa"])
    assert mapa[r"d:\sistema\ftp\arquivos\stream\band"] == "rtsp://192.168.1.168/6"
    assert mapa[r"d:\sistema\ftp\arquivos\192.168.0.225\20039"] == "https://radio.x/stream?1656"


def test_descobrir_canais_nas_pastas_do_legado(tmp_path):
    hoje = date.today()
    raiz = tmp_path / "arquivos"
    _bloco(raiz / "stream" / hoje.isoformat() / "Band", "14.00.00-14.04.00.mp4", 100)
    _bloco(raiz / "stream" / hoje.isoformat() / "Band", "stream-001-1.mp4", 1)
    _bloco(raiz / "192.168.0.225" / hoje.isoformat() / "20039", "14.00.00-14.10.00.mp3", 100)
    (raiz / "stream" / hoje.isoformat() / "Vazio").mkdir()
    achados = descobrir([raiz], hoje=hoje, linhas_ffmpeg=[])
    por_nome = {a.nome: a for a in achados}
    assert set(por_nome) == {"Band", "20039"}
    assert por_nome["Band"].tipo == "tv" and por_nome["20039"].tipo == "radio"
    assert por_nome["Band"].pasta.endswith(str(Path("stream") / "{data}" / "Band"))
    assert por_nome["Band"].blocos_hoje == 1



def test_disco_informado_e_o_das_gravacoes(tmp_path):
    """Achado de campo 02/12/2026 (BOV06): C:\\Sistema\\ftp\\arquivos vazio + D:\\... com as gravações."""
    from lupa_leitor.cli import disco_das_gravacoes

    vazio, cheio = tmp_path / "C" / "arquivos", tmp_path / "D" / "arquivos"
    descobertos = [{"pasta": str(cheio / "stream" / "{data}" / "Band")}, {"pasta": str(cheio / "stream" / "{data}" / "Sbt")}]
    assert disco_das_gravacoes([vazio, cheio], descobertos) == cheio
    assert disco_das_gravacoes([vazio, cheio], []) == vazio
    assert disco_das_gravacoes([], []) is None



def test_hoje_primeiro_mais_novo_primeiro_e_cancelavel(tmp_path):
    """Achado de campo 02/12/2026 (BOV06): o leitor pôs em dia ~2.800 blocos de ontem antes de hoje."""
    from lupa_leitor.indexador import dias_para_olhar

    assert dias_para_olhar(date(2026, 12, 2)) == ["2026-12-02", "2026-12-01"]
    canal = _canal(tmp_path)
    pasta = Path(canal.pasta_do_dia(date.today().isoformat()))
    for i, nome in enumerate(["14.00.00-14.04.00.mp4", "14.04.00-14.08.00.mp4", "14.08.00-14.12.00.mp4"]):
        _bloco(pasta, nome, 400 - i * 100)
    assert [f.name for f in blocos_prontos(pasta, time.time())][0] == "14.08.00-14.12.00.mp4"
    conn = conectar(tmp_path / "cat.sqlite3")
    medidos = []

    def medir(arq, kind):
        medidos.append(arq.name)
        return Medida(240.0, [0.0])

    n = ciclo(conn, canal, medir_fn=medir, cancelado=lambda: len(medidos) >= 1)
    assert n == 1 and medidos == ["14.08.00-14.12.00.mp4"]  # parou no meio do lote


@pytest.mark.skipif(os.name == "nt", reason="time.tzset só existe em Unix")
def test_dia_e_o_da_lupa_mesmo_com_a_maquina_em_outro_fuso(tmp_path, monkeypatch):
    """Achado de campo 02/12/2026: BOV06 em Boa Vista (UTC−4) × Lupa em Brasília (UTC−3). Às 23:30
    da máquina já é 00:30 do dia seguinte na Lupa."""
    from lupa_leitor.http_leitor import chave_do_bloco, segmentos_do_dia_da_lupa
    from lupa_recorder.catalog.models import Segment, inserir_segmento

    monkeypatch.setenv("TZ", "America/Boa_Vista")
    time.tzset()
    try:
        conn = conectar(tmp_path / "cat.sqlite3")
        for inicio in ("2026-12-01T22:30:00", "2026-12-01T23:30:00", "2026-12-02T08:00:00"):
            inserir_segmento(conn, Segment(source_slug="band", path=f"/x/{inicio}.mp4", started_at=inicio, bytes=1, duration_ms=240000))
        dia_01 = [s.started_at for s in segmentos_do_dia_da_lupa(conn, "band", "2026-12-01", -3)]
        dia_02 = [s.started_at for s in segmentos_do_dia_da_lupa(conn, "band", "2026-12-02", -3)]
        assert dia_01 == ["2026-12-01T22:30:00"]  # 23:30 em Brasília
        assert dia_02 == ["2026-12-01T23:30:00", "2026-12-02T08:00:00"]  # 00:30 e 09:00 em Brasília
        assert chave_do_bloco("2026-12-01T23:30:00") == "20261201233000"
    finally:
        monkeypatch.delenv("TZ")
        time.tzset()



def test_vtt_com_os_jpg_do_legado(tmp_path):
    """Rolo de quadros do Estúdio a partir dos .jpg do legado (um por bloco de 4 min)."""
    from lupa_leitor.http_leitor import vtt_do_legado
    from lupa_recorder.catalog.models import Segment

    pasta = tmp_path / "Band"
    pasta.mkdir()
    (pasta / "14.00.00-14.04.00.mp4").write_bytes(b"x")
    (pasta / "14.00.00-14.04.00.jpg").write_bytes(b"jpg")
    (pasta / "14.04.00-14.08.00.mp4").write_bytes(b"x")  # sem .jpg: fica fora do VTT
    # neste teste a "Lupa" está no mesmo fuso da máquina (o caso de fuso diferente está noutro teste)
    lupa = datetime(2026, 12, 2, 14, 0, 7).astimezone().utcoffset().total_seconds() / 3600
    segs = [
        Segment(source_slug="band", path=str(pasta / "14.00.00-14.04.00.mp4"), started_at="2026-12-02T14:00:07", bytes=1, duration_ms=240000),
        Segment(source_slug="band", path=str(pasta / "14.04.00-14.08.00.mp4"), started_at="2026-12-02T14:04:07", bytes=1, duration_ms=240000),
    ]
    vtt = vtt_do_legado(segs, "2026-12-02", int(lupa), "e=1&s=x")
    assert vtt.startswith("WEBVTT")
    assert "14:00:07.000 --> 14:04:07.000" in vtt
    assert "2026-12-02/legado/20261202140007.jpg?e=1&s=x" in vtt
    assert "20261202140407" not in vtt


# ── 0.1.10: arquivo recusado, ffprobe lento e dias antigos ───────────────────

def test_arquivo_ilegivel_nao_e_medido_de_novo_a_cada_volta(tmp_path):
    canal = _canal(tmp_path)
    hoje = date.today().isoformat()
    f = _bloco(Path(canal.pasta_do_dia(hoje)), "14.00.00-14.04.00.mp4", 120)
    conn = conectar(tmp_path / "cat.sqlite3")
    medidos = []

    def medir(arq, kind):
        medidos.append(arq.name)
        return None  # o ffprobe não lê

    recusados = {}
    for _ in range(3):
        assert ciclo(conn, canal, medir_fn=medir, recusados=recusados) == 0
    assert medidos == ["14.00.00-14.04.00.mp4"]  # uma vez só, não a cada volta
    # o arquivo mudou (o legado regravou): tenta de novo
    _bloco(f.parent, f.name, 100, tamanho=2000)
    ciclo(conn, canal, medir_fn=medir, recusados=recusados)
    assert len(medidos) == 2


def test_ffprobe_que_demora_nao_derruba_a_volta(tmp_path):
    import subprocess

    from lupa_leitor.indexador import medir

    def rodar_lento(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd, kw.get("timeout"))

    assert medir(tmp_path / "a.mp4", "tv", ffprobe="ffprobe", rodar=rodar_lento) is None


def test_bloco_com_horario_repetido_fica_de_fora_sem_voltar_a_cada_volta(tmp_path):
    canal = _canal(tmp_path)
    pasta = Path(canal.pasta_do_dia(date.today().isoformat()))
    a = _bloco(pasta, "14.00.00-14.04.00.mp4", 120)
    b = _bloco(pasta, "14.04.00-14.08.00.mp4", 120)
    os.utime(b, (a.stat().st_mtime, a.stat().st_mtime))  # mesmo fim e mesma duração = mesmo início
    conn = conectar(tmp_path / "cat.sqlite3")
    medidos = []

    def medir(arq, kind):
        medidos.append(arq.name)
        return Medida(237.5, [0.0])

    recusados = {}
    assert ciclo(conn, canal, medir_fn=medir, recusados=recusados) == 1
    ciclo(conn, canal, medir_fn=medir, recusados=recusados)
    assert len(medidos) == 2 and len(recusados) == 1


def test_dia_antigo_apagado_pelo_legado_vira_apagado_no_catalogo(tmp_path):
    from lupa_leitor.indexador import IndexadorCanal, dias_antigos
    from lupa_recorder.catalog.models import Segment, inserir_segmento

    canal = _canal(tmp_path)
    conn = conectar(tmp_path / "cat.sqlite3")
    antigo = (date.today() - timedelta(days=5)).isoformat()
    inserir_segmento(conn, Segment(source_slug="tv-band", path=str(tmp_path / "sumiu.mp4"),
                                   started_at=f"{antigo}T10:00:00", bytes=1, duration_ms=240_000))
    conn.commit()
    ontem = (date.today() - timedelta(days=1)).isoformat()
    assert dias_antigos(conn, "tv-band", ontem) == [antigo]
    conn.close()

    indexador = IndexadorCanal(canal, tmp_path / "cat.sqlite3", medir_fn=lambda *a: None)
    indexador._um_ciclo()  # 1ª volta: confere o dia antigo
    conn = conectar(tmp_path / "cat.sqlite3")
    assert listar_segmentos_do_dia(conn, "tv-band", antigo, incluir_purgados=True)[0].state == SegmentState.purged
    assert dias_antigos(conn, "tv-band", ontem) == []


# ── 0.1.11: cache de pedaços ─────────────────────────────────────────────────

def test_mesmo_pedaco_pedido_duas_vezes_ao_mesmo_tempo_e_gerado_uma_vez(tmp_path, monkeypatch):
    import threading

    from lupa_leitor import http_leitor

    monkeypatch.setattr(http_leitor, "localizar", lambda nome: "ffmpeg")
    geracoes = []

    def ffmpeg_lento(cmd, **kw):
        geracoes.append(1)
        time.sleep(0.2)
        Path(cmd[-1].replace("%d", "0")).write_bytes(b"ts")
        Path(cmd[-1].replace("%d", "1")).write_bytes(b"sobra")
        return type("R", (), {"returncode": 0, "stderr": ""})()

    alvo = tmp_path / "cache" / "tv" / "2026-12-04" / "140000" / "0.ts"
    erros = []
    pedidos = [threading.Thread(target=lambda: erros.append(http_leitor.gerar_pedaco(tmp_path / "a.mp4", 0, 6, alvo, rodar=ffmpeg_lento)))
               for _ in range(2)]
    for p in pedidos:
        p.start()
    for p in pedidos:
        p.join()
    assert erros == ["", ""] and len(geracoes) == 1 and alvo.read_bytes() == b"ts"
    assert not list(alvo.parent.glob("*.parcial"))


def test_ffmpeg_que_demora_nao_deixa_resto(tmp_path, monkeypatch):
    import subprocess

    from lupa_leitor import http_leitor

    monkeypatch.setattr(http_leitor, "localizar", lambda nome: "ffmpeg")

    def ffmpeg_travado(cmd, **kw):
        Path(cmd[-1].replace("%d", "0")).write_bytes(b"meio")
        raise subprocess.TimeoutExpired(cmd, 60)

    alvo = tmp_path / "c" / "0.ts"
    assert "60 s" in http_leitor.gerar_pedaco(tmp_path / "a.mp4", 0, 6, alvo, rodar=ffmpeg_travado)
    assert list(alvo.parent.iterdir()) == []


def test_limpeza_do_cache_pula_o_que_nao_sai_e_apaga_parcial_velho(tmp_path, monkeypatch):
    from lupa_leitor import http_leitor

    agora = time.time()
    pasta = tmp_path / "cache"
    preso = _bloco(pasta / "a", "1.ts", 300, tamanho=100)  # o mais antigo, mas em uso
    velho = _bloco(pasta / "a", "2.ts", 200, tamanho=100)
    novo = _bloco(pasta / "a", "3.ts", 100, tamanho=100)
    parcial_velho = _bloco(pasta / "a", "4.123.parcial", 3600, tamanho=10)
    parcial_novo = _bloco(pasta / "a", "5.123.parcial", 10, tamanho=10)
    original = Path.unlink

    def unlink(self, missing_ok=False):
        if self == preso:
            raise PermissionError("em uso (Windows)")
        return original(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", unlink)
    http_leitor.limpar_cache(pasta, teto=250, agora_ts=agora)  # não pode estourar; o preso é pulado
    assert preso.exists() and not velho.exists() and novo.exists()
    assert not parcial_velho.exists() and parcial_novo.exists()


@pytest.mark.parametrize("slug", ["rádio-x", "tv-são-paulo"])
def test_nome_do_canal_com_acento_e_recusado(slug):
    """0.1.15: a mesma regra do gravador; com acento o canal não tocava no Estúdio."""
    with pytest.raises(ValidationError, match="slug"):
        CanalLegado(id=1, slug=slug, kind="radio", pasta="a{data}")
