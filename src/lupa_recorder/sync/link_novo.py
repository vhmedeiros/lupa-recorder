"""Avisa a Lupa do link novo de uma rádio que mudou de servidor (0.3.35, E4b, decisão D8).

`POST /api/recorders/me/fontes/<slug>/link` com `{url, motivo}`. A Lupa troca o link do canal, guarda o
anterior e sobe a versão da config. O gravador já trocou na memória (`GerenteDeFontes`), então a versão
nova chega sem diferença e o canal não reinicia de novo.

- 409: gravador não gerenciado pela Lupa (o `channels.yaml` manda): ele segue com o link novo até
  reiniciar; a pessoa troca no arquivo.
- 422: a Lupa recusou o link (com token, inválido). Não insiste.
- Rede ou 5xx: tenta de novo em 1, 5 e 15 min.

O link nunca vai para o log: só o servidor.
"""

from __future__ import annotations

import asyncio
import json
import logging
import urllib.error
import urllib.request
from urllib.parse import quote, urlsplit

from lupa_recorder import __version__

logger = logging.getLogger(__name__)

ESPERAS_S = (60.0, 300.0, 900.0)
TIMEOUT_S = 15


def _servidor(url: str) -> str:
    try:
        return urlsplit(url).hostname or "?"
    except ValueError:
        return "?"


def enviar(url_base: str, chave: str, slug: str, url: str, motivo: str, *, abrir=urllib.request.urlopen) -> dict:
    req = urllib.request.Request(
        f"{url_base}/api/recorders/me/fontes/{quote(slug)}/link",
        data=json.dumps({"url": url, "motivo": motivo[:200]}).encode(),
        headers={"Content-Type": "application/json", "X-Recorder-Key": chave,
                 "User-Agent": f"lupa-recorder/{__version__}"},
        method="POST",
    )
    with abrir(req, timeout=TIMEOUT_S) as resp:
        return json.loads(resp.read() or b"{}")


async def avisar(url_base: str, chave: str, slug: str, url: str, motivo: str, *,
                 enviar_=enviar, sleep=asyncio.sleep) -> str:
    """Devolve `ok`, `nao_gerenciado`, `recusado` ou `desistiu` (para os testes e o log)."""
    for tentativa in range(len(ESPERAS_S) + 1):
        try:
            corpo = await asyncio.to_thread(enviar_, url_base, chave, slug, url, motivo)
            logger.info("fonte %s: Lupa avisada do link novo (%s, versão %s)", slug, _servidor(url), corpo.get("versao"))
            return "ok"
        except urllib.error.HTTPError as exc:
            if exc.code == 409:
                logger.warning("fonte %s: gravador não gerenciado pela Lupa; o link novo (%s) vale até reiniciar — "
                               "troque no channels.yaml", slug, _servidor(url))
                return "nao_gerenciado"
            if 400 <= exc.code < 500:
                logger.warning("fonte %s: a Lupa recusou o link novo (%s): HTTP %s", slug, _servidor(url), exc.code)
                return "recusado"
            erro = f"HTTP {exc.code}"
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            erro = type(exc).__name__
        if tentativa < len(ESPERAS_S):
            logger.warning("fonte %s: não consegui avisar a Lupa do link novo (%s); tento em %.0f s",
                           slug, erro, ESPERAS_S[tentativa])
            await sleep(ESPERAS_S[tentativa])
    logger.error("fonte %s: desisti de avisar a Lupa do link novo (%s); troque o link na tela", slug, _servidor(url))
    return "desistiu"
