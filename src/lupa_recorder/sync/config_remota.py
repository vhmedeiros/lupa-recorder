"""Configuração das fontes vinda da Lupa — `GET /api/recorders/me/config` a cada 30 s.

Desde 01/12/2026 a Lupa tem a tela de Gravadores: com "Gerenciar pela Lupa" ligado no gravador,
ela é a dona das fontes. Este laço:

1. pergunta a versão (`?desde=<versão aplicada>`: 204 = nada mudou, barato);
2. valida **canal por canal** com as MESMAS regras do `channels.yaml` (0.3.12). Canal errado não
   derruba os outros: se já existia, continua com a versão anterior; se é novo, fica de fora. O
   erro vai no heartbeat (a Lupa mostra);
3. grava o `channels.yaml` (o anterior vira `channels.yaml.anterior`) — se a Lupa sumir, a
   máquina reinicia com a última configuração boa;
4. aplica só a diferença (`GerenteDeFontes.aplicar`): só a fonte alterada reinicia.

Com "Gerenciar pela Lupa" desligado (`gerenciada: false`), não faz nada — o YAML local manda.
Falha de rede nunca afeta a captura. Stdlib pura (urllib), como o heartbeat.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

import yaml

from lupa_recorder import __version__
from lupa_recorder.config import ChannelsConfig, Config, validar_canais

logger = logging.getLogger(__name__)

INTERVALO_S = 30
TIMEOUT_S = 15


@dataclass
class EstadoConfig:
    """O que o heartbeat conta à Lupa sobre a configuração."""

    versao_aplicada: int | None = None
    erro: str = ""

    def para_heartbeat(self) -> dict:
        return {"config_versao": self.versao_aplicada, "config_erro": self.erro[:2000]}


def buscar(url_base: str, chave: str, desde: int | None, *, abrir=urllib.request.urlopen) -> tuple[int, dict]:
    sufixo = f"?desde={desde}" if desde is not None else ""
    req = urllib.request.Request(
        f"{url_base}/api/recorders/me/config{sufixo}",
        headers={"X-Recorder-Key": chave, "User-Agent": f"lupa-recorder/{__version__}"},
    )
    try:
        with abrir(req, timeout=TIMEOUT_S) as resp:
            corpo = resp.read()
            return resp.status, (json.loads(corpo) if corpo else {})
    except urllib.error.HTTPError as exc:
        return exc.code, {}


def gravar_yaml(caminho: Path, channels: ChannelsConfig) -> None:
    """Escrita atômica; uma cópia da versão anterior fica em `channels.yaml.anterior`. Nunca há um
    instante sem o arquivo (0.3.12: antes, o atual era renomeado e só depois o novo entrava; uma
    queda nesse meio deixava a máquina sem canais no boot)."""
    dados = {"sources": [f.model_dump(mode="json", exclude_none=True) for f in channels.sources]}
    texto = (
        "# GERADO PELA LUPA (Gravadores → \"Gerenciar pela Lupa\"). Edições à mão aqui são\n"
        "# sobrescritas na próxima mudança feita na Lupa. A versão anterior fica em\n"
        "# channels.yaml.anterior.\n"
        + yaml.safe_dump(dados, allow_unicode=True, sort_keys=False)
    )
    temporario = caminho.with_name(caminho.name + ".novo")
    with open(temporario, "w", encoding="utf-8") as arquivo:
        arquivo.write(texto)
        arquivo.flush()
        os.fsync(arquivo.fileno())
    if caminho.exists():
        shutil.copy2(caminho, caminho.with_name(caminho.name + ".anterior"))
    os.replace(temporario, caminho)


async def sincronizar_uma_vez(cfg: Config, gerente, caminho: Path, estado: EstadoConfig, *, buscar_fn=buscar,
                              modelo=ChannelsConfig) -> bool:
    """Um ciclo. Devolve True se aplicou uma configuração nova."""
    lupa = cfg.agent.lupa
    status, corpo = await asyncio.to_thread(buscar_fn, lupa.url, lupa.recorder_key, estado.versao_aplicada)
    if status == 204 or status != 200 or not corpo.get("gerenciada"):
        return False
    versao = corpo.get("versao")
    if versao == estado.versao_aplicada:
        return False
    novo, erros = validar_canais(corpo.get("fontes", []), cfg.channels.sources, modelo=modelo)
    if erros:
        logger.error("config da Lupa v%s: %d canal(is) com erro — %s", versao, len(erros), "; ".join(erros))

    try:
        gravar_yaml(caminho, novo)
    except OSError as exc:  # permissão/disco: sem o arquivo, um reboot voltaria à config velha
        estado.erro = f"não consegui gravar {caminho}: {exc}"
        logger.error("config da Lupa v%s não aplicada — %s", versao, estado.erro)
        return False
    try:
        mudancas = await gerente.aplicar(novo.sources)
    except Exception as exc:
        # 0.3.12: antes, esta falha só ia para o log; a Lupa achava que ainda estava aplicando
        estado.erro = f"falha ao aplicar a configuração v{versao}: {exc}"
        logger.exception("config da Lupa v%s: falha ao aplicar", versao)
        return False
    cfg.channels = novo  # heartbeat, cortes e HTTP local leem daqui
    estado.versao_aplicada = versao
    estado.erro = "; ".join(erros)
    if not mudancas.vazia:
        logger.warning(
            "config da Lupa v%s aplicada — novas: %s; alteradas: %s; removidas: %s",
            versao, mudancas.adicionadas or "-", mudancas.alteradas or "-", mudancas.removidas or "-",
        )
    return True


async def executar_loop(cfg: Config, gerente, caminho: Path, estado: EstadoConfig, stop_event: asyncio.Event,
                        *, buscar_fn=buscar, intervalo_s: float = INTERVALO_S, modelo=ChannelsConfig) -> None:
    while not stop_event.is_set():
        try:
            await sincronizar_uma_vez(cfg, gerente, caminho, estado, buscar_fn=buscar_fn, modelo=modelo)
        except Exception:  # rede, disco, o que for: a captura nunca cai por causa disto
            logger.exception("config da Lupa: falha neste ciclo (tenta de novo em %ss)", intervalo_s)
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=intervalo_s)
        except TimeoutError:
            pass
