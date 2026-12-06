"""Config vinda da Lupa (0.3.0): gerente troca só a fonte que mudou; laço valida, grava e aplica."""

from __future__ import annotations

import asyncio
import threading
from pathlib import Path

import yaml

from lupa_recorder.capture import gerente as mod_gerente
from lupa_recorder.capture.gerente import GerenteDeFontes
from lupa_recorder.config import ChannelsConfig, SourceConfig
from lupa_recorder.sync import config_remota
from lupa_recorder.sync.config_remota import EstadoConfig


def _fonte(i, slug, url="http://x/a", kind="radio", protocol="http"):
    return SourceConfig(id=i, slug=slug, kind=kind, protocol=protocol, url=url)


class SupervisorFalso:
    criados: list = []

    def __init__(self, fonte, *a, **kw):
        self.source = fonte
        self.estado = "rodando"
        self.parado = False
        SupervisorFalso.criados.append(self)

    async def run_forever(self, parar: asyncio.Event):
        await parar.wait()
        self.parado = True


def _gerente(tmp_path, monkeypatch):
    SupervisorFalso.criados = []
    monkeypatch.setattr(mod_gerente, "remuxar_orfaos", lambda *a, **k: [])
    tiers, tvs = {}, []
    g = GerenteDeFontes(tmp_path, None, tmp_path, None, tier_por_fonte=tiers, slugs_tv=tvs,
                        criar_supervisor=SupervisorFalso)
    return g, tiers, tvs


async def test_recover_com_erro_nao_impede_o_canal_de_subir(tmp_path, monkeypatch):
    g, _, _ = _gerente(tmp_path, monkeypatch)

    def quebra(*a, **k):
        raise RuntimeError("disco sumiu")

    monkeypatch.setattr(mod_gerente, "remuxar_orfaos", quebra)
    m = await g.aplicar([_fonte(1, "radio-a"), _fonte(2, "radio-b")])
    assert m.adicionadas == ["radio-a", "radio-b"] and len(g.fontes) == 2


async def test_recover_demorado_nao_atrasa_os_outros_canais(tmp_path, monkeypatch):
    g, _, _ = _gerente(tmp_path, monkeypatch)
    liberar = threading.Event()

    def remuxar(_raiz, slug):
        if slug == "radio-a":
            liberar.wait(10)
        return []

    monkeypatch.setattr(mod_gerente, "remuxar_orfaos", remuxar)
    tarefa = asyncio.create_task(g.aplicar([_fonte(1, "radio-a"), _fonte(2, "radio-b")]))
    try:
        for _ in range(200):
            if g.fontes:
                break
            await asyncio.sleep(0.01)
        assert [f.slug for f in g.fontes] == ["radio-b"]  # já grava enquanto a outra recupera
    finally:
        liberar.set()
        await tarefa
    assert len(g.fontes) == 2


async def test_so_a_fonte_alterada_reinicia(tmp_path, monkeypatch):
    g, tiers, tvs = _gerente(tmp_path, monkeypatch)
    a, b = _fonte(1, "radio-a"), _fonte(2, "tv-b", kind="tv", protocol="hls")
    m = await g.aplicar([a, b])
    assert m.adicionadas == ["radio-a", "tv-b"] and tvs == ["tv-b"]
    sup_a, sup_b = SupervisorFalso.criados

    # troca o link só da rádio
    m = await g.aplicar([_fonte(1, "radio-a", url="http://x/NOVO"), b])
    assert (m.alteradas, m.adicionadas, m.removidas) == (["radio-a"], [], [])
    assert sup_a.parado and not sup_b.parado  # a TV não foi tocada
    assert g.fontes[0].url == "http://x/NOVO" or g.fontes[1].url == "http://x/NOVO"

    # remove a TV: para, mas o tier fica (acervo expira pelo GC normalmente)
    m = await g.aplicar([_fonte(1, "radio-a", url="http://x/NOVO")])
    assert m.removidas == ["tv-b"] and sup_b.parado and tvs == [] and "tv-b" in tiers

    # nada mudou: ninguém é tocado
    assert (await g.aplicar(g.fontes)).vazia


async def test_laco_valida_grava_e_aplica(tmp_path, monkeypatch):
    g, _, _ = _gerente(tmp_path, monkeypatch)
    await g.aplicar([_fonte(1, "radio-a")])
    caminho = tmp_path / "channels.yaml"
    caminho.write_text("sources: []\n")
    cfg = type("Cfg", (), {})()
    cfg.agent = type("A", (), {"lupa": type("L", (), {"url": "https://lupa", "recorder_key": "k"})()})()
    cfg.channels = ChannelsConfig(sources=g.fontes)
    estado = EstadoConfig()
    respostas = {
        None: (200, {"gerenciada": True, "versao": 3, "fontes": [
            {"id": 1, "slug": "radio-a", "kind": "radio", "protocol": "http", "url": "http://x/b"}]}),
        3: (204, {}),
    }
    pedidos = []

    def buscar(url, chave, desde):
        pedidos.append(desde)
        return respostas[desde]

    assert await config_remota.sincronizar_uma_vez(cfg, g, caminho, estado, buscar_fn=buscar)
    assert estado.versao_aplicada == 3 and estado.erro == ""
    assert yaml.safe_load(caminho.read_text())["sources"][0]["url"] == "http://x/b"
    assert (tmp_path / "channels.yaml.anterior").read_text() == "sources: []\n"
    assert cfg.channels.sources[0].url == "http://x/b"
    # próxima volta: 204 (nada mudou) — barato e sem efeito
    assert not await config_remota.sincronizar_uma_vez(cfg, g, caminho, estado, buscar_fn=buscar)
    assert pedidos == [None, 3]


def _cfg(g):
    cfg = type("Cfg", (), {})()
    cfg.agent = type("A", (), {"lupa": type("L", (), {"url": "https://lupa", "recorder_key": "k"})()})()
    cfg.channels = ChannelsConfig(sources=g.fontes)
    return cfg


async def test_canal_errado_nao_derruba_os_outros(tmp_path, monkeypatch):
    """0.3.12: antes, um canal errado fazia a máquina recusar a configuração inteira."""
    g, _, _ = _gerente(tmp_path, monkeypatch)
    await g.aplicar([_fonte(1, "radio-a")])
    caminho = tmp_path / "channels.yaml"
    cfg = _cfg(g)
    estado = EstadoConfig(versao_aplicada=1)
    fontes = [
        {"id": 1, "slug": "radio-a", "kind": "radio", "protocol": "http"},  # sem link: errado
        {"id": 2, "slug": "radio-b", "kind": "radio", "protocol": "http", "url": "http://x/b"},
        {"id": 3, "slug": "radio-c", "kind": "radio", "protocol": "http"},  # novo e errado
        {"id": 2, "slug": "radio-d", "kind": "radio", "protocol": "http", "url": "http://x/d"},  # id repetido
    ]
    assert await config_remota.sincronizar_uma_vez(
        cfg, g, caminho, estado, buscar_fn=lambda *a: (200, {"gerenciada": True, "versao": 2, "fontes": fontes}))
    # o canal que já gravava continua com a versão de antes; o novo bom entra; os outros ficam de fora
    assert {f.slug: f.url for f in g.fontes} == {"radio-a": "http://x/a", "radio-b": "http://x/b"}
    assert estado.versao_aplicada == 2
    assert "radio-a: " in estado.erro and "continua com a configuração anterior" in estado.erro
    assert "radio-c: " in estado.erro and "radio-d: " in estado.erro
    assert [f["slug"] for f in yaml.safe_load(caminho.read_text())["sources"]] == ["radio-a", "radio-b"]


async def test_lista_vazia_tira_todos_os_canais(tmp_path, monkeypatch):
    g, _, _ = _gerente(tmp_path, monkeypatch)
    await g.aplicar([_fonte(1, "radio-a")])
    estado = EstadoConfig(versao_aplicada=1)
    vazia = {"gerenciada": True, "versao": 2, "fontes": []}
    assert await config_remota.sincronizar_uma_vez(_cfg(g), g, tmp_path / "c.yaml", estado, buscar_fn=lambda *a: (200, vazia))
    assert g.fontes == [] and estado.erro == ""


async def test_falha_ao_aplicar_aparece_na_lupa(tmp_path, monkeypatch):
    g, _, _ = _gerente(tmp_path, monkeypatch)

    async def quebra(_fontes):
        raise RuntimeError("disco cheio")

    g.aplicar = quebra
    estado = EstadoConfig(versao_aplicada=1)
    boa = {"gerenciada": True, "versao": 2, "fontes": [_fonte(1, "radio-a").model_dump(mode="json")]}
    assert not await config_remota.sincronizar_uma_vez(_cfg(g), g, tmp_path / "c.yaml", estado, buscar_fn=lambda *a: (200, boa))
    assert estado.versao_aplicada == 1 and "disco cheio" in estado.erro


def test_gravar_yaml_nunca_deixa_a_maquina_sem_arquivo(tmp_path, monkeypatch):
    """0.3.12: o arquivo de antes era renomeado e só depois o novo entrava no lugar."""
    caminho = tmp_path / "channels.yaml"
    caminho.write_text("sources: []\n")
    vistos = []
    troca_original = config_remota.os.replace

    def troca(origem, destino):
        vistos.append(caminho.exists())  # no instante de cada troca, o arquivo tem que existir
        troca_original(origem, destino)

    monkeypatch.setattr(config_remota.os, "replace", troca)
    config_remota.gravar_yaml(caminho, ChannelsConfig(sources=[_fonte(1, "radio-a")]))
    assert vistos and all(vistos)
    assert (tmp_path / "channels.yaml.anterior").read_text() == "sources: []\n"
    assert "radio-a" in caminho.read_text()


async def test_nao_gerenciada_nao_mexe_em_nada(tmp_path, monkeypatch):
    g, _, _ = _gerente(tmp_path, monkeypatch)
    cfg = type("Cfg", (), {})()
    cfg.agent = type("A", (), {"lupa": type("L", (), {"url": "https://lupa", "recorder_key": "k"})()})()
    estado = EstadoConfig()
    assert not await config_remota.sincronizar_uma_vez(
        cfg, g, Path(tmp_path / "c.yaml"), estado, buscar_fn=lambda *a: (200, {"gerenciada": False, "versao": 5})
    )
    assert estado.versao_aplicada is None


async def test_sem_permissao_no_yaml_nao_aplica_e_reporta(tmp_path, monkeypatch):
    g, _, _ = _gerente(tmp_path, monkeypatch)
    await g.aplicar([_fonte(1, "radio-a")])
    cfg = type("Cfg", (), {})()
    cfg.agent = type("A", (), {"lupa": type("L", (), {"url": "https://lupa", "recorder_key": "k"})()})()
    cfg.channels = ChannelsConfig(sources=g.fontes)
    estado = EstadoConfig(versao_aplicada=1)

    def negar(*a, **k):
        raise PermissionError("Permission denied")

    monkeypatch.setattr(config_remota, "gravar_yaml", negar)
    nova = {"gerenciada": True, "versao": 2, "fontes": [
        {"id": 1, "slug": "radio-a", "kind": "radio", "protocol": "http", "url": "http://x/b"}]}
    assert not await config_remota.sincronizar_uma_vez(cfg, g, tmp_path / "c.yaml", estado, buscar_fn=lambda *a: (200, nova))
    assert "não consegui gravar" in estado.erro and estado.versao_aplicada == 1
    assert g.fontes[0].url == "http://x/a"  # nada aplicado


async def test_listas_de_tv_e_de_miniaturas_seguem_a_configuracao(tmp_path, monkeypatch):
    """0.3.23: TV com "Miniaturas" desligada fica fora do laço de miniaturas, mas continua TV
    (o índice de pedaços precisa saber que tem vídeo, inclusive de canal criado com o gravador ligado)."""
    SupervisorFalso.criados = []
    monkeypatch.setattr(mod_gerente, "remuxar_orfaos", lambda *a, **k: [])
    tvs, mini = [], []
    g = GerenteDeFontes(tmp_path, None, tmp_path, None, tier_por_fonte={}, slugs_tv=tvs, slugs_miniaturas=mini,
                        criar_supervisor=SupervisorFalso)
    com = SourceConfig(id=1, slug="tv-com", kind="tv", protocol="hls", url="http://x/a", thumbnails=True)
    sem = SourceConfig(id=2, slug="tv-sem", kind="tv", protocol="hls", url="http://x/b", thumbnails=False)
    await g.aplicar([com, sem])
    assert tvs == ["tv-com", "tv-sem"] and mini == ["tv-com"]
    await g.aplicar([com, sem.model_copy(update={"thumbnails": True})])  # ligou a opção na Lupa
    assert sorted(mini) == ["tv-com", "tv-sem"]
    await g.aplicar([sem.model_copy(update={"thumbnails": True})])  # removeu o canal
    assert tvs == ["tv-sem"] and mini == ["tv-sem"]
    await g.aplicar([])
