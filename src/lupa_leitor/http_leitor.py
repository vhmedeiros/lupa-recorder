"""HTTP do Lupa Leitor: o mesmo servidor do gravador (assinatura, CORS, `/v1/day`, health), com
duas diferenças — os blocos do legado são MP4/MP3, não `.ts`:

- a playlist do dia lista **pedaços de ~6 s com URL própria** (`/v1/fatia/<canal>/<dia>/<hhmmss>/<ms>.ts`),
  cortados nos quadros-chave indexados (`indexador.py`);
- cada pedaço é gerado **na hora** a partir do arquivo original:
  `ffmpeg -ss <t0> -i bloco.mp4 -t <dur> -c copy -output_ts_offset <t0> -f mpegts` (~30–40 ms; o
  relógio deslocado mantém os pedaços contínuos dentro do bloco). Cache curto em disco, com teto.

Prova (F0, 01/12/2026): hls.js 1.7.4 em WebKit e Firefox — salto no segundo exato (±2 quadros,
mesmo com quadro-chave a cada 10 s), virada entre pedaços e entre blocos sem travar, MP3 idem.
"""

from __future__ import annotations

import json
import logging
import re
import shutil
import subprocess
import threading
from datetime import date, datetime
from pathlib import Path

from lupa_recorder.catalog.models import SegmentState, listar_segmentos_do_dia
from lupa_recorder.ferramentas import localizar
from lupa_recorder.http.app import ContextoServidor, _HandlerHttp
from lupa_recorder.http.playlist import EntradaSegmento, montar_playlist

logger = logging.getLogger(__name__)

ROTA_FATIA = re.compile(r"^/v1/fatia/([a-z0-9-]+)/(\d{4}-\d{2}-\d{2})/(\d{6})/(\d{1,9})\.ts$")
CACHE_MAX_BYTES = 2 * 1024**3  # teto do cache de pedaços (limpo do mais antigo)
_trava_cache = threading.Lock()


def cortes_do_segmento(fatias_json: str | None, duracao_s: float) -> list[tuple[float, float]]:
    """[(início, duração)] dos pedaços de um bloco (formato do leitor: {"cortes_s": [...]})."""
    try:
        dados = json.loads(fatias_json) if fatias_json else {}
    except ValueError:
        dados = {}
    cortes = dados.get("cortes_s") if isinstance(dados, dict) else None
    if not cortes:
        return [(0.0, duracao_s)]
    pedacos = []
    for i, t0 in enumerate(cortes):
        t1 = cortes[i + 1] if i + 1 < len(cortes) else duracao_s
        if t1 > t0:
            pedacos.append((float(t0), round(t1 - t0, 3)))
    return pedacos or [(0.0, duracao_s)]


def comando_fatia(ffmpeg: str, arquivo: Path, t0: float, dur: float, saida: Path) -> list[str]:
    return [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
            "-ss", f"{t0:.3f}", "-i", str(arquivo), "-t", f"{dur:.3f}", "-map", "0", "-c", "copy",
            "-output_ts_offset", f"{t0:.3f}", "-f", "mpegts", str(saida)]


def limpar_cache(pasta: Path, teto: int = CACHE_MAX_BYTES) -> None:
    try:
        arquivos = sorted((f for f in pasta.rglob("*.ts") if f.is_file()), key=lambda f: f.stat().st_mtime)
    except OSError:
        return
    total = sum(f.stat().st_size for f in arquivos)
    for f in arquivos:
        if total <= teto:
            break
        total -= f.stat().st_size
        f.unlink(missing_ok=True)


class HandlerLeitor(_HandlerHttp):
    server_version = "lupa-leitor"

    @property
    def pasta_cache(self) -> Path:
        return self.ctx.config.agent.paths.system_root / "cache-fatias"

    def _despachar_get(self, caminho: str, params: dict[str, str], query_bruta: str) -> None:
        if m := ROTA_FATIA.match(caminho):
            slug, data_iso, hhmmss, ms = m.groups()
            if self._auth_escopo_ok(slug, data_iso, params):
                self._rota_fatia(slug, data_iso, hhmmss, int(ms))
            return
        return super()._despachar_get(caminho, params, query_bruta)

    def _segmentos(self, slug: str, data_iso: str):
        conn = self.ctx.abrir_catalogo()
        if conn is None:
            return []
        try:
            return [s for s in listar_segmentos_do_dia(conn, slug, data_iso) if s.state != SegmentState.purged]
        finally:
            conn.close()

    def _rota_play(self, slug: str, data_iso: str, query_bruta: str) -> None:
        fonte = self.ctx.fonte(slug)
        if fonte is None:
            return self._erro(404, f"fonte {slug!r} não cadastrada")
        entradas = []
        for seg in self._segmentos(slug, data_iso):
            hhmmss = seg.started_at.split("T")[1][:8].replace(":", "")
            duracao = (seg.duration_ms or fonte.segment_seconds * 1000) / 1000
            pedacos = [
                (t0, dur, f"../../fatia/{slug}/{data_iso}/{hhmmss}/{round(t0 * 1000)}.ts?{query_bruta}")
                for t0, dur in cortes_do_segmento(seg.fatias, duracao)
            ]
            entradas.append(EntradaSegmento(
                started_at=datetime.fromisoformat(seg.started_at).astimezone(),
                url="", duration_ms=seg.duration_ms, pedacos_url=pedacos,
            ))
        dia_corrente = data_iso == date.today().isoformat()
        m3u8 = montar_playlist(entradas, dia_corrente=dia_corrente, segment_seconds=fonte.segment_seconds)
        self._corpo(m3u8.encode(), "application/vnd.apple.mpegurl")

    def _rota_fatia(self, slug: str, data_iso: str, hhmmss: str, ms: int) -> None:
        seg = next((s for s in self._segmentos(slug, data_iso)
                    if s.started_at.split("T")[1][:8].replace(":", "") == hhmmss), None)
        if seg is None or not Path(seg.path).is_file():
            return self._erro(404, "bloco não encontrado (o legado pode ter apagado)")
        duracao = (seg.duration_ms or 0) / 1000
        pedaco = next(((t0, dur) for t0, dur in cortes_do_segmento(seg.fatias, duracao) if round(t0 * 1000) == ms), None)
        if pedaco is None:
            return self._erro(404, "pedaço desconhecido")
        alvo = self.pasta_cache / slug / data_iso / hhmmss / f"{ms}.ts"
        if not alvo.is_file():
            ffmpeg = localizar("ffmpeg")
            if not ffmpeg:
                return self._erro(503, "ffmpeg não encontrado no leitor")
            alvo.parent.mkdir(parents=True, exist_ok=True)
            temporario = alvo.with_suffix(f".{threading.get_ident()}.parcial")
            r = subprocess.run(comando_fatia(ffmpeg, Path(seg.path), pedaco[0], pedaco[1], temporario),
                               capture_output=True, text=True, timeout=60)
            if r.returncode != 0 or not temporario.is_file():
                temporario.unlink(missing_ok=True)
                logger.warning("pedaço %s/%s/%s/%s falhou: %s", slug, data_iso, hhmmss, ms, r.stderr[-300:])
                return self._erro(500, "não consegui gerar o pedaço")
            temporario.replace(alvo)
            with _trava_cache:
                limpar_cache(self.pasta_cache)
        self._servir_arquivo(alvo, "video/mp2t")

    def _rota_health(self) -> None:
        problemas = list(self.ctx.config.validate_environment())
        if not localizar("ffmpeg") or not localizar("ffprobe"):
            problemas.append("ffmpeg/ffprobe não encontrado")
        self._json({"status": "ok" if not problemas else "degraded", "agente": "lupa-leitor",
                    "problemas": problemas, "uptime_s": self._uptime()}, status=200 if not problemas else 503)

    def _rota_status(self) -> None:
        sistema = shutil.disk_usage(self.ctx.config.agent.paths.system_root)
        self._json({"agente": "lupa-leitor", "uptime_s": self._uptime(),
                    "volumes": {"system": {"total": sistema.total, "usado": sistema.used, "livre": sistema.free}},
                    "fontes": [{"slug": c.slug, "kind": str(c.kind), "pasta": c.pasta}
                               for c in self.ctx.config.channels.sources]})


def contexto(config, caminho_catalogo: Path) -> ContextoServidor:
    return ContextoServidor(config=config, caminho_catalogo=caminho_catalogo)
