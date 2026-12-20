"""Heartbeat para a Lupa — `POST /api/recorders/me/heartbeat` a cada 60 s (MVP 20/12, A3).

Por que existe (achados de campo de 01/12/2026): o servidor de casa ficou desligado de 14/10 a
01/12 e a fonte do YouTube ficou 3 meses parada — sem ninguém saber. Com o heartbeat, o vigia
da Lupa alerta gravador offline (>5 min) e fonte parada (>15 min).

O payload espelha o `channels.yaml` (a Lupa cria as fontes que não conhecia). Falha de rede
nunca afeta a captura: o loop só loga e tenta de novo no próximo ciclo. Stdlib pura (urllib)
— o agente não ganha dependência por causa disso.
"""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
import sqlite3
import subprocess
import urllib.error
import urllib.request
from collections.abc import Callable
from datetime import date, datetime
from importlib.metadata import PackageNotFoundError, version

from lupa_recorder import __version__
from lupa_recorder.config import Config
from lupa_recorder.ferramentas import localizar
from lupa_recorder.health.checks import _parsear_offset_chrony, chrony_sincronizado

logger = logging.getLogger(__name__)

TIMEOUT_S = 15


def _versao_ytdlp() -> str:
    try:
        return version("yt-dlp")
    except PackageNotFoundError:
        return ""


def _versao_ffmpeg() -> str:
    ffmpeg = localizar("ffmpeg")
    if not ffmpeg:
        return ""
    try:
        saida = subprocess.run([ffmpeg, "-version"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return ""
    primeira = saida.stdout.splitlines()[0] if saida.stdout else ""
    return primeira.removeprefix("ffmpeg version ").split(" Copyright")[0][:120]


def _offset_relogio_ms() -> int | None:
    chronyc = shutil.which("chronyc")
    if not chronyc:
        return None
    try:
        saida = subprocess.run([chronyc, "tracking"], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    if not chrony_sincronizado(saida.stdout):
        return None  # 0.3.29: "não sincronizado" não é "0 ms"; a Lupa mostra "—"
    offset = _parsear_offset_chrony(saida.stdout)
    return None if offset is None else round(offset * 1000)


def _disco(caminho) -> dict | None:
    try:
        uso = shutil.disk_usage(caminho)
    except OSError:
        return None
    return {"total": uso.total, "usado": uso.used}


def _iso_com_fuso(started_at: str | None) -> str | None:
    """O catálogo guarda hora local sem fuso (`2026-12-01T13:04:00`) — a Lupa precisa do
    instante absoluto."""
    if not started_at:
        return None
    return datetime.fromisoformat(started_at).astimezone().isoformat()


def montar_payload(
    cfg: Config,
    conn: sqlite3.Connection | None,
    estados: dict[str, str],
    *,
    versao_ffmpeg: str = "",
    offset_ms: int | None = None,
    hoje: str | None = None,
    estado_config: dict | None = None,
    extras: dict | None = None,
    saude: dict | None = None,
    links: dict | None = None,
) -> dict:
    hoje = hoje or date.today().isoformat()
    fontes = []
    for fonte in cfg.channels.sources:
        ultimo, n_hoje = None, 0
        if conn is not None:
            linha = conn.execute(
                "SELECT MAX(started_at), "
                "SUM(CASE WHEN started_at LIKE ? THEN 1 ELSE 0 END) "
                "FROM segment WHERE source_slug = ? AND state != 'purged'",
                (f"{hoje}T%", fonte.slug),
            ).fetchone()
            ultimo, n_hoje = linha[0], linha[1] or 0
        fontes.append(
            {
                "slug": fonte.slug,
                "kind": str(fonte.kind),
                "protocol": str(fonte.protocol),
                "archive_profile": fonte.archive_profile,
                "estado": estados.get(fonte.slug, ""),
                "ultimo_segmento_em": _iso_com_fuso(ultimo),
                "segmentos_hoje": n_hoje,
                # config completa (0.3.0): a Lupa importa as fontes do YAML local para a tela
                # de Gravadores, e mostra o que a máquina está usando de fato.
                "config": fonte.model_dump(mode="json", exclude_none=True),
                # 0.3.8: reinícios, paradas forçadas e último erro (sync/saude.py)
                **({"problemas": saude["fontes"].get(fonte.slug)} if saude else {}),
                # 0.3.32: situação do link renovável (renovado em, próxima, falhas), sem o link
                **({"link": links[fonte.slug]} if links and fonte.slug in links else {}),
            }
        )
    paths = cfg.agent.paths
    return {
        "agent_version": __version__,
        "ytdlp_version": _versao_ytdlp(),
        "ffmpeg_version": versao_ffmpeg,
        "clock_offset_ms": offset_ms,
        "disco_sistema": _disco(paths.system_root),
        "disco_acervo": _disco(paths.data_root),
        "fontes": fontes,
        **(estado_config or {"config_versao": None, "config_erro": ""}),
        "agente": "lupa-recorder",
        **({"saude": {k: v for k, v in saude.items() if k != "fontes"}} if saude else {}),
        # o Lupa Leitor sobrescreve: agente/agent_version próprios, disco do legado, descobertos
        **(extras or {}),
    }


def enviar(url_base: str, chave: str, payload: dict, *, abrir=urllib.request.urlopen) -> dict:
    req = urllib.request.Request(
        f"{url_base}/api/recorders/me/heartbeat",
        data=json.dumps(payload).encode(),
        headers={
            "Content-Type": "application/json",
            "X-Recorder-Key": chave,
            "User-Agent": f"lupa-recorder/{__version__}",
        },
        method="POST",
    )
    with abrir(req, timeout=TIMEOUT_S) as resp:
        return json.loads(resp.read() or b"{}")


async def executar_loop(
    cfg: Config,
    conn: sqlite3.Connection | None,
    estados: Callable[[], dict[str, str]],
    stop_event: asyncio.Event,
    *,
    enviar_fn=enviar,
    sleep=asyncio.sleep,
    estado_config: Callable[[], dict] | None = None,
    extras: Callable[[], dict] | None = None,
    saude=None,
    links: Callable[[], dict] | None = None,
) -> None:
    """`saude`: um `ColetorDeSaude` (só o gravador passa; o leitor não)."""
    lupa = cfg.agent.lupa
    if lupa is None:
        logger.info("heartbeat desligado: sem seção [lupa] no agent.toml")
        return
    versao_ffmpeg = await asyncio.to_thread(_versao_ffmpeg)
    falhas_seguidas = 0
    while not stop_event.is_set():
        try:
            offset = await asyncio.to_thread(_offset_relogio_ms)
            dados_saude = None
            if saude is not None:
                try:
                    dados_saude = await saude.coletar(conn)
                except Exception:
                    # sem a saúde o heartbeat ainda vai: é ele que diz à Lupa que a máquina está viva
                    logger.exception("heartbeat: não consegui medir a saúde do gravador")
            payload = montar_payload(
                cfg, conn, estados(), versao_ffmpeg=versao_ffmpeg, offset_ms=offset,
                estado_config=estado_config() if estado_config else None,
                extras=extras() if extras else None, saude=dados_saude,
                links=links() if links else None,
            )
            await asyncio.to_thread(enviar_fn, lupa.url, lupa.recorder_key, payload)
            if falhas_seguidas:
                logger.info("heartbeat: Lupa voltou a responder (após %d falha(s))", falhas_seguidas)
            falhas_seguidas = 0
        except (urllib.error.URLError, OSError, ValueError) as exc:
            falhas_seguidas += 1
            # 401 = chave errada/revogada — vale avisar sempre; rede fora, só de vez em quando.
            if falhas_seguidas == 1 or falhas_seguidas % 30 == 0 or getattr(exc, "code", None) == 401:
                logger.warning("heartbeat falhou (%d seguida(s)): %s", falhas_seguidas, exc)
        except Exception:
            falhas_seguidas += 1
            logger.exception("heartbeat: erro inesperado")
        await _dormir_ou_parar(sleep, lupa.intervalo_heartbeat_s, stop_event)


async def _dormir_ou_parar(sleep, segundos: float, stop_event: asyncio.Event) -> None:
    parar = asyncio.ensure_future(stop_event.wait())
    dormir = asyncio.ensure_future(sleep(segundos))
    try:
        await asyncio.wait({parar, dormir}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for t in (parar, dormir):
            if not t.done():
                t.cancel()
