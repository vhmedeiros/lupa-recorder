
"""Corte de clipe pedido no Estúdio (MVP 20/12, A3) — escolha do trecho, comando e fluxo."""

from __future__ import annotations

import asyncio
import errno
import subprocess
import urllib.error
from datetime import datetime
from pathlib import Path

import pytest

from lupa_recorder.catalog.db import conectar
from lupa_recorder.catalog.models import Segment, SegmentState, inserir_segmento, listar_segmentos
from lupa_recorder.config import LupaConfig, SourceConfig
from lupa_recorder.sync import clipes
from lupa_recorder.sync.clipes import (
    AindaGravando,
    ErroCorte,
    comando_corte,
    escolher_trecho,
    extensao,
)


def _seg(hhmm: str, *, estado=SegmentState.ready, dur_ms=240_000, dia="2026-12-01"):
    return Segment(source_slug="tv-band", path=f"/acervo/tv-band/{dia}/{hhmm.replace(':', '')}00.ts",
                   started_at=f"{dia}T{hhmm}:00", bytes=1, state=estado, duration_ms=dur_ms)


def _t(hhmmss: str) -> datetime:
    return datetime.fromisoformat(f"2026-12-01T{hhmmss}").astimezone()  # instante com fuso, como a Lupa manda


SEGS = [_seg("14:00"), _seg("14:04"), _seg("14:08")]


def test_trecho_que_atravessa_dois_segmentos():
    t = escolher_trecho(SEGS, _t("14:03:30"), _t("14:05:00"), nominal_s=240)
    assert [p.name for p in t.arquivos] == ["140000.ts", "140400.ts"]
    assert t.deslocamento_s == 210 and t.duracao_s == 90


def test_buraco_no_meio_recusa():
    segs = [_seg("14:00"), _seg("14:08")]
    with pytest.raises(ErroCorte, match="buraco"):
        escolher_trecho(segs, _t("14:02:00"), _t("14:09:00"), nominal_s=240)


def test_inicio_num_buraco_recusa():
    with pytest.raises(ErroCorte, match="começo"):
        escolher_trecho([_seg("14:08")], _t("14:05:00"), _t("14:09:00"), nominal_s=240)


def test_fim_ainda_sendo_gravado_espera():
    with pytest.raises(AindaGravando):
        escolher_trecho(SEGS, _t("14:10:00"), _t("14:14:00"), nominal_s=240)


def test_trecho_apagado_recusa():
    segs = [_seg("14:00", estado=SegmentState.purged), _seg("14:04")]
    with pytest.raises(ErroCorte, match="apagada"):
        escolher_trecho(segs, _t("14:01:00"), _t("14:05:00"), nominal_s=240)


def test_comando_por_tipo_de_midia():
    t = escolher_trecho(SEGS, _t("14:01:00"), _t("14:02:00"), nominal_s=240)
    tv = comando_corte("ffmpeg", Path("l.txt"), Path("o.mp4"), t, kind="tv", formato_audio="aac")
    assert tv[tv.index("-t") + 1] == "60.000"
    assert "-ss" not in tv  # o começo vai no `inpoint` da lista (com -ss + concat, sobrava o segmento todo)
    assert "copy" in tv and "+faststart" in tv and tv[-2] == "mp4"
    mp3 = comando_corte("ffmpeg", Path("l.txt"), Path("o.mp3"), t, kind="radio", formato_audio="mp3")
    assert mp3[-2] == "mp3" and "0:v:0" not in mp3
    assert (extensao("tv", "aac"), extensao("radio", "mp3"), extensao("radio", "aac")) == ("mp4", "mp3", "m4a")


def test_lista_leva_inpoint_somado_ao_relogio_do_arquivo():
    """Achado de campo 01/12/2026: clipe de 2min43s com 104 MB (levava o segmento inteiro)."""
    t = escolher_trecho(SEGS, _t("14:01:00"), _t("14:05:30"), nominal_s=240)  # cruza a virada
    lista = clipes.conteudo_lista(t, inicio_relogio_s=1.4)
    assert lista == (
        "file '/acervo/tv-band/2026-12-01/140000.ts'\n"
        "inpoint 61.400\n"
        "file '/acervo/tv-band/2026-12-01/140400.ts'\n"
    )
    # trecho começando junto com o segmento: sem inpoint
    t0 = escolher_trecho(SEGS, _t("14:00:00"), _t("14:01:00"), nominal_s=240)
    assert "inpoint" not in clipes.conteudo_lista(t0, 1.4)


PACOTES = "1.467,1.400,K__\n1.500,1.433,___\n3.467,3.400,K__\n5.467,5.400,K__\nN/A,N/A,K__\n"


def test_quadro_chave_anterior_ao_ponto():
    q = clipes.escolher_quadro_chave(PACOTES, 5.0)
    assert (q.dts, q.pts) == (3.4, 3.467) and q.antecipado_s == pytest.approx(1.533)
    assert clipes.escolher_quadro_chave(PACOTES, 3.467).dts == 3.4  # ponto em cima do quadro-chave
    assert clipes.escolher_quadro_chave(PACOTES, 0.5).dts == 1.4  # nenhum antes: o primeiro
    assert clipes.escolher_quadro_chave("", 5.0) is None


def test_lista_e_duracao_usam_o_quadro_chave():
    t = escolher_trecho(SEGS, _t("14:01:00"), _t("14:02:00"), nominal_s=240)
    q = clipes.InicioNoQuadroChave(dts=60.2, pts=60.267, antecipado_s=1.133)
    assert "inpoint 60.200000" in clipes.conteudo_lista(t, 1.4, q)
    cmd = comando_corte("ffmpeg", Path("l"), Path("o"), t, kind="tv", formato_audio="aac", inicio=q)
    # antecipa o começo sem encurtar o fim
    assert float(cmd[cmd.index("-t") + 1]) == pytest.approx(60 + 1.133 + clipes.FOLGA_FIM_S)


def test_mp4_do_leitor_corta_como_antes():
    assert clipes.achar_quadro_chave("ffprobe", Path("bloco.mp4"), 10) is None


def test_alinhar_troca_o_clipe(tmp_path, monkeypatch):
    clipe = tmp_path / "clipe.mp4"
    clipe.write_bytes(b"bruto")
    monkeypatch.setattr(clipes, "medir_inicio_video", lambda *_: 0.3)
    cmds = []

    def rodar(cmd, timeout):
        cmds.append(cmd)
        Path(cmd[-1]).write_bytes(b"alinhado")

    clipes._alinhar("ffmpeg", "ffprobe", clipe, rodar, 60)
    assert clipe.read_bytes() == b"alinhado" and "copy" in cmds[0]
    assert "noise=drop=lt(pts*tb\\,0.289300)" in cmds[0]


@pytest.mark.parametrize("medida", [None, 0.0, 0.3])
def test_alinhar_com_falha_mantem_o_clipe(tmp_path, monkeypatch, medida):
    clipe = tmp_path / "clipe.mp4"
    clipe.write_bytes(b"bruto")
    monkeypatch.setattr(clipes, "medir_inicio_video", lambda *_: medida)

    def rodar(cmd, timeout):
        raise ErroCorte("falhou")

    clipes._alinhar("ffmpeg", "ffprobe", clipe, rodar, 60)
    assert clipe.read_bytes() == b"bruto"


def test_cortar_e_enviar_sobe_clipe_e_capa(tmp_path, monkeypatch):
    monkeypatch.setattr(clipes, "localizar", lambda nome: f"/usr/bin/{nome}")
    monkeypatch.setattr(clipes, "inicio_do_relogio", lambda _f, _a: 1.4)
    monkeypatch.setattr(clipes, "achar_quadro_chave", lambda *_: None)
    monkeypatch.setattr(clipes, "obter_duracao_ms_via_ffprobe", lambda _p: 60_000)
    fonte = SourceConfig(id=1, slug="tv-band", kind="tv", protocol="hls", url="http://x")
    t = escolher_trecho(SEGS, _t("14:01:00"), _t("14:02:00"), nominal_s=240)

    def rodar(cmd, timeout):
        Path(cmd[-1]).write_bytes(b"x" * 10)  # finge que o ffmpeg gerou o arquivo

    enviados, pedidos = [], []

    def presign(ext, com_capa):
        pedidos.append((ext, com_capa))
        return {"video": {"url": "https://r2/v", "key": "recordings/clips/2026/12/7.mp4", "content_type": "video/mp4"},
                "capa": {"url": "https://r2/c", "key": "recordings/clips/2026/12/7-capa.jpg", "content_type": "image/jpeg"}}

    resultado = clipes.cortar_e_enviar({"id": 7}, fonte, t, tmp_path, presign, rodar=rodar,
                                       enviar=lambda url, caminho, ct: enviados.append((url, caminho.name, ct)))
    assert pedidos == [("mp4", True)]
    assert enviados == [("https://r2/v", "clipe.mp4", "video/mp4"), ("https://r2/c", "capa.jpg", "image/jpeg")]
    assert resultado == {"video_key": "recordings/clips/2026/12/7.mp4", "capa_key": "recordings/clips/2026/12/7-capa.jpg",
                         "bytes": 10, "duracao_ms": 60_000}
    assert (tmp_path / "lista.txt").read_text() == "file '/acervo/tv-band/2026-12-01/140000.ts'\ninpoint 61.400\n"


def _cfg(ambiente):
    cfg, data_root, system_root = ambiente
    cfg.agent.lupa = LupaConfig(url="https://lupa", recorder_key="lrk_" + "x" * 40)
    cfg.channels.sources.append(SourceConfig(id=9, slug="tv-band", kind="tv", protocol="hls", url="http://x"))
    return cfg, conectar(system_root / "c.sqlite3")


async def test_processar_job_conclui_e_protege_segmentos(ambiente):
    cfg, conn = _cfg(ambiente)
    for seg in SEGS:
        inserir_segmento(conn, seg)
    chamadas = []

    def http(url, chave, metodo, caminho, corpo=None):
        chamadas.append((metodo, caminho, corpo))
        return 200, {}

    job = {"id": 7, "fonte": "tv-band", "inicio": _t("14:01:00").isoformat(), "fim": _t("14:05:00").isoformat()}
    await clipes.processar_job(cfg, conn, job, http=http, cortar=lambda *a: {"video_key": "k", "bytes": 1})
    assert chamadas[-1] == ("POST", "/7/result", {"video_key": "k", "bytes": 1})
    protegidos = [s.hold_until for s in listar_segmentos(conn) if s.hold_until]
    assert len(protegidos) == 2  # os dois segmentos do trecho, contra o GC durante o corte
    conn.close()


async def test_corte_demorado_renova_o_prazo_na_lupa(ambiente):
    """0.3.14: sem isto, um corte de mais de 15 min voltava para a fila na Lupa."""
    import time

    cfg, conn = _cfg(ambiente)
    for seg in SEGS:
        inserir_segmento(conn, seg)
    chamadas = []

    def http(url, chave, metodo, caminho, corpo=None):
        chamadas.append(caminho)
        return 200, {}

    def corte_demorado(*a):
        time.sleep(0.3)
        return {"video_key": "k", "bytes": 1}

    job = {"id": 7, "fonte": "tv-band", "inicio": _t("14:01:00").isoformat(), "fim": _t("14:05:00").isoformat()}
    await clipes.processar_job(cfg, conn, job, http=http, cortar=corte_demorado, renovar_a_cada_s=0.05)
    renovacoes = chamadas.count("/7/renovar")
    assert renovacoes >= 3 and chamadas[-1] == "/7/result"
    await asyncio.sleep(0.15)
    assert chamadas.count("/7/renovar") == renovacoes  # parou junto com o corte
    conn.close()


async def test_lupa_antiga_sem_a_rota_para_de_renovar(ambiente):
    import time

    cfg, conn = _cfg(ambiente)
    for seg in SEGS:
        inserir_segmento(conn, seg)
    chamadas = []

    def http(url, chave, metodo, caminho, corpo=None):
        chamadas.append(caminho)
        return (404 if caminho.endswith("/renovar") else 200), {}

    def corte_demorado(*a):
        time.sleep(0.3)
        return {"video_key": "k", "bytes": 1}

    job = {"id": 7, "fonte": "tv-band", "inicio": _t("14:01:00").isoformat(), "fim": _t("14:05:00").isoformat()}
    await clipes.processar_job(cfg, conn, job, http=http, cortar=corte_demorado, renovar_a_cada_s=0.05)
    assert chamadas.count("/7/renovar") == 1 and chamadas[-1] == "/7/result"
    conn.close()


async def test_processar_job_explica_a_falha(ambiente):
    cfg, conn = _cfg(ambiente)
    chamadas = []

    def http(url, chave, metodo, caminho, corpo=None):
        chamadas.append((caminho, corpo))
        return 200, {}

    async def sem_espera(_s):
        pass

    job = {"id": 8, "fonte": "nao-existe", "inicio": _t("14:01:00").isoformat(), "fim": _t("14:02:00").isoformat()}
    await clipes.processar_job(cfg, conn, job, http=http)
    assert chamadas[-1][0] == "/8/fail" and chamadas[-1][1]["erro"] == clipes.MSG_CANAL_REMOVIDO

    inserir_segmento(conn, _seg("14:00"))
    job = {"id": 9, "fonte": "tv-band", "inicio": _t("14:03:00").isoformat(), "fim": _t("14:06:00").isoformat()}
    await clipes.processar_job(cfg, conn, job, http=http, sleep=sem_espera, espera_max_s=30)
    assert chamadas[-1][0] == "/9/fail" and "ainda não foi gravado" in chamadas[-1][1]["erro"]
    conn.close()


async def test_laco_sem_secao_lupa_nao_faz_nada(ambiente):
    cfg, *_ = ambiente
    await asyncio.wait_for(clipes.executar_loop(cfg, None, asyncio.Event()), timeout=2)



async def test_destino_vm1_completa_a_url_relativa_com_a_da_lupa(ambiente):
    cfg, conn = _cfg(ambiente)
    for seg in SEGS:
        inserir_segmento(conn, seg)

    def http(url, chave, metodo, caminho, corpo=None):
        if caminho.endswith("/presign"):
            return 200, {"video": {"url": "/api/recorders/clipes-upload/tok", "key": "clipes-vm/x.mp4", "content_type": "video/mp4"}}
        return 200, {}

    vistos = {}

    def cortar(job, fonte, trecho, pasta, presign):
        vistos.update(presign("mp4", False))
        return {"video_key": "clipes-vm/x.mp4", "bytes": 1}

    job = {"id": 3, "fonte": "tv-band", "inicio": _t("14:01:00").isoformat(), "fim": _t("14:02:00").isoformat()}
    await clipes.processar_job(cfg, conn, job, http=http, cortar=cortar)
    assert vistos["video"]["url"] == "https://lupa/api/recorders/clipes-upload/tok"
    conn.close()


def test_espera_maxima_cobre_um_bloco_inteiro():
    """0.3.15: o rádio do Leitor tem blocos de 10 min; 6 min de espera não bastavam (agora 24)."""
    radio_leitor = SourceConfig(id=1, slug="r", kind="radio", protocol="http", url="http://x", segment_seconds=600)
    tv = SourceConfig(id=2, slug="t", kind="tv", protocol="hls", url="http://x")
    assert clipes.espera_maxima_s(radio_leitor) == 24 * 60
    assert clipes.espera_maxima_s(tv) == clipes.ESPERA_MAX_S  # 6 min, como antes


async def test_pedido_esperando_nao_segura_a_fila(ambiente):
    """0.3.15: antes, o pedido que esperava o bloco fechar parava todos os outros."""
    cfg, conn = _cfg(ambiente)
    for seg in SEGS:
        inserir_segmento(conn, seg)
    parar = asyncio.Event()
    fila = [
        {"id": 1, "fonte": "tv-band", "inicio": _t("14:20:00").isoformat(), "fim": _t("14:21:00").isoformat()},  # ainda não gravado
        {"id": 2, "fonte": "tv-band", "inicio": _t("14:01:00").isoformat(), "fim": _t("14:05:00").isoformat()},  # pronto
    ]
    chamadas = []

    def http(url, chave, metodo, caminho, corpo=None):
        chamadas.append(caminho)
        if caminho == "/next":
            return (200, fila.pop(0)) if fila else (204, {})
        if caminho == "/2/result":
            parar.set()
        return 200, {}

    async def sleep_curto(_s):
        await asyncio.sleep(0.01)

    await asyncio.wait_for(
        clipes.executar_loop(cfg, conn, parar, http=http, sleep=sleep_curto, cortar=lambda *a: {"video_key": "k", "bytes": 1}),
        timeout=3,
    )
    assert "/2/result" in chamadas and "/1/result" not in chamadas and "/1/fail" not in chamadas
    conn.close()


async def test_no_maximo_seis_pedidos_ao_mesmo_tempo(ambiente):
    cfg, conn = _cfg(ambiente)
    for seg in SEGS:
        inserir_segmento(conn, seg)
    parar = asyncio.Event()
    entregues = []

    def http(url, chave, metodo, caminho, corpo=None):
        if caminho == "/next":
            entregues.append(len(entregues) + 1)
            return 200, {"id": entregues[-1], "fonte": "tv-band", "inicio": _t("14:20:00").isoformat(), "fim": _t("14:21:00").isoformat()}
        return 200, {}

    voltas = 0

    async def sleep_conta(_s):
        # só conta depois de chegar ao limite: os pedidos que esperam também chamam esta função,
        # e contar desde o começo às vezes parava o teste antes do 6º pedido (falhava 1 em ~10)
        nonlocal voltas
        if len(entregues) >= clipes.PEDIDOS_JUNTOS:
            voltas += 1
            if voltas > 50:
                parar.set()
        await asyncio.sleep(0)

    await asyncio.wait_for(clipes.executar_loop(cfg, conn, parar, http=http, sleep=sleep_conta), timeout=3)
    assert len(entregues) == clipes.PEDIDOS_JUNTOS  # todos esperando: não pega o 4º
    conn.close()


async def test_resposta_lenta_da_lupa_nao_trava_os_outros_pedidos(ambiente):
    """0.3.16: o aviso de "pronto" esperava a resposta da Lupa (até 30 s) com tudo parado."""
    import time

    cfg, conn = _cfg(ambiente)
    for seg in SEGS:
        inserir_segmento(conn, seg)
    parar = asyncio.Event()
    fila = [{"id": i, "fonte": "tv-band", "inicio": _t("14:01:00").isoformat(), "fim": _t("14:05:00").isoformat()} for i in (1, 2)]
    terminadas = []

    def http(url, chave, metodo, caminho, corpo=None):
        if caminho == "/next":
            return (200, fila.pop(0)) if fila else (204, {})
        if caminho == "/1/result":
            time.sleep(0.5)  # a Lupa demora para responder ao 1º
        if caminho.endswith("/result"):
            terminadas.append(caminho)
            if len(terminadas) == 2:
                parar.set()
        return 200, {}

    async def sleep_curto(_s):
        await asyncio.sleep(0.01)

    await asyncio.wait_for(
        clipes.executar_loop(cfg, conn, parar, http=http, sleep=sleep_curto, cortar=lambda *a: {"video_key": "k", "bytes": 1}),
        timeout=3,
    )
    assert terminadas == ["/2/result", "/1/result"]  # o 2º não esperou a resposta do 1º
    conn.close()


async def test_lupa_fora_do_ar_no_aviso_nao_quebra(ambiente):
    import urllib.error

    cfg, conn = _cfg(ambiente)
    for seg in SEGS:
        inserir_segmento(conn, seg)

    def http(url, chave, metodo, caminho, corpo=None):
        raise urllib.error.URLError("sem rede")

    job = {"id": 7, "fonte": "tv-band", "inicio": _t("14:01:00").isoformat(), "fim": _t("14:05:00").isoformat()}
    await clipes.processar_job(cfg, conn, job, http=http, cortar=lambda *a: {"video_key": "k", "bytes": 1})
    job = {"id": 8, "fonte": "nao-existe", "inicio": _t("14:01:00").isoformat(), "fim": _t("14:02:00").isoformat()}
    await clipes.processar_job(cfg, conn, job, http=http)  # a falha também não estoura
    conn.close()


def test_lista_do_corte_com_apostrofo_e_acento(tmp_path):
    """0.3.17: `D'Ávila` fechava as aspas no meio do caminho; no Windows, a lista saía em cp1252."""
    arquivos = [Path("/acervo/Rádio D'Ávila/a.ts"), Path(r"D:\Sistema\ftp\b.mp3")]
    texto = clipes.conteudo_lista(clipes.Trecho(arquivos, 0.0, 60.0, []))
    assert texto == "file '/acervo/Rádio D'\\''Ávila/a.ts'\nfile 'D:\\Sistema\\ftp\\b.mp3'\n"


def test_sobra_de_corte_e_apagada_mas_pasta_de_canal_nunca(tmp_path):
    """0.3.18: a pasta de um corte interrompido por queda ficava para sempre no disco."""
    import tempfile

    sobra = Path(tempfile.mkdtemp(prefix="clipe-42-", dir=tmp_path))  # igual ao corte de verdade
    (sobra / "lista.txt").write_text("x")
    (sobra / "clipe.mp4").write_bytes(b"x" * 100)
    canal_parecido = tmp_path / "clipe-7-abcdefgh"  # nome de corte, mas com pasta de dia dentro
    (canal_parecido / "2026-12-04").mkdir(parents=True)
    canal = tmp_path / "radio-cbn" / "2026-12-04"
    canal.mkdir(parents=True)
    (canal / "140000.ts").write_bytes(b"x")
    outro_nome = tmp_path / "clipe-novo"
    outro_nome.mkdir()

    assert clipes.limpar_restos_de_corte(tmp_path) == 1
    assert not sobra.exists()
    assert canal_parecido.exists() and (canal / "140000.ts").exists() and outro_nome.exists()


ERRO_ADTS = ("ffmpeg falhou: [aac_adtstoasc @ 0x1] Error parsing ADTS frame header! [mp4 @ 0x2] Error applying "
             "bitstream filters to an output packet for stream #1: Invalid data found when processing input")


@pytest.mark.parametrize(("erro", "refaz"), [(ERRO_ADTS, True), ("ffmpeg falhou: No such file or directory", False)])
def test_som_estragado_refaz_o_corte_recodificando_so_o_som(tmp_path, monkeypatch, erro, refaz):
    """06/12/2026, TV Globo DF: um quadro de som estragado na gravação derrubava o corte inteiro."""
    monkeypatch.setattr(clipes, "localizar", lambda nome: f"/usr/bin/{nome}")
    monkeypatch.setattr(clipes, "inicio_do_relogio", lambda _f, _a: 1.4)
    monkeypatch.setattr(clipes, "achar_quadro_chave", lambda *_: None)
    monkeypatch.setattr(clipes, "obter_duracao_ms_via_ffprobe", lambda _p: 60_000)
    fonte = SourceConfig(id=1, slug="tv-band", kind="tv", protocol="hls", url="http://x")
    t = escolher_trecho(SEGS, _t("14:01:00"), _t("14:02:00"), nominal_s=240)
    cortes = []

    def rodar(cmd, timeout):
        if "concat" in cmd:
            cortes.append(cmd)
            if len(cortes) == 1:
                raise ErroCorte(clipes.MSG_CORTE_FALHOU, erro)
        Path(cmd[-1]).write_bytes(b"x" * 10)

    presign = lambda ext, capa: {"video": {"url": "u", "key": "k", "content_type": "video/mp4"}}  # noqa: E731
    if not refaz:
        with pytest.raises(ErroCorte):
            clipes.cortar_e_enviar({"id": 7}, fonte, t, tmp_path, presign, rodar=rodar, enviar=lambda *_: None)
        assert len(cortes) == 1
        return
    clipes.cortar_e_enviar({"id": 7}, fonte, t, tmp_path, presign, rodar=rodar, enviar=lambda *_: None)
    assert len(cortes) == 2
    assert "-c:a" not in cortes[0]
    assert cortes[1][cortes[1].index("-c:a"):][:4] == ["-c:a", "aac", "-b:a", "128k"]
    assert cortes[1][cortes[1].index("-c") + 1] == "copy"  # a imagem continua copiada


def test_som_estragado_que_continua_falhando_vira_frase_de_defeito(tmp_path, monkeypatch):
    monkeypatch.setattr(clipes, "localizar", lambda nome: f"/usr/bin/{nome}")
    monkeypatch.setattr(clipes, "inicio_do_relogio", lambda _f, _a: 1.4)
    monkeypatch.setattr(clipes, "achar_quadro_chave", lambda *_: None)
    fonte = SourceConfig(id=1, slug="tv-band", kind="tv", protocol="hls", url="http://x")
    t = escolher_trecho(SEGS, _t("14:01:00"), _t("14:02:00"), nominal_s=240)

    def rodar(cmd, timeout):
        raise ErroCorte(clipes.MSG_CORTE_FALHOU, ERRO_ADTS)

    with pytest.raises(ErroCorte) as exc:
        clipes.cortar_e_enviar({"id": 7}, fonte, t, tmp_path, lambda *_: {}, rodar=rodar, enviar=lambda *_: None)
    assert str(exc.value) == clipes.MSG_DEFEITO_NA_GRAVACAO and "ADTS" in exc.value.detalhe


@pytest.mark.parametrize(("erro", "frase"), [
    (ErroCorte(clipes.MSG_ENVIO, "HTTP 413"), clipes.MSG_ENVIO),
    (subprocess.TimeoutExpired(["ffmpeg"], 120), clipes.MSG_CORTE_DEMOROU),
    (urllib.error.URLError("timed out"), clipes.MSG_ENVIO),
    (OSError(errno.ENOSPC, "No space left on device"), clipes.MSG_DISCO_CHEIO),
    (FileNotFoundError(2, "No such file or directory"), clipes.MSG_SEM_ARQUIVO),
    (RuntimeError("qualquer"), clipes.MSG_CORTE_FALHOU),
])
def test_explicar_da_frase_em_portugues_e_guarda_o_detalhe(erro, frase):
    mensagem, detalhe = clipes.explicar(erro)
    assert mensagem == frase and detalhe


async def test_estudio_nunca_recebe_a_saida_do_ffmpeg(ambiente, caplog):
    """06/12/2026: o operador via "ffmpeg falhou: [aac_adtstoasc @ 0x...] Error parsing ADTS..."."""
    cfg, conn = _cfg(ambiente)
    inserir_segmento(conn, _seg("14:00"))
    chamadas = []

    def http(url, chave, metodo, caminho, corpo=None):
        chamadas.append((caminho, corpo))
        return 200, {}

    def cortar(*_a):
        raise ErroCorte(clipes.MSG_DEFEITO_NA_GRAVACAO, ERRO_ADTS)

    job = {"id": 11, "fonte": "tv-band", "inicio": _t("14:01:00").isoformat(), "fim": _t("14:02:00").isoformat()}
    with caplog.at_level("WARNING"):
        await clipes.processar_job(cfg, conn, job, http=http, cortar=cortar)
    assert chamadas[-1] == ("/11/fail", {"erro": clipes.MSG_DEFEITO_NA_GRAVACAO})
    assert "ADTS" in caplog.text and "#11" in caplog.text  # o detalhe fica no log do gravador
    conn.close()
