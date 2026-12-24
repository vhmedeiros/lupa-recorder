"""Saúde do gravador para a tela Gravadores da Lupa (0.3.8).

Vai junto com o heartbeat, a cada 60 s, na chave `saude`:

- `maquina`: processador, memória e desde quando o serviço está ligado;
- `acervo`: blocos incompletos, quarentena, miniaturas, catálogo e eventos guardados;
- `doctor`: o resultado da última checagem da máquina (o timer roda o `doctor`);
- `fontes`: por canal, reinícios e paradas forçadas nas últimas 24 h, o último erro, o último aviso do
  ffmpeg, os defeitos no conteúdo (0.3.9: mudo, preto ou parado há 3 blocos ou mais) e desde quando
  grava sem cair (`rodando_desde`, 0.3.48).

Só o gravador (Linux) manda isto; o leitor do Windows não usa este módulo. Sem `/proc`, os
números da máquina vão vazios (`None`), nunca dão erro.

Nada de link vai para a Lupa: endereços nas mensagens de erro viram só `esquema://host/…`.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import sqlite3
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

# Endereço numa mensagem de erro: guarda só o esquema e o servidor. Caminho e parâmetros podem ter
# token, e `usuário:senha@` antes do servidor é senha mesmo — nada disso vai para a Lupa.
_LINK = re.compile(r"\b([a-z][a-z0-9+.-]*)://(?:[^/\s@]*@)?([^/\s?#'\"@]+)[^\s'\"]*", re.IGNORECASE)
TAMANHO_MAXIMO_ERRO = 300
# Eventos que explicam por que um canal parou (o `restart` só diz que parou).
TIPOS_DE_ERRO = ("fonte_indisponivel", "erro_inesperado", "watchdog")
# Defeito no conteúdo (0.3.9): o bloco conta como defeituoso com 90% dele mudo, preto ou parado, e
# o canal só é avisado com 3 blocos seguidos assim (~12 min). Uma pausa de 12 s não é defeito.
DEFEITO_FRACAO = 0.9
DEFEITO_BLOCOS = 3
BLOCOS_OLHADOS = 360  # 24 h de blocos de 4 min: "há quanto tempo" vai até um dia
MEDIR_ARQUIVOS_A_CADA_S = 600  # quarentena e miniaturas: percorrer pastas não precisa ser a cada minuto


def sem_links(texto: str) -> str:
    return _LINK.sub(r"\1://\2/…", texto.strip())[:TAMANHO_MAXIMO_ERRO]


def _utc(horario: datetime) -> str:
    return horario.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S")


# ── máquina ───────────────────────────────────────────────────────────────────


class MedidorCpu:
    """Uso do processador entre duas medições, lido de `/proc/stat`. A 1ª medição só guarda
    o ponto de partida e devolve `None`."""

    def __init__(self, arquivo: Path = Path("/proc/stat")) -> None:
        self.arquivo = arquivo
        self._anterior: tuple[int, int] | None = None

    def medir(self) -> float | None:
        try:
            campos = [int(x) for x in self.arquivo.read_text().splitlines()[0].split()[1:]]
        except (OSError, ValueError, IndexError):
            return None
        ocioso = campos[3] + (campos[4] if len(campos) > 4 else 0)  # idle + iowait
        total = sum(campos[:8])  # sem guest: já está contado em user/nice
        anterior, self._anterior = self._anterior, (total, ocioso)
        if anterior is None or total <= anterior[0]:
            return None
        return round(100 * (1 - (ocioso - anterior[1]) / (total - anterior[0])), 1)


def memoria(arquivo: Path = Path("/proc/meminfo")) -> tuple[float, int] | None:
    """`(porcentagem em uso, total em bytes)`."""
    try:
        valores = {}
        for linha in arquivo.read_text().splitlines():
            nome, _, resto = linha.partition(":")
            valores[nome] = int(resto.split()[0]) * 1024
        total, livre = valores["MemTotal"], valores["MemAvailable"]
    except (OSError, ValueError, KeyError, IndexError):
        return None
    return round(100 * (total - livre) / total, 1), total


# ── disco (fora do catálogo; roda numa thread) ────────────────────────────────


def medir_arquivos(data_root: Path, system_root: Path) -> dict:
    n_quarentena = bytes_quarentena = bytes_miniaturas = 0
    for arquivo in data_root.glob("*/*/*.quarentena"):
        try:
            bytes_quarentena += arquivo.stat().st_size
            n_quarentena += 1
        except OSError:
            continue
    for arquivo in (system_root / "thumbs").rglob("*"):
        try:
            if arquivo.is_file():
                bytes_miniaturas += arquivo.stat().st_size
        except OSError:
            continue
    return {
        "quarentena": {"n": n_quarentena, "bytes": bytes_quarentena},
        "miniaturas_bytes": bytes_miniaturas,
    }


# ── catálogo (rápido; roda no laço principal, dono da conexão) ────────────────


def do_catalogo(conn: sqlite3.Connection, caminho_db: Path | None, agora: datetime | None = None) -> dict:
    agora = agora or datetime.now(UTC)
    desde = _utc(agora - timedelta(hours=24))
    n_partial, bytes_partial = conn.execute(
        "SELECT COUNT(*), COALESCE(SUM(bytes), 0) FROM segment WHERE state = 'partial'"
    ).fetchone()
    eventos = conn.execute("SELECT COUNT(*) FROM event").fetchone()[0]
    try:
        bytes_catalogo = caminho_db.stat().st_size if caminho_db else None
    except OSError:
        bytes_catalogo = None

    doctor = conn.execute(
        "SELECT created_at, message FROM event WHERE kind = 'doctor' ORDER BY id DESC LIMIT 1"
    ).fetchone()

    fontes: dict[str, dict] = {}
    for slug, tipo, n in conn.execute(
        "SELECT source_slug, kind, COUNT(*) FROM event WHERE created_at > ? AND source_slug IS NOT NULL "
        "AND kind IN ('restart', 'sigkill') GROUP BY source_slug, kind",
        (desde,),
    ):
        fonte = fontes.setdefault(slug, {"reinicios_24h": 0, "forcados_24h": 0, "ultimo_erro": None})
        fonte["reinicios_24h" if tipo == "restart" else "forcados_24h"] = n
    marcas = ",".join("?" * len(TIPOS_DE_ERRO))
    for slug, tipo, mensagem, em in conn.execute(
        f"SELECT source_slug, kind, message, MAX(created_at) FROM event WHERE created_at > ? "
        f"AND source_slug IS NOT NULL AND kind IN ({marcas}) GROUP BY source_slug",
        (desde, *TIPOS_DE_ERRO),
    ):
        fonte = fontes.setdefault(slug, {"reinicios_24h": 0, "forcados_24h": 0, "ultimo_erro": None})
        fonte["ultimo_erro"] = {"em": em, "tipo": tipo, "texto": sem_links(mensagem)}

    return {
        "acervo": {
            "partial": {"n": n_partial, "bytes": bytes_partial},
            "catalogo_bytes": bytes_catalogo,
            "eventos": eventos,
        },
        "doctor": {"em": doctor[0], "resumo": doctor[1]} if doctor else None,
        "fontes": fontes,
    }


# ── defeitos no conteúdo ──


def _iso(started_at: str) -> str:
    return datetime.fromisoformat(started_at).astimezone().isoformat()


def defeitos_do_canal(blocos: list[tuple[str, int, str]]) -> list[dict]:
    """`blocos`: `(started_at, duration_ms, conteudo)` do mais novo para o mais antigo, só os já
    analisados. Devolve os defeitos que duram desde o bloco mais novo há `DEFEITO_BLOCOS` ou mais.
    Imagem preta também é parada; aí só "preto" vai, que diz mais."""
    analisados = []
    for started_at, duracao_ms, texto in blocos:
        try:
            analisados.append((started_at, duracao_ms / 1000, json.loads(texto)))
        except (TypeError, ValueError, ZeroDivisionError):
            continue
    defeitos = []
    for tipo in ("mudo", "preto", "parado"):
        seguidos, desde = 0, None
        for started_at, duracao_s, medida in analisados:
            valor = medida.get(tipo)
            if valor is None or not duracao_s or valor < DEFEITO_FRACAO * duracao_s:
                break
            seguidos, desde = seguidos + 1, started_at
        if seguidos >= DEFEITO_BLOCOS:
            defeitos.append({"tipo": tipo, "desde": _iso(desde), "blocos": seguidos})
    if any(d["tipo"] == "preto" for d in defeitos):
        defeitos = [d for d in defeitos if d["tipo"] != "parado"]
    return defeitos


def defeitos(conn: sqlite3.Connection) -> dict[str, list[dict]]:
    por_canal: dict[str, list] = {}
    for slug, started_at, duracao_ms, texto in conn.execute(
        "SELECT source_slug, started_at, duration_ms, conteudo FROM ("
        " SELECT *, ROW_NUMBER() OVER (PARTITION BY source_slug ORDER BY started_at DESC) AS n"
        " FROM segment WHERE conteudo IS NOT NULL AND state != 'purged'"
        ") WHERE n <= ? ORDER BY source_slug, started_at DESC",
        (BLOCOS_OLHADOS,),
    ):
        por_canal.setdefault(slug, []).append((started_at, duracao_ms, texto))
    return {slug: d for slug, blocos in por_canal.items() if (d := defeitos_do_canal(blocos))}


# ── tudo junto ────────────────────────────────────────────────────────────────


class ColetorDeSaude:
    def __init__(
        self, data_root: Path, system_root: Path, caminho_db: Path | None, *, relogio=time.monotonic, avisos=None,
        rodando_desde=None,
    ) -> None:
        self.data_root, self.system_root, self.caminho_db = data_root, system_root, caminho_db
        self._avisos = avisos  # callable: {slug: último aviso do ffmpeg} (gerente de canais)
        self._rodando_desde = rodando_desde  # callable: {slug: ISO} (0.3.48, gerente de canais)
        self.cpu = MedidorCpu()
        self.ligado_desde = datetime.now(UTC)
        self._relogio = relogio
        self._arquivos: dict | None = None
        self._arquivos_em = 0.0

    async def coletar(self, conn: sqlite3.Connection | None) -> dict:
        if self._arquivos is None or self._relogio() - self._arquivos_em > MEDIR_ARQUIVOS_A_CADA_S:
            self._arquivos = await asyncio.to_thread(medir_arquivos, self.data_root, self.system_root)
            self._arquivos_em = self._relogio()
        catalogo = do_catalogo(conn, self.caminho_db) if conn is not None else {"acervo": {}, "doctor": None, "fontes": {}}
        fontes = catalogo["fontes"]
        vazio = {"reinicios_24h": 0, "forcados_24h": 0, "ultimo_erro": None}
        if conn is not None:
            for slug, lista in defeitos(conn).items():
                fontes.setdefault(slug, dict(vazio))["defeitos"] = lista
        for slug, aviso in (self._avisos() if self._avisos else {}).items():
            fontes.setdefault(slug, dict(vazio))["ultimo_aviso"] = aviso
        for slug, desde in (self._rodando_desde() if self._rodando_desde else {}).items():
            fontes.setdefault(slug, dict(vazio))["rodando_desde"] = desde
        mem = memoria()
        return {
            "maquina": {
                "cpu_pct": self.cpu.medir(),
                "cpus": os.cpu_count(),
                "memoria_pct": mem[0] if mem else None,
                "memoria_total": mem[1] if mem else None,
                "ligado_desde": self.ligado_desde.isoformat(),
            },
            "acervo": {**catalogo["acervo"], **self._arquivos},
            "doctor": catalogo["doctor"],
            "fontes": fontes,
        }
