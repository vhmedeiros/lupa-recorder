"""Conexão SQLite do catálogo — WAL, `synchronous=FULL`, no SSD (`system_root`, não
`data_root` — plano §1.4). O catálogo é redundante por construção, nunca fonte única: como
`-strftime 1` já põe o timestamp no nome do arquivo, dá pra reconstruir tudo a partir do
filesystem se o banco corromper (`catalog/recover.py`).

Schema evolui por **migração de verdade** (`PRAGMA user_version`, mecanismo nativo do
SQLite), não só `CREATE TABLE IF NOT EXISTS` — achado ao vivo (2026-08-28): um catálogo
criado antes da coluna `hold_until` existir nunca ganhava ela, porque `IF NOT EXISTS` não
altera tabela que já existe. Cada entrada de `MIGRACOES` é aplicada uma vez, em ordem, e
nunca mais — editar uma migração antiga depois que alguém já rodou é o mesmo erro que
editar uma migration do Django já aplicada em produção.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

MIGRACOES: list[str] = [
    # 1 — schema inicial (plano §1.4): segment, day, event, outbox.
    """
    CREATE TABLE IF NOT EXISTS segment (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        source_slug TEXT NOT NULL,
        path TEXT NOT NULL,
        started_at TEXT NOT NULL,
        duration_ms INTEGER,
        bytes INTEGER NOT NULL,
        state TEXT NOT NULL CHECK (state IN ('ready', 'partial', 'purged')),
        archive_profile TEXT NOT NULL DEFAULT 'copy',
        has_thumbnails INTEGER NOT NULL DEFAULT 0,
        sha256 TEXT,
        created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
        UNIQUE (source_slug, started_at)
    );
    CREATE INDEX IF NOT EXISTS idx_segment_source_started ON segment (source_slug, started_at);
    CREATE INDEX IF NOT EXISTS idx_segment_state ON segment (state);

    CREATE TABLE IF NOT EXISTS day (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        source_slug TEXT NOT NULL,
        date TEXT NOT NULL,
        covered_seconds INTEGER NOT NULL DEFAULT 0,
        updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
        UNIQUE (source_slug, date)
    );

    CREATE TABLE IF NOT EXISTS event (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        source_slug TEXT,
        kind TEXT NOT NULL,
        message TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
    );
    CREATE INDEX IF NOT EXISTS idx_event_created ON event (created_at);

    -- Fila de metadata a enviar pra Lupa — sem consumidor até a Fase 2, schema nasce aqui
    -- de propósito (plano §1.4: "pra não migrar depois").
    CREATE TABLE IF NOT EXISTS outbox (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        kind TEXT NOT NULL,
        payload TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
    );
    """,
    # 2 — hold_until em segment (sub-etapa 1.5): protege contra o GC. "Clipado"/"com
    # menção" são conceito de Fase 2/3 (servidor); localmente só existe esse hold manual,
    # gancho pro "sob relato de falha do operador" que ainda não tem UI nenhuma.
    "ALTER TABLE segment ADD COLUMN hold_until TEXT;",
    # 3 — remove `day` (achado de campo 01/12/2026): nenhum código escrevia nela. A cobertura
    # do dia sai da própria `segment` (agora com `duration_ms` medido na promoção) e quem
    # guarda a capa do dia é a Lupa (`CaptureDay`, plano §11.2), não o agente.
    "DROP TABLE IF EXISTS day;",
    # 4 — fatias de cada segmento (MVP 20/12, achado em produção 01/12/2026): JSON
    # `[[byte_offset, segundos], ...]` com os pontos de corte em quadro-chave a cada ~6 s. A
    # playlist entrega o segmento de 4 min em pedaços (#EXT-X-BYTERANGE) — o player baixa ~1,7 MB
    # para começar a tocar ou depois de um clique, em vez dos 67 MB do arquivo inteiro.
    "ALTER TABLE segment ADD COLUMN fatias TEXT;",
    # 5 — defeitos no conteúdo do bloco (0.3.9, capture/conteudo.py): JSON
    # `{"mudo": s, "preto": s, "parado": s}`. NULL = ainda não analisado (ou rádio do leitor).
    "ALTER TABLE segment ADD COLUMN conteudo TEXT;",
]


def _aplicar_migracoes(conn: sqlite3.Connection) -> None:
    versao_atual = conn.execute("PRAGMA user_version").fetchone()[0]
    for indice, sql in enumerate(MIGRACOES[versao_atual:], start=versao_atual):
        conn.executescript(sql)
        conn.execute(f"PRAGMA user_version = {indice + 1}")


def conectar(caminho_db: Path) -> sqlite3.Connection:
    caminho_db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(caminho_db, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=FULL")
    conn.execute("PRAGMA foreign_keys=ON")
    _aplicar_migracoes(conn)
    return conn


def conectar_leitura(caminho_db: Path) -> sqlite3.Connection:
    """Conexão só-leitura, sem migração e sem criar arquivo — para o servidor HTTP
    (sub-etapa 1.7), que abre uma conexão curta por request num thread próprio (SQLite
    não é thread-safe entre conexões compartilhadas). Quem chama garante que o arquivo
    existe; o `run` já rodou `conectar()` e aplicou o schema. `PRAGMA query_only` é a
    trava: nem o servidor nem um bug nele conseguem escrever no catálogo da captura.
    """
    if not caminho_db.exists():
        raise FileNotFoundError(caminho_db)
    conn = sqlite3.connect(caminho_db, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=ON")
    return conn
