import shutil
import subprocess
from datetime import datetime
from pathlib import Path

import pytest

from lupa_recorder.capture.segments import pasta_do_dia
from lupa_recorder.catalog.db import conectar
from lupa_recorder.catalog.models import SegmentState, listar_eventos, listar_segmentos
from lupa_recorder.catalog.recover import (
    RemuxAdiado,
    RemuxError,
    reconstruir_catalogo_da_fonte,
    recuperar_orfaos,
    remuxar_sync,
)

HOJE = datetime(2026, 8, 28, 17, 0, 0)


@pytest.fixture
def conn(tmp_path):
    conexao = conectar(tmp_path / "system" / "catalogo.sqlite3")
    yield conexao
    conexao.close()


@pytest.fixture
def data_root(tmp_path):
    return tmp_path / "data"


def _criar_arquivo(pasta: Path, nome: str, tamanho: int = 1000) -> Path:
    pasta.mkdir(parents=True, exist_ok=True)
    caminho = pasta / nome
    caminho.write_bytes(b"x" * tamanho)
    return caminho


class TestRemuxarSync:
    """`remuxar_sync` de verdade (não o fake usado no resto do arquivo) — pega o bug real
    achado ao vivo em 2026-08-28: o remux funcionava, mas o `.part` original nunca era
    apagado, ficando duplicado ao lado do `.ts` novo pra sempre."""

    def test_remux_bem_sucedido_apaga_o_part_original(self, tmp_path, monkeypatch):
        orfao = tmp_path / "170000.ts.part"
        orfao.write_bytes(b"dado-de-teste")

        def ffmpeg_falso(cmd, **kwargs):
            # simula o ffmpeg "escrevendo" o destino com sucesso
            destino = Path(cmd[-1])
            destino.write_bytes(b"remuxado")
            return subprocess.CompletedProcess(cmd, returncode=0, stdout=b"", stderr=b"")

        monkeypatch.setattr(subprocess, "run", ffmpeg_falso)
        monkeypatch.setattr(shutil, "which", lambda _: "/usr/bin/ffmpeg")

        destino = remuxar_sync(orfao)

        assert destino == tmp_path / "170000.ts"
        assert destino.exists()
        assert not orfao.exists()  # o achado real: isso falhava antes do fix

    def test_remux_falho_mantem_o_part_original(self, tmp_path, monkeypatch):
        orfao = tmp_path / "170000.ts.part"
        orfao.write_bytes(b"dado-de-teste")

        def ffmpeg_que_falha(cmd, **kwargs):
            return subprocess.CompletedProcess(cmd, returncode=1, stdout=b"", stderr=b"erro simulado")

        monkeypatch.setattr(subprocess, "run", ffmpeg_que_falha)
        monkeypatch.setattr(shutil, "which", lambda _: "/usr/bin/ffmpeg")

        with pytest.raises(RemuxError, match="erro simulado"):
            remuxar_sync(orfao)

        assert orfao.exists()  # não apaga nada se o remux falhou


class TestRecuperarOrfaos:
    def test_remux_bem_sucedido_vira_partial_no_catalogo(self, conn, data_root):
        pasta = pasta_do_dia(data_root, "radio-x", HOJE)
        orfao = _criar_arquivo(pasta, "170000.ts.part", tamanho=5000)

        def remuxer_falso(caminho: Path) -> Path:
            destino = caminho.with_suffix("")
            destino.write_bytes(caminho.read_bytes())  # simula remux "perfeito"
            caminho.unlink()
            return destino

        resultado = recuperar_orfaos(conn, data_root, "radio-x", remuxer=remuxer_falso)

        assert len(resultado.recuperados) == 1
        assert not orfao.exists()
        assert (pasta / "170000.ts").exists()

        segmentos = listar_segmentos(conn, source_slug="radio-x")
        assert len(segmentos) == 1
        assert segmentos[0].state == SegmentState.partial
        assert segmentos[0].started_at == "2026-08-28T17:00:00"

        eventos = listar_eventos(conn, source_slug="radio-x")
        assert any(e.kind == "recover_partial" for e in eventos)

    def test_falha_da_maquina_mantem_o_part_e_nao_deixa_ts_pela_metade(self, tmp_path, monkeypatch):
        def ffmpeg_demorado(cmd, **kwargs):
            Path(cmd[-1]).write_bytes(b"meio")
            raise subprocess.TimeoutExpired("ffmpeg", 60)

        orfao = _criar_arquivo(tmp_path / "d", "170000.ts.part")
        monkeypatch.setattr(subprocess, "run", ffmpeg_demorado)
        monkeypatch.setattr(shutil, "which", lambda _: "/usr/bin/ffmpeg")

        with pytest.raises(RemuxAdiado):
            remuxar_sync(orfao)
        assert [p.name for p in (tmp_path / "d").iterdir()] == ["170000.ts.part"]

    def test_sem_ffmpeg_o_arquivo_continua_la(self, conn, data_root, monkeypatch):
        orfao = _criar_arquivo(pasta_do_dia(data_root, "radio-x", HOJE), "170000.ts.part")
        monkeypatch.setattr("lupa_recorder.catalog.recover.localizar", lambda _: None)

        resultado = recuperar_orfaos(conn, data_root, "radio-x")

        assert resultado.falhas == [orfao] and orfao.exists()

    def test_erro_inesperado_num_arquivo_nao_impede_os_outros(self, conn, data_root):
        pasta = pasta_do_dia(data_root, "radio-x", HOJE)
        ruim = _criar_arquivo(pasta, "170000.ts.part")
        _criar_arquivo(pasta, "170400.ts.part")

        def remuxer(caminho: Path) -> Path:
            if caminho == ruim:
                raise ValueError("inesperado")
            return caminho.rename(caminho.with_suffix(""))

        resultado = recuperar_orfaos(conn, data_root, "radio-x", remuxer=remuxer)
        assert len(resultado.recuperados) == 1 and ruim.exists()

    def test_quarentena_nao_e_tentada_de_novo_nem_sobrescrita(self, conn, data_root):
        pasta = pasta_do_dia(data_root, "radio-x", HOJE)
        _criar_arquivo(pasta, "170000.ts.part", tamanho=10)

        def recusa(_):
            raise RemuxError("ilegível")

        assert len(recuperar_orfaos(conn, data_root, "radio-x", remuxer=recusa).falhas) == 1
        assert recuperar_orfaos(conn, data_root, "radio-x", remuxer=recusa).falhas == []
        _criar_arquivo(pasta, "170000.ts.part", tamanho=20)
        recuperar_orfaos(conn, data_root, "radio-x", remuxer=recusa)
        assert sorted(p.stat().st_size for p in pasta.glob("*.quarentena")) == [10, 20]

    def test_arquivo_recusado_vai_para_quarentena_e_registra_evento(self, conn, data_root):
        pasta = pasta_do_dia(data_root, "radio-x", HOJE)
        orfao = _criar_arquivo(pasta, "170000.ts.part")

        def remuxer_que_falha(caminho: Path) -> Path:
            raise RemuxError("simulação de corrupção total")

        resultado = recuperar_orfaos(conn, data_root, "radio-x", remuxer=remuxer_que_falha)

        assert resultado.recuperados == []
        assert len(resultado.falhas) == 1
        assert not orfao.exists()
        assert (pasta / "170000.ts.part.quarentena").stat().st_size == 1000  # nada se perdeu

        eventos = listar_eventos(conn, source_slug="radio-x")
        assert any(e.kind == "recover_failed" for e in eventos)
        assert len(listar_segmentos(conn, source_slug="radio-x")) == 0

    def test_orfao_de_pasta_antiga_ainda_e_recuperado(self, conn, data_root):
        # regressão: `recover` roda no boot; se a máquina ficou dias desligada depois de
        # uma queda, o `.part` órfão está numa pasta de dia que não é hoje nem ontem.
        # Precisa varrer TODAS as pastas da fonte, não só a janela de operação normal.
        pasta = pasta_do_dia(data_root, "radio-x", datetime(2020, 1, 1, 3, 0, 0))
        _criar_arquivo(pasta, "030000.ts.part", tamanho=4000)

        def remuxer_falso(caminho: Path) -> Path:
            destino = caminho.with_suffix("")
            destino.write_bytes(caminho.read_bytes())
            caminho.unlink()
            return destino

        resultado = recuperar_orfaos(conn, data_root, "radio-x", remuxer=remuxer_falso)

        assert len(resultado.recuperados) == 1
        assert (pasta / "030000.ts").exists()
        segmentos = listar_segmentos(conn, source_slug="radio-x")
        assert segmentos[0].started_at == "2020-01-01T03:00:00"

    def test_sem_nenhum_orfao_nao_faz_nada(self, conn, data_root):
        resultado = recuperar_orfaos(conn, data_root, "radio-x")
        assert resultado.recuperados == []
        assert resultado.falhas == []

    def test_so_o_mais_recente_nunca_vira_orfao(self, conn, data_root):
        # cenário real: se tem 2 .part, o mais antigo já devia ter sido promovido em
        # operação normal (capture/segments.py) — mas se o processo caiu no meio, os DOIS
        # aparecem como órfãos aqui, e ambos passam pelo remux (comportamento correto:
        # recover não sabe distinguir "travou no meio" de "operação normal interrompida").
        pasta = pasta_do_dia(data_root, "radio-x", HOJE)
        _criar_arquivo(pasta, "170000.ts.part")
        _criar_arquivo(pasta, "170400.ts.part")

        def remuxer_falso(caminho: Path) -> Path:
            destino = caminho.with_suffix("")
            destino.write_bytes(b"remuxado")
            caminho.unlink()
            return destino

        resultado = recuperar_orfaos(conn, data_root, "radio-x", remuxer=remuxer_falso)

        assert len(resultado.recuperados) == 2


class TestReconstruirCatalogoDaFonte:
    def test_reconstroi_do_zero_a_partir_dos_arquivos(self, conn, data_root):
        pasta = pasta_do_dia(data_root, "tv-cultura", HOJE)
        _criar_arquivo(pasta, "170000.ts")
        _criar_arquivo(pasta, "170400.ts")

        novos, ja_catalogados = reconstruir_catalogo_da_fonte(
            conn, data_root, "tv-cultura", obter_duracao_ms=lambda _: None
        )

        assert novos == 2
        assert ja_catalogados == 0
        assert len(listar_segmentos(conn, source_slug="tv-cultura")) == 2

    def test_e_idempotente_rodando_de_novo(self, conn, data_root):
        pasta = pasta_do_dia(data_root, "tv-cultura", HOJE)
        _criar_arquivo(pasta, "170000.ts")

        reconstruir_catalogo_da_fonte(conn, data_root, "tv-cultura", obter_duracao_ms=lambda _: None)
        novos, ja_catalogados = reconstruir_catalogo_da_fonte(
            conn, data_root, "tv-cultura", obter_duracao_ms=lambda _: None
        )

        assert novos == 0
        assert ja_catalogados == 1
        assert len(listar_segmentos(conn, source_slug="tv-cultura")) == 1

    def test_ignora_part_ainda_em_escrita(self, conn, data_root):
        pasta = pasta_do_dia(data_root, "tv-cultura", HOJE)
        _criar_arquivo(pasta, "170000.ts")
        _criar_arquivo(pasta, "170400.ts.part")  # ainda sendo escrito — não é .ts

        novos, _ = reconstruir_catalogo_da_fonte(
            conn, data_root, "tv-cultura", obter_duracao_ms=lambda _: None
        )

        assert novos == 1  # só o .ts fechado

    def test_fonte_sem_nenhuma_pasta_ainda_devolve_zero(self, conn, data_root):
        assert reconstruir_catalogo_da_fonte(conn, data_root, "fonte-nova") == (0, 0)

    def test_apagar_sqlite_e_reconstruir_recupera_tudo(self, data_root, tmp_path):
        # o teste que a checklist da 1.4 pede explicitamente: "confirmar que o catálogo é
        # reconstruível a partir dos nomes de arquivo — testar apagando o SQLite de propósito".
        pasta = pasta_do_dia(data_root, "tv-cultura", HOJE)
        _criar_arquivo(pasta, "170000.ts")
        _criar_arquivo(pasta, "170400.ts")
        _criar_arquivo(pasta, "170800.ts")

        caminho_db = tmp_path / "system" / "catalogo.sqlite3"
        conn1 = conectar(caminho_db)
        reconstruir_catalogo_da_fonte(conn1, data_root, "tv-cultura", obter_duracao_ms=lambda _: None)
        assert len(listar_segmentos(conn1, source_slug="tv-cultura")) == 3
        conn1.close()

        caminho_db.unlink()  # "apagando o SQLite de propósito"
        (caminho_db.parent / f"{caminho_db.name}-wal").unlink(missing_ok=True)
        (caminho_db.parent / f"{caminho_db.name}-shm").unlink(missing_ok=True)

        conn2 = conectar(caminho_db)  # recria o schema do zero
        assert listar_segmentos(conn2, source_slug="tv-cultura") == []  # banco novo, vazio

        novos, _ = reconstruir_catalogo_da_fonte(
            conn2, data_root, "tv-cultura", obter_duracao_ms=lambda _: None
        )

        assert novos == 3
        assert len(listar_segmentos(conn2, source_slug="tv-cultura")) == 3
        conn2.close()


def test_orfao_vazio_recusado_e_apagado_nao_vai_para_a_quarentena(tmp_path):
    """Decisão de 04/12/2026: os 11 arquivos da quarentena do gravador eram todos vazios."""
    from lupa_recorder.catalog.recover import RemuxError, remuxar_orfaos

    pasta = tmp_path / "radio-x" / "2026-12-04"
    pasta.mkdir(parents=True)
    (pasta / "100000.ts.part").write_bytes(b"")
    (pasta / "100400.ts.part").write_bytes(b"lixo")

    def recusa(orfao):
        raise RemuxError("invalid data")

    itens = remuxar_orfaos(tmp_path, "radio-x", remuxer=recusa)
    assert sorted(p.name for p in pasta.iterdir()) == ["100400.ts.part.quarentena"]
    assert sorted(i.erro.split(" — ")[-1] for i in itens) == ["arquivo em quarentena", "arquivo vazio, apagado"]
