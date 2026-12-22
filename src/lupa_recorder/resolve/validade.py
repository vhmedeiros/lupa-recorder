"""Quando o link vence (0.3.34, E4 do plano de renovação de link).

Muitos links de CDN trazem a validade legível: `?exp=1797…`, `?Expires=…` (CloudFront), `hdnts=exp=…~`
(Akamai), um JWT com `exp`, ou `/expire/<epoch>/` no caminho (YouTube). Lida a validade, a próxima
renovação fica para 30 min antes; sem ela, vale o `refresh_interval_seconds` do canal.
"""

from __future__ import annotations

import base64
import json
import re
from urllib.parse import parse_qsl, unquote, urlsplit

# epoch em segundos entre 2020 e 2100; em milissegundos, convertido
_MIN, _MAX = 1_577_836_800, 4_102_444_800
_PARAMETROS = {"exp", "expires", "expire", "expira", "expiry", "e"}
_HDNTS = re.compile(r"(?:^|~)exp=(\d{10,13})")
_CAMINHO = re.compile(r"/expires?/(\d{10,13})(?:/|$)")
_JWT = re.compile(r"[A-Za-z0-9_-]{8,}\.([A-Za-z0-9_-]{8,})\.[A-Za-z0-9_-]{8,}")


def _epoch(texto: str) -> float | None:
    try:
        valor = int(texto)
    except (TypeError, ValueError):
        return None
    if valor > _MAX * 10:
        valor //= 1000
    return float(valor) if _MIN <= valor <= _MAX else None


def _exp_do_jwt(texto: str) -> float | None:
    m = _JWT.search(texto)
    if not m:
        return None
    meio = m.group(1)
    try:
        dados = json.loads(base64.urlsafe_b64decode(meio + "=" * (-len(meio) % 4)))
    except (ValueError, UnicodeDecodeError):
        return None
    return _epoch(str(dados.get("exp"))) if isinstance(dados, dict) else None


def ler_validade(url: str) -> float | None:
    """Epoch (s) em que o link vence, ou None se não der para saber. Vários candidatos: o menor."""
    try:
        partes = urlsplit(url or "")
    except ValueError:
        return None
    achados: list[float] = []
    for chave, valor in parse_qsl(partes.query, keep_blank_values=True):
        valor = unquote(valor)
        if chave.lower() in _PARAMETROS and (e := _epoch(valor)):
            achados.append(e)
        if chave.lower() in ("hdnts", "hdntl", "__token__") and (m := _HDNTS.search(valor)):
            if e := _epoch(m.group(1)):
                achados.append(e)
        if e := _exp_do_jwt(valor):
            achados.append(e)
    if (m := _CAMINHO.search(partes.path)) and (e := _epoch(m.group(1))):
        achados.append(e)
    if e := _exp_do_jwt(partes.path):
        achados.append(e)
    return min(achados) if achados else None


# ── link com cara de token (0.3.35, E4b) ──
# ESPELHO de `Lupa/src/apps/recorders/services/links.py` (`parece_token`): a Lupa recusa (422) gravar
# como link fixo o que tiver cara de token, porque ele vence. Mudou lá, mude aqui.
PARAMETROS_DE_TOKEN = {
    "token", "tok", "exp", "expires", "expire", "expira", "expiry", "signature", "sig", "hdnts", "hdntl",
    "auth", "auth_key", "authkey", "wmsauthsign", "jwt", "policy", "key-pair-id", "x-amz-signature",
    "x-amz-credential", "hash", "nimblesessionid", "sessionid", "session", "secure",
}
_JWT_INTEIRO = re.compile(r"[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}")
_CAMINHO_TOKEN = re.compile(r"/(expire|expires|token|hdnts)[/=]", re.IGNORECASE)


def parece_token(url: str) -> bool:
    partes = urlsplit(url or "")
    for chave, valor in parse_qsl(partes.query, keep_blank_values=True):
        if chave.lower() in PARAMETROS_DE_TOKEN or _JWT_INTEIRO.search(valor):
            return True
    return bool(_CAMINHO_TOKEN.search(partes.path) or _JWT_INTEIRO.search(partes.path))
