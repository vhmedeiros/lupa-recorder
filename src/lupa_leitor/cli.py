"""`lupa-leitor` — comando do Lupa Leitor (separado do `lupa-recorder`, de propósito).

    lupa-leitor run        [--config leitor.toml] [--canais canais.yaml]
    lupa-leitor descobrir  [--config leitor.toml]      # lista os canais do legado (JSON)
    lupa-leitor --version

O `run` sobe: um indexador por canal (GerenteDeFontes do núcleo — troca UM canal sem mexer nos
outros), cortes de clipe, heartbeat (com os canais descobertos), config da Lupa e o HTTP do leitor.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import signal
import sys
from pathlib import Path

from lupa_leitor import AGENTE, __version__
from lupa_leitor.config import NOME_ARQUIVO_CANAIS, NOME_ARQUIVO_LEITOR, CanaisConfig, ConfigLeitor
from lupa_leitor.descoberta import descobrir, para_heartbeat
from lupa_leitor.http_leitor import HandlerLeitor
from lupa_leitor.indexador import IndexadorCanal
from lupa_recorder.capture.gerente import GerenteDeFontes
from lupa_recorder.catalog.db import conectar
from lupa_recorder.config import ConfigError
from lupa_recorder.http.app import ContextoServidor, encerrar_servidores, iniciar_servidores
from lupa_recorder.sync.clipes import executar_loop as executar_loop_cortes
from lupa_recorder.sync.config_remota import EstadoConfig
from lupa_recorder.sync.config_remota import executar_loop as executar_loop_config
from lupa_recorder.sync.heartbeat import _disco
from lupa_recorder.sync.heartbeat import executar_loop as executar_loop_heartbeat

logger = logging.getLogger("lupa_leitor")

PASTA_PADRAO = Path(r"C:\lupa-leitor") if os.name == "nt" else Path("/var/lib/lupa-leitor")
NOME_ARQUIVO_CATALOGO = "catalog.sqlite3"  # o mesmo nome do gravador (catálogo do leitor fica em system_root)
INTERVALO_DESCOBERTA_S = 300


def _caminho(valor: str | None, nome: str) -> Path:
    if valor:
        return Path(valor)
    local = Path(nome)
    return local if local.exists() else PASTA_PADRAO / nome


def disco_das_gravacoes(raizes: list[Path], descobertos: list[dict]) -> Path | None:
    """O disco que o heartbeat informa como "acervo": o da pasta onde há canais gravando (achado de
    campo 02/12/2026 na BOV06: existiam C:\\Sistema\\ftp\\arquivos e D:\\...; o leitor informava o C:,
    vazio, e não o D:, com as gravações e 94% usado). Sem descobertos ainda, a primeira raiz."""
    contagem: dict[str, int] = {}
    for d in descobertos:
        raiz = next((r for r in raizes if str(d.get("pasta", "")).lower().startswith(str(r).lower())), None)
        if raiz is not None:
            contagem[str(raiz)] = contagem.get(str(raiz), 0) + 1
    if contagem:
        return Path(max(contagem, key=contagem.get))
    return raizes[0] if raizes else None


def _instalar_sinais(loop: asyncio.AbstractEventLoop, parar: asyncio.Event) -> None:
    """Linux: add_signal_handler. Windows: signal.signal (Ctrl+C do console / parada do serviço)."""
    if os.name != "nt":
        for sinal in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sinal, parar.set)
        return

    def _parar(sinal=None, *_):
        # 0.1.11: registra a chegada do pedido. Com o "parado." do fim, mostra onde estão os até
        # 30 s da parada no Windows: se o pedido não chega ao Python, o WinSW força a parada.
        logger.info("pedido de parada recebido (sinal %s)", sinal)
        loop.call_soon_threadsafe(parar.set)

    for nome in ("SIGINT", "SIGTERM", "SIGBREAK"):
        if hasattr(signal, nome):
            signal.signal(getattr(signal, nome), _parar)


async def _rodar(cfg: ConfigLeitor, caminho_canais: Path) -> int:
    parar = asyncio.Event()
    _instalar_sinais(asyncio.get_running_loop(), parar)
    problemas = cfg.validate_environment()
    if problemas:
        for p in problemas:
            logger.error(p)
        return 1
    caminho_db = cfg.agent.paths.system_root / NOME_ARQUIVO_CATALOGO
    conn = conectar(caminho_db)
    gerente = GerenteDeFontes(
        cfg.agent.paths.data_root, conn, cfg.agent.paths.system_root, None,
        tier_por_fonte={}, slugs_tv=[],
        criar_supervisor=lambda fonte, *a, **k: IndexadorCanal(fonte, caminho_db),
    )
    tarefas = [gerente.rodar(list(cfg.channels.sources), parar)]

    raizes = cfg.agent.legado.raizes_efetivas()
    logger.info("Lupa Leitor %s — raízes do legado: %s", __version__, [str(r) for r in raizes] or "nenhuma encontrada")
    descobertos: list[dict] = []

    async def atualizar_descobertos() -> None:
        while not parar.is_set():
            try:
                descobertos[:] = para_heartbeat(await asyncio.to_thread(descobrir, raizes))
            except Exception:
                logger.exception("descoberta de canais falhou")
            try:
                await asyncio.wait_for(parar.wait(), timeout=INTERVALO_DESCOBERTA_S)
            except TimeoutError:
                pass

    if cfg.agent.lupa is not None:
        estado = EstadoConfig()

        def extras() -> dict:
            return {
                "agente": AGENTE,
                "agent_version": __version__,
                "disco_acervo": _disco(disco_das_gravacoes(raizes, descobertos)),
                "descobertos": list(descobertos),
            }

        tarefas += [
            atualizar_descobertos(),
            executar_loop_cortes(cfg, conn, parar),
            executar_loop_heartbeat(cfg, conn, gerente.estados, parar,
                                    estado_config=estado.para_heartbeat, extras=extras),
            executar_loop_config(cfg, gerente, caminho_canais, estado, parar, modelo=CanaisConfig),
        ]
    else:
        logger.warning("sem [lupa] no leitor.toml — o leitor indexa e serve vídeo, mas não fala com a Lupa")

    servidores = []
    try:
        servidores = iniciar_servidores(ContextoServidor(config=cfg, caminho_catalogo=caminho_db), handler=HandlerLeitor)
        for srv in servidores:
            logger.info("HTTP do leitor em http://%s:%s/v1/", *srv.server_address[:2])
        await asyncio.gather(*tarefas)
    finally:
        encerrar_servidores(servidores)
        conn.close()
    if not parar.is_set():
        # 0.1.16: o leitor parou sem ninguém pedir. Sai com erro: no Windows, o WinSW só pede a recuperação
        # (reiniciar) quando o código de saída não é 0; com 0, o serviço ficava parado.
        logger.error("o leitor parou sem pedido de parada; saindo com erro para o Windows reiniciar o serviço")
        return 1
    logger.info("parado.")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="lupa-leitor", description="Lupa Leitor — lê as gravações do legado (SMI) e entrega à Lupa.")
    parser.add_argument("--version", action="version", version=f"lupa-leitor {__version__}")
    sub = parser.add_subparsers(dest="comando", required=True)
    p_run = sub.add_parser("run", help="Indexa as pastas do legado, serve o Estúdio e corta clipes.")
    p_run.add_argument("--config")
    p_run.add_argument("--canais")
    p_desc = sub.add_parser("descobrir", help="Lista os canais encontrados nas pastas do legado (JSON).")
    p_desc.add_argument("--config")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    caminho_config = _caminho(args.config, NOME_ARQUIVO_LEITOR)
    caminho_canais = _caminho(getattr(args, "canais", None), NOME_ARQUIVO_CANAIS)
    try:
        cfg = ConfigLeitor.load(caminho_config, caminho_canais)
    except ConfigError as exc:
        print(f"Erro: {exc}", file=sys.stderr)
        return 1

    if args.comando == "descobrir":
        achados = para_heartbeat(descobrir(cfg.agent.legado.raizes_efetivas()))
        print(json.dumps(achados, ensure_ascii=False, indent=2))
        return 0
    return asyncio.run(_rodar(cfg, caminho_canais))


if __name__ == "__main__":
    raise SystemExit(main())
