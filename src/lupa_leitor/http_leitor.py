"""HTTP do Lupa Leitor: o mesmo servidor do gravador (assinatura, CORS, `/v1/day`, health), com
duas diferenças — os blocos do legado são MP4/MP3, não `.ts`:

- a playlist do dia lista **pedaços de ~6 s com URL própria** (`/v1/fatia/<canal>/<dia>/<hhmmss>/<ms>.ts`),
  cortados nos quadros-chave indexados (`indexador.py`);
- cada pedaço é gerado **na hora** a partir do arquivo original:
  `ffmpeg -ss <t0> -i bloco.mp4 -c copy -output_ts_offset <t0>`, fechado no quadro-chave seguinte
  (~30–40 ms; o relógio deslocado mantém os pedaços contínuos dentro do bloco). Cache curto em disco,
  com teto.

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
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from lupa_recorder.catalog.models import SegmentState, listar_segmentos_do_dia
from lupa_recorder.ferramentas import localizar
from lupa_recorder.http.app import ContextoServidor, _HandlerHttp
from lupa_recorder.http.dia import TrechoSegmento, resumir_dia
from lupa_recorder.http.playlist import EntradaSegmento, montar_playlist

logger = logging.getLogger(__name__)

ROTA_JPG_LEGADO = re.compile(r"^(\d{4}-\d{2}-\d{2})/legado/(\d{14})\.jpg$")
ROTA_FATIA = re.compile(r"^/v1/fatia/([a-z0-9-]+)/(\d{4}-\d{2}-\d{2})/(\d{14})/(\d{1,9})\.ts$")
CACHE_MAX_BYTES = 2 * 1024**3  # teto do cache de pedaços (limpo do mais antigo)
# 0.1.17: o salto vai 1 ms depois do corte. O corte é o quadro-chave arredondado ao milésimo
# (indexador), e os do legado têm fração de milésimo (RTSP a 90 kHz: 108,005233 vira 108,005).
# Arredondado para baixo, o `-ss` caía ANTES do quadro-chave e o ffmpeg voltava para o anterior:
# o pedaço repetia 1,2 s do anterior (40% dos pedaços da BOV06) e o hls.js, que joga fora o áudio
# repetido mas não o vídeo, deixava a voz à frente da imagem. 1 ms cobre o arredondamento (0,5 ms) e
# fica longe do quadro seguinte (33 ms a 30 fps).
FOLGA_SALTO_S = 0.001
# 0.1.18: o fim do pedaço de TV é o quadro-chave seguinte, achado pelo ffmpeg (`-f segment`), e não a
# duração (`-t`). Com quadros B, o `-t` conta pela ordem de decodificação e deixava passar o começo do
# pedaço seguinte (0,17 a 0,28 s na SPO08). O hls.js não joga fora a imagem repetida: empurra os quadros,
# e a imagem ficava 0,12 a 0,28 s atrás do som.
SOBRA_LEITURA_S = 0.6      # lê um pouco além do corte, para o quadro-chave seguinte aparecer
ANTES_DO_CORTE_S = 0.02    # procura o quadro-chave a partir daqui (meio quadro a 25 fps)
# O mpegts empurra o 1º pedaço do bloco (que começa em zero) para não ter horário negativo, e só ele:
# ficava 0,08 s fora dos outros. Somando 10 s em todos, nenhum fica negativo. O player só usa a diferença.
BASE_RELOGIO_S = 10
# Pasta nova a cada mudança no corte, para não servir os pedaços antigos (0.1.17 = v2); eles saem
# primeiro na limpeza (são os mais velhos, e `limpar_cache` olha a pasta inteira)
VERSAO_CACHE = "v3"
_trava_cache = threading.Lock()
# 0.1.11: uma trava por pedaço (64 travas, escolhidas pelo caminho). Dois pedidos do mesmo pedaço:
# o 2º espera o 1º terminar e usa o arquivo pronto, em vez de gerar de novo.
_travas_pedaco = [threading.Lock() for _ in range(64)]
PARCIAL_VELHO_S = 10 * 60  # `.parcial` mais velho que isto sobrou de uma parada no meio


def _trava_do_pedaco(alvo: Path) -> threading.Lock:
    return _travas_pedaco[hash(str(alvo)) % len(_travas_pedaco)]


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


def segmentos_do_dia_da_lupa(conn, slug: str, data_iso: str, fuso_lupa_horas: int, *, incluir_purgados=False):
    """Os blocos cujo INÍCIO cai no dia `data_iso` no fuso da Lupa. O catálogo agrupa pelo dia da
    máquina (hora local); com a máquina noutro fuso (BOV06: UTC−4 × Lupa UTC−3), o dia da Lupa
    atravessa dois dias da máquina — achado de campo 02/12/2026: às 00:40 de Brasília o Estúdio
    pedia 02/12 e a BOV06 (23:40 de 01/12) não tinha nada, "0% do dia gravado"."""
    fuso = timezone(timedelta(hours=fuso_lupa_horas))
    dia = date.fromisoformat(data_iso)
    vistos, lista = set(), []
    for d in (dia - timedelta(days=1), dia, dia + timedelta(days=1)):
        for seg in listar_segmentos_do_dia(conn, slug, d.isoformat(), incluir_purgados=incluir_purgados):
            if seg.started_at in vistos:
                continue
            if datetime.fromisoformat(seg.started_at).astimezone(fuso).date() == dia:
                vistos.add(seg.started_at)
                lista.append(seg)
    return sorted(lista, key=lambda s: s.started_at)


def chave_do_bloco(started_at: str) -> str:
    """Identificador do bloco na URL do pedaço: AAAAMMDDHHMMSS (hora local da máquina) — único mesmo
    quando o dia da Lupa junta blocos de dois dias da máquina."""
    return started_at[:19].replace("-", "").replace("T", "").replace(":", "")


def vtt_do_legado(segs, data_iso: str, fuso_lupa_horas: int, query: str) -> str:
    """WebVTT do rolo de quadros do Estúdio a partir dos `.jpg` que o legado SMI grava ao lado de
    cada bloco de TV (um por bloco de 4 min). Formato igual ao do gravador (thumbs/sprite.py):
    horário em segundos desde a meia-noite do dia — no fuso da Lupa —, imagem avulsa (sem mosaico).
    A URL de cada imagem é relativa a /v1/thumbs/<canal>/ e ecoa o token de escopo do dia."""
    fuso = timezone(timedelta(hours=fuso_lupa_horas))
    meia_noite = datetime.fromisoformat(f"{data_iso}T00:00:00").replace(tzinfo=fuso)
    cues = []
    for seg in segs:
        if not Path(seg.path).with_suffix(".jpg").is_file():
            continue
        inicio = (datetime.fromisoformat(seg.started_at).astimezone(fuso) - meia_noite).total_seconds()
        fim = inicio + (seg.duration_ms or 240_000) / 1000
        inicio, fim = max(inicio, 0.0), min(fim, 86400.0)
        if fim <= inicio:
            continue
        url = f"{data_iso}/legado/{chave_do_bloco(seg.started_at)}.jpg?{query}"
        cues.append(f"{_ts(inicio)} --> {_ts(fim)}\n{url}")
    return "WEBVTT\n\n" + "\n\n".join(cues) + "\n" if cues else "WEBVTT\n"


def _ts(segundos: float) -> str:
    h, resto = divmod(segundos, 3600)
    m, s = divmod(resto, 60)
    return f"{int(h):02d}:{int(m):02d}:{s:06.3f}"


def comando_fatia(ffmpeg: str, arquivo: Path, t0: float, dur: float, saida: Path) -> list[str]:
    """O salto e o relógio deslocado usam o MESMO valor (t0 + folga): o carimbo de cada quadro fica
    igual em todos os pedaços do bloco, e o pedaço começa no quadro-chave do corte, sem repetir o fim
    do anterior (ver FOLGA_SALTO_S).

    TV: o pedaço termina no quadro-chave seguinte (ver SOBRA_LEITURA_S). O ffmpeg escreve o pedaço em
    `saida` com `0` no lugar de `%d` e a sobra em `1` (ver `gerar_pedaco`). Rádio (MP3) não tem
    quadro-chave nem quadro B: segue pela duração, direto em `saida`."""
    salto = t0 + FOLGA_SALTO_S
    radio = arquivo.suffix.lower() == ".mp3"
    leitura = dur if radio else dur + SOBRA_LEITURA_S
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
           "-ss", f"{salto:.3f}", "-i", str(arquivo), "-t", f"{leitura:.3f}", "-map", "0", "-c", "copy",
           "-output_ts_offset", f"{salto + BASE_RELOGIO_S:.3f}"]
    if radio:
        return [*cmd, "-f", "mpegts", str(saida)]
    return [*cmd, "-f", "segment", "-segment_format", "mpegts",
            "-segment_times", f"{max(dur - ANTES_DO_CORTE_S, 0.001):.3f}", str(saida)]


def limpar_cache(pasta: Path, teto: int = CACHE_MAX_BYTES, *, agora_ts: float | None = None) -> None:
    """Apaga os pedaços mais antigos até caber no teto, e os `.parcial` que sobraram de uma parada.
    0.1.11: um arquivo que não dá para apagar (no Windows, o que está sendo enviado agora) é só
    pulado. Antes, esse erro virava resposta de erro para o player."""
    agora_ts = time.time() if agora_ts is None else agora_ts
    pedacos = []
    try:
        for f in pasta.rglob("*"):
            try:
                st = f.stat()
            except OSError:
                continue  # apagado por outro pedido no meio da listagem
            if f.suffix == ".parcial":
                if agora_ts - st.st_mtime > PARCIAL_VELHO_S:
                    _apagar(f)
            elif f.suffix == ".ts":
                pedacos.append((st.st_mtime, st.st_size, f))
    except OSError:
        return
    total = sum(tamanho for _, tamanho, _ in pedacos)
    for _, tamanho, f in sorted(pedacos):
        if total <= teto:
            break
        if _apagar(f):
            total -= tamanho


def _apagar(arquivo: Path) -> bool:
    try:
        arquivo.unlink(missing_ok=True)
        return True
    except OSError:
        return False


def gerar_pedaco(arquivo: Path, t0: float, dur: float, alvo: Path, *, rodar=subprocess.run) -> str:
    """Gera o pedaço no cache, se ainda não existe. Devolve "" se ficou pronto, ou o motivo da falha.
    Escreve ao lado (`.parcial`) e troca no fim: um pedaço pela metade nunca é servido."""
    with _trava_do_pedaco(alvo):
        if alvo.is_file():
            return ""  # outro pedido acabou de gerar
        ffmpeg = localizar("ffmpeg")
        if not ffmpeg:
            return "ffmpeg não encontrado no leitor"
        alvo.parent.mkdir(parents=True, exist_ok=True)
        # TV: o ffmpeg troca o %d por 0 (o pedaço), 1, 2… (a sobra, apagada no fim)
        radio = arquivo.suffix.lower() == ".mp3"
        nome = f"{alvo.stem}.{threading.get_ident()}"
        temporario = alvo.with_name(f"{nome}.parcial" if radio else f"{nome}-0.parcial")
        saida = temporario if radio else alvo.with_name(f"{nome}-%d.parcial")
        try:
            r = rodar(comando_fatia(ffmpeg, arquivo, t0, dur, saida), capture_output=True, text=True, timeout=60)
            if r.returncode != 0 or not temporario.is_file():
                return (r.stderr or "")[-300:] or f"ffmpeg saiu com {r.returncode}"
            temporario.replace(alvo)
            return ""
        except subprocess.TimeoutExpired:
            return "ffmpeg passou de 60 s"
        except OSError as exc:
            return "" if alvo.is_file() else str(exc)
        finally:
            for resto in alvo.parent.glob(f"{nome}[-.]*parcial"):
                _apagar(resto)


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

    def _segmentos(self, slug: str, data_iso: str, *, incluir_purgados=False):
        conn = self.ctx.abrir_catalogo()
        if conn is None:
            return []
        try:
            fuso = self.ctx.config.agent.legado.fuso_lupa_horas
            segs = segmentos_do_dia_da_lupa(conn, slug, data_iso, fuso, incluir_purgados=incluir_purgados)
        finally:
            conn.close()
        return segs if incluir_purgados else [s for s in segs if s.state != SegmentState.purged]

    def _rota_dia(self, slug: str, data_iso: str) -> None:
        fonte = self.ctx.fonte(slug)
        if fonte is None:
            return self._erro(404, f"fonte {slug!r} não cadastrada")
        todos = self._segmentos(slug, data_iso, incluir_purgados=True)
        fuso = timezone(timedelta(hours=self.ctx.config.agent.legado.fuso_lupa_horas))
        agora = datetime.now(fuso)
        dia_corrente = data_iso == agora.date().isoformat()
        trechos = [
            TrechoSegmento(started_at=datetime.fromisoformat(s.started_at).astimezone(),
                           duration_ms=s.duration_ms, partial=s.state == SegmentState.partial)
            for s in todos if s.state != SegmentState.purged
        ]
        corpo = resumir_dia(trechos, segment_seconds=fonte.segment_seconds, agora=agora if dia_corrente else None)
        corpo.update({"fonte": slug, "data": data_iso, "kind": str(fonte.kind), "archive_profile": fonte.archive_profile,
                      "thumbnails": fonte.thumbnails, "dia_corrente": dia_corrente,
                      "expirados": sum(1 for s in todos if s.state == SegmentState.purged)})
        self._json(corpo)

    def _rota_play(self, slug: str, data_iso: str, query_bruta: str) -> None:
        fonte = self.ctx.fonte(slug)
        if fonte is None:
            return self._erro(404, f"fonte {slug!r} não cadastrada")
        entradas = []
        for seg in self._segmentos(slug, data_iso):
            hhmmss = chave_do_bloco(seg.started_at)
            duracao = (seg.duration_ms or fonte.segment_seconds * 1000) / 1000
            pedacos = [
                (t0, dur, f"../../fatia/{slug}/{data_iso}/{hhmmss}/{round(t0 * 1000)}.ts?{query_bruta}")
                for t0, dur in cortes_do_segmento(seg.fatias, duracao)
            ]
            entradas.append(EntradaSegmento(
                started_at=datetime.fromisoformat(seg.started_at).astimezone(),
                url="", duration_ms=seg.duration_ms, pedacos_url=pedacos,
            ))
        fuso = timezone(timedelta(hours=self.ctx.config.agent.legado.fuso_lupa_horas))
        dia_corrente = data_iso == datetime.now(fuso).date().isoformat()
        m3u8 = montar_playlist(entradas, dia_corrente=dia_corrente, segment_seconds=fonte.segment_seconds)
        self._corpo(m3u8.encode(), "application/vnd.apple.mpegurl")

    def _arquivo_do_bloco(self, slug: str, data_iso: str, chave: str) -> Path | None:
        """Rota de áudio (`/v1/audio/...`): o MP4/MP3 do legado daquele bloco."""
        if len(chave) != 14 or self.ctx.fonte(slug) is None:
            return None
        seg = next((s for s in self._segmentos(slug, data_iso) if chave_do_bloco(s.started_at) == chave), None)
        return Path(seg.path) if seg is not None and Path(seg.path).is_file() else None

    def _rota_fatia(self, slug: str, data_iso: str, hhmmss: str, ms: int) -> None:
        seg = next((s for s in self._segmentos(slug, data_iso) if chave_do_bloco(s.started_at) == hhmmss), None)
        if seg is None or not Path(seg.path).is_file():
            return self._erro(404, "bloco não encontrado (o legado pode ter apagado)")
        duracao = (seg.duration_ms or 0) / 1000
        pedaco = next(((t0, dur) for t0, dur in cortes_do_segmento(seg.fatias, duracao) if round(t0 * 1000) == ms), None)
        if pedaco is None:
            return self._erro(404, "pedaço desconhecido")
        alvo = self.pasta_cache / VERSAO_CACHE / slug / data_iso / hhmmss / f"{ms}.ts"
        erro = gerar_pedaco(Path(seg.path), pedaco[0], pedaco[1], alvo)
        if erro:
            logger.warning("pedaço %s/%s/%s/%s falhou: %s", slug, data_iso, hhmmss, ms, erro)
            return self._erro(503 if "não encontrado" in erro else 500, "não consegui gerar o pedaço")
        with _trava_cache:
            limpar_cache(self.pasta_cache)
        self._servir_arquivo(alvo, "video/mp2t")

    def _rota_thumbs(self, slug: str, resto: str, query_bruta: str) -> None:
        """Rolo de quadros do Estúdio: os `.jpg` do próprio legado (um por bloco). Só lê."""
        if slug not in self.ctx.slugs:
            return self._erro(404, f"fonte {slug!r} não cadastrada")
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}\.vtt", resto):
            data_iso = resto[:-4]
            vtt = vtt_do_legado(self._segmentos(slug, data_iso), data_iso,
                                self.ctx.config.agent.legado.fuso_lupa_horas, query_bruta)
            return self._corpo(vtt.encode(), "text/vtt; charset=utf-8")
        if m := ROTA_JPG_LEGADO.match(resto):
            data_iso, chave = m.groups()
            seg = next((s for s in self._segmentos(slug, data_iso) if chave_do_bloco(s.started_at) == chave), None)
            jpg = Path(seg.path).with_suffix(".jpg") if seg else None
            if jpg is None or not jpg.is_file():
                return self._erro(404, "miniatura não encontrada")
            return self._servir_arquivo(jpg, "image/jpeg")
        return self._erro(404, "miniatura não encontrada")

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
