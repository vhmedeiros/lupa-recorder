"""Corte de clipe pedido no Estúdio da Lupa (MVP 20/12/2026, item A3).

A cada 5 s o gravador pergunta à Lupa (`GET /api/recorders/me/clip-jobs/next`) se há corte para
fazer nas suas fontes. Para cada pedido:

1. acha os segmentos que cobrem `[início, fim]` no catálogo (recusa se o trecho tem buraco; se o
   fim ainda está sendo gravado, espera o bloco fechar: até 6 min, ou 24 min no bloco de 10 min
   da rádio do Leitor — `espera_maxima_s`);
2. protege esses segmentos do GC durante o corte (`hold_until`);
3. corta com `ffmpeg -f concat ... -c copy` — sem recodificar (o acervo é o bit original); o começo
   vai no `inpoint` da lista, nunca em `-ss`. TV → MP4, rádio → M4A (AAC) ou MP3, conforme o
   codec gravado. Se a gravação tem um quadro de som estragado, refaz recodificando só o som
   (0.3.21);
4. TV: tira a capa no meio do clipe;
5. pede as URLs de envio e sobe o clipe e a capa — **direto no R2** (URL pré-assinada, nada passa
   pela Lupa) ou, se a Lupa estiver com `CLIPES_DESTINO=vm1`, para a própria Lupa (URL relativa,
   completada com `[lupa].url`), que grava no disco da VM1;
6. avisa a Lupa (`result`), que cria o Recording e um Clipping por cliente — ou `fail` com o
   motivo, que aparece no Estúdio: sempre uma das frases `MSG_*`, em português; o detalhe técnico
   (saída do ffmpeg, código HTTP) fica só no log, com o número do clipe (0.3.21).

Enquanto faz tudo isso, a cada minuto o gravador avisa a Lupa que ainda está no corte (`renovar`,
0.3.14). Sem o aviso, a Lupa devolve o pedido à fila depois de 15 min.

Até 6 pedidos são tratados juntos (0.3.15): um que espera o bloco fechar não segura os outros. O
corte em si é um por vez. Toda chamada à Lupa roda numa thread, fora do laço (0.3.16).

A precisão do corte é de quadro-chave: na TV do gravador (`.ts`), som e imagem começam **juntos**
no quadro-chave anterior ao início marcado (≤ 2 s na placa HDMI; o GOP da fonte nas de rede) — o
clipe nunca perde o começo da fala e não depende da edit list do MP4, que alguns players ignoram
(0.3.4: medido até 9 s de som fora de hora num player desses).

Funções puras (`escolher_trecho`, `comando_corte`) testadas sem ffmpeg; o laço recebe HTTP e
subprocesso injetáveis.
"""

from __future__ import annotations

import asyncio
import errno
import json
import logging
import re
import shutil
import sqlite3
import subprocess
import tempfile
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from lupa_recorder import __version__
from lupa_recorder.catalog.models import Segment, SegmentState, definir_hold_until
from lupa_recorder.catalog.recover import obter_duracao_ms_via_ffprobe
from lupa_recorder.config import Config, SourceConfig
from lupa_recorder.ferramentas import localizar

logger = logging.getLogger(__name__)

INTERVALO_S = 5
ESPERA_MAX_S = 6 * 60  # fim do clipe ainda sendo gravado: espera o segmento fechar
# 0.3.15: canal de bloco longo (o rádio do Leitor, de 10 min: o arquivo só aparece quando o bloco
# fecha) espera até 24 min. Decisão de 04/12/2026: margem para o Leitor atrasar ao achar o arquivo.
# O preço: se a gravação não existe mesmo, o "falhou" só aparece depois desse tempo.
ESPERA_BLOCO_LONGO_S = 24 * 60
BLOCO_LONGO_S = 5 * 60
# 0.3.15: pedidos tratados ao mesmo tempo (decisão de 04/12/2026: 6). Um pedido esperando o bloco
# fechar não segura os outros. O corte em si (ffmpeg) continua um por vez.
PEDIDOS_JUNTOS = 6
TOLERANCIA_BURACO_S = 10.0
TIMEOUT_HTTP_S = 30
# 0.3.14: a Lupa devolve à fila o corte sem notícia há 15 min. Enquanto trabalha, o gravador
# avisa a cada minuto ("ainda estou nele"); só volta para a fila o corte de quem caiu ou travou.
RENOVAR_A_CADA_S = 60


class ErroCorte(Exception):
    """`str(exc)` é a frase que o operador lê no Estúdio. `detalhe` é o texto técnico (saída do
    ffmpeg, código HTTP): vai só para o log do gravador, nunca para a tela (06/12/2026)."""

    def __init__(self, mensagem: str, detalhe: str = "") -> None:
        super().__init__(mensagem)
        self.detalhe = detalhe


# Frases do Estúdio (06/12/2026). Antes, o operador via a saída do ffmpeg em inglês. Cada frase
# diz o que aconteceu e o que fazer; o detalhe técnico fica no log, com o número do clipe.
MSG_DEFEITO_NA_GRAVACAO = ("A gravação deste trecho tem um defeito que impediu o corte. "
                           "Tente mudar o início ou o fim em alguns segundos.")
MSG_CORTE_FALHOU = "Não foi possível cortar este trecho. Tente de novo; se repetir, avise o suporte."
MSG_CORTE_DEMOROU = "O corte demorou demais. Tente de novo; se repetir, divida em clipes menores."
MSG_SEM_ARQUIVO = "Parte da gravação deste trecho não está mais no gravador."
MSG_DISCO_CHEIO = "O disco do gravador está cheio. Avise o suporte."
MSG_SEM_FFMPEG = "O gravador está sem o programa de corte. Avise o suporte."
MSG_ENVIO = "O clipe foi cortado, mas não chegou à Lupa (falha de rede). Tente de novo em alguns minutos."
MSG_LUPA_RECUSOU = "A Lupa não aceitou o envio agora. Tente de novo em alguns minutos."
MSG_CANAL_REMOVIDO = "Este canal não está mais neste gravador."


def explicar(exc: BaseException) -> tuple[str, str]:
    """`(frase para o Estúdio, detalhe para o log)` de qualquer erro do corte."""
    if isinstance(exc, ErroCorte):
        return str(exc), exc.detalhe
    detalhe = f"{exc.__class__.__name__}: {exc}"
    if isinstance(exc, subprocess.TimeoutExpired):
        return MSG_CORTE_DEMOROU, detalhe
    if isinstance(exc, urllib.error.URLError):
        return MSG_ENVIO, detalhe
    if isinstance(exc, OSError) and exc.errno == errno.ENOSPC:
        return MSG_DISCO_CHEIO, detalhe
    if isinstance(exc, FileNotFoundError):
        return MSG_SEM_ARQUIVO, detalhe
    return MSG_CORTE_FALHOU, detalhe


class AindaGravando(Exception):
    """O fim do trecho está num segmento que ainda não fechou."""


@dataclass
class Trecho:
    arquivos: list[Path]
    deslocamento_s: float  # do início do 1º arquivo até o início do clipe
    duracao_s: float
    segmentos: list[Segment]


# ── escolha dos segmentos (pura) ──────────────────────────────────────────────


def _local(instante: datetime) -> datetime:
    """O catálogo guarda hora local sem fuso; a Lupa manda instante com fuso."""
    return instante.astimezone().replace(tzinfo=None)


def escolher_trecho(
    segmentos: list[Segment], inicio: datetime, fim: datetime, *, nominal_s: int
) -> Trecho:
    """`segmentos` da fonte, em ordem. Devolve os arquivos que cobrem o trecho ou explica por
    que não dá."""
    ini, fi = _local(inicio), _local(fim)
    cobrem = []
    for seg in segmentos:
        comeco = datetime.fromisoformat(seg.started_at)
        dur = (seg.duration_ms / 1000) if seg.duration_ms else nominal_s
        if comeco + timedelta(seconds=dur) > ini and comeco < fi:
            cobrem.append((comeco, dur, seg))

    if not cobrem:
        ultimo = max((datetime.fromisoformat(s.started_at) for s in segmentos), default=None)
        if ultimo is not None and fi > ultimo:
            raise AindaGravando
        raise ErroCorte("Não há gravação neste trecho (expirada ou não gravada).")
    for _, _, seg in cobrem:
        if seg.state == SegmentState.purged:
            raise ErroCorte("Parte do trecho já foi apagada do gravador (passou do prazo do acervo).")

    primeiro_ini, _, _ = cobrem[0]
    if primeiro_ini > ini + timedelta(seconds=TOLERANCIA_BURACO_S):
        raise ErroCorte("O começo do trecho caiu num buraco da gravação — ajuste o início.")
    for (a_ini, a_dur, _), (b_ini, _, _) in zip(cobrem, cobrem[1:], strict=False):
        if (b_ini - (a_ini + timedelta(seconds=a_dur))).total_seconds() > TOLERANCIA_BURACO_S:
            raise ErroCorte("O trecho tem um buraco na gravação no meio — divida em dois clipes.")
    ultimo_ini, ultimo_dur, _ = cobrem[-1]
    if ultimo_ini + timedelta(seconds=ultimo_dur) < fi - timedelta(seconds=TOLERANCIA_BURACO_S):
        raise AindaGravando

    return Trecho(
        arquivos=[Path(seg.path) for _, _, seg in cobrem],
        deslocamento_s=max(0.0, (ini - primeiro_ini).total_seconds()),
        duracao_s=(fi - ini).total_seconds(),
        segmentos=[seg for _, _, seg in cobrem],
    )


@dataclass
class InicioNoQuadroChave:
    """Onde o clipe começa de verdade, no relógio interno do 1º arquivo (s)."""

    dts: float
    pts: float
    antecipado_s: float  # quanto antes do ponto marcado


# Metade de um quadro de AAC (1024 amostras a 48 kHz): arredonda para o quadro de som mais perto.
MEIO_QUADRO_AAC_S = 0.0107
FOLGA_FIM_S = 0.5


def escolher_quadro_chave(pacotes_csv: str, ponto_s: float) -> InicioNoQuadroChave | None:
    """Último quadro-chave até `ponto_s`; se não houver, o primeiro depois. `pacotes_csv` é a saída
    do ffprobe (`pts_time,dts_time,flags`)."""
    escolhido = None
    for linha in pacotes_csv.splitlines():
        campos = linha.strip().split(",")
        if len(campos) < 3 or "K" not in campos[2]:
            continue
        try:
            pts, dts = float(campos[0]), float(campos[1])
        except ValueError:
            continue
        if escolhido is not None and pts > ponto_s + 0.0005:
            break
        escolhido = InicioNoQuadroChave(dts, pts, ponto_s - pts)
    return escolhido


def achar_quadro_chave(ffprobe: str | None, arquivo: Path, ponto_s: float) -> InicioNoQuadroChave | None:
    """`None` (corte como antes) se não der para medir ou se não for `.ts`: no MP4 do leitor o
    ffmpeg já começa som e imagem juntos."""
    if not ffprobe or arquivo.suffix.lower() != ".ts":
        return None
    try:
        saida = subprocess.run(
            [ffprobe, "-v", "error", "-select_streams", "v:0", "-show_entries",
             "packet=pts_time,dts_time,flags", "-of", "csv=p=0", str(arquivo)],
            capture_output=True, text=True, timeout=60, check=False,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    return escolher_quadro_chave(saida, ponto_s)


def medir_inicio_video(ffprobe: str, clipe: Path) -> float | None:
    """Em que instante do clipe já cortado a imagem começa (0 a ~0,4 s: o concat entrega também
    som anterior ao `inpoint`, e a sobra muda a cada corte — só medindo). É o `dts`: num player que
    ignora a edit list, a imagem conta a partir dele."""
    try:
        saida = subprocess.run(
            [ffprobe, "-v", "error", "-select_streams", "v:0", "-show_entries",
             "format=start_time:packet=dts_time", "-read_intervals", "%+#1", "-of", "json", str(clipe)],
            capture_output=True, text=True, timeout=60, check=False,
        ).stdout
        dados = json.loads(saida)
        return float(dados["packets"][0]["dts_time"]) - float(dados["format"]["start_time"])
    except (OSError, ValueError, KeyError, IndexError, subprocess.SubprocessError):
        return None


def comando_alinhar(ffmpeg: str, bruto: Path, saida: Path, inicio_video_s: float) -> list[str]:
    """2ª passada, sem recodificar: descarta o som anterior ao 1º quadro. Som e imagem passam a
    começar juntos, e o MP4 toca certo mesmo em player que ignora a edit list."""
    limite = inicio_video_s - MEIO_QUADRO_AAC_S
    return [
        ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y", "-i", str(bruto),
        "-map", "0:v:0", "-map", "0:a:0?", "-c", "copy",
        "-bsf:a", f"noise=drop=lt(pts*tb\\,{limite:.6f})",
        "-movflags", "+faststart", "-f", "mp4", str(saida),
    ]


# Quadro de som estragado vindo da emissora (achado 06/12/2026, TV Globo DF): com `-c copy`, o
# filtro que passa o AAC do MPEG-TS para o MP4 (`aac_adtstoasc`) não aceita o quadro, e o corte
# inteiro falha. Só o clipe que pega esse quadro falha; por isso parecia aleatório.
_SOM_ESTRAGADO = ("ADTS", "aac_adtstoasc", "bitstream filters")
SOM_RECODIFICADO = ["-c:a", "aac", "-b:a", "128k"]


def som_estragado(erro: str) -> bool:
    return any(marca in erro for marca in _SOM_ESTRAGADO)


def comando_corte(
    ffmpeg: str, lista: Path, saida: Path, trecho: Trecho, *, kind: str, formato_audio: str,
    inicio: InicioNoQuadroChave | None = None, recodificar_som: bool = False,
) -> list[str]:
    # O começo do clipe vai na LISTA (`inpoint`, ver conteudo_lista), não em `-ss`: com o
    # demuxer concat + `-c copy`, o `-ss` não descartava nada — o MP4 levava tudo desde o
    # começo do 1º segmento de 4 min (escondido por uma edit list: a duração parecia certa,
    # mas um clipe de 2min43s pesava 104 MB em vez de ~43 MB; achado de campo 01/12/2026).
    # O fim é por duração (`-t`), que conta a partir do `inpoint`.
    # A folga cobre a sobra do começo, que também conta no `-t` (nunca cortar o fim da fala).
    duracao = trecho.duracao_s + (max(0.0, inicio.antecipado_s) + FOLGA_FIM_S if inicio else 0.0)
    cmd = [
        ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
        "-f", "concat", "-safe", "0",
        "-i", str(lista),
        "-t", f"{duracao:.3f}",
    ]
    # recodificar_som: só o som é refeito (o decodificador pula o quadro estragado); a imagem
    # continua copiada. Custa pouco processador, e só roda depois de a cópia falhar.
    som = SOM_RECODIFICADO if recodificar_som else []
    if kind == "tv":
        cmd += ["-map", "0:v:0", "-map", "0:a:0?", "-c", "copy", *som, "-movflags", "+faststart", "-f", "mp4"]
    elif formato_audio == "mp3":
        cmd += ["-map", "0:a:0", "-c", "copy", "-f", "mp3"]
    else:
        cmd += ["-map", "0:a:0", "-c", "copy", *som, "-movflags", "+faststart", "-f", "mp4"]
    return [*cmd, str(saida)]


def _entre_aspas(arquivo: Path) -> str:
    """Caminho para a lista do concat (0.3.17). Entre aspas simples, tudo vale como escrito,
    inclusive a `\\` do Windows. Só o próprio `'` precisa de cuidado: fecha as aspas, entra
    escapado e abre de novo. Sem isso, `D'Ávila` cortava o caminho no meio."""
    return "'" + str(arquivo).replace("'", "'\\''") + "'"


def conteudo_lista(
    trecho: Trecho, inicio_relogio_s: float = 0.0, inicio: InicioNoQuadroChave | None = None
) -> str:
    """Lista do demuxer concat com o `inpoint` no 1º arquivo. O `inpoint` é no relógio interno
    do arquivo, que no MPEG-TS não começa em 0 (o muxer começa em ~1,4 s): sem somar o
    `start_time`, o áudio entrava 1,4 s antes do ponto marcado. Com `inicio`, o ponto é o do
    quadro-chave escolhido; sem ele, a imagem começa no 1º quadro-chave a partir do ponto."""
    linhas = []
    for i, arquivo in enumerate(trecho.arquivos):
        linhas.append(f"file {_entre_aspas(arquivo)}\n")
        if i == 0 and inicio:
            linhas.append(f"inpoint {inicio.dts:.6f}\n")
        elif i == 0 and trecho.deslocamento_s > 0:
            linhas.append(f"inpoint {trecho.deslocamento_s + inicio_relogio_s:.3f}\n")
    return "".join(linhas)


def inicio_do_relogio(ffprobe: str | None, arquivo: Path) -> float:
    """`start_time` do segmento (s); 0 se não der para medir."""
    if not ffprobe:
        return 0.0
    try:
        saida = subprocess.run(
            [ffprobe, "-v", "error", "-show_entries", "format=start_time", "-of", "csv=p=0", str(arquivo)],
            capture_output=True, text=True, timeout=30, check=False,
        ).stdout.strip()
        return max(0.0, float(saida))
    except (OSError, ValueError, subprocess.SubprocessError):
        return 0.0


def extensao(kind: str, formato_audio: str) -> str:
    if kind == "tv":
        return "mp4"
    return "mp3" if formato_audio == "mp3" else "m4a"


# ── HTTP com a Lupa ───────────────────────────────────────────────────────────


def chamar_lupa(url_base: str, chave: str, metodo: str, caminho: str, corpo: dict | None = None) -> tuple[int, dict]:
    req = urllib.request.Request(
        f"{url_base}/api/recorders/me/clip-jobs{caminho}",
        data=json.dumps(corpo).encode() if corpo is not None else None,
        headers={
            "X-Recorder-Key": chave,
            "Content-Type": "application/json",
            "User-Agent": f"lupa-recorder/{__version__}",
        },
        method=metodo,
    )
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_HTTP_S) as resp:
            bruto = resp.read()
            return resp.status, (json.loads(bruto) if bruto else {})
    except urllib.error.HTTPError as exc:
        return exc.code, {}


def enviar_arquivo(url: str, caminho: Path, content_type: str) -> None:
    """PUT direto no R2 (URL pré-assinada pela Lupa). O Content-Type tem que ser o assinado."""
    tamanho = caminho.stat().st_size
    with caminho.open("rb") as arquivo:
        req = urllib.request.Request(
            url, data=arquivo, method="PUT",
            headers={"Content-Type": content_type, "Content-Length": str(tamanho)},
        )
        with urllib.request.urlopen(req, timeout=max(120, tamanho // 250_000)) as resp:
            if resp.status not in (200, 201, 204):
                raise ErroCorte(MSG_ENVIO, f"o destino recusou o envio (HTTP {resp.status})")


# ── o corte de um job ─────────────────────────────────────────────────────────


def _rodar(cmd: list[str], timeout: float) -> None:
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if proc.returncode != 0:
        detalhe = f"ffmpeg falhou: {(proc.stderr or '').strip()[-300:]}"
        if "No such file or directory" in detalhe:
            raise ErroCorte(MSG_SEM_ARQUIVO, detalhe)
        raise ErroCorte(MSG_CORTE_FALHOU, detalhe)


def _formato_audio(ffprobe: str | None, arquivo: Path) -> str:
    if not ffprobe:
        return "aac"
    try:
        saida = subprocess.run(
            [ffprobe, "-v", "error", "-select_streams", "a:0", "-show_entries", "stream=codec_name",
             "-of", "csv=p=0", str(arquivo)],
            capture_output=True, text=True, timeout=15,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return "aac"
    return "mp3" if saida.startswith("mp3") else "aac"


def _alinhar(ffmpeg: str, ffprobe: str, clipe: Path, rodar, timeout: float) -> None:
    """Troca o clipe pelo alinhado. Qualquer falha mantém o clipe como está: ele continua certo
    nos players que respeitam a edit list."""
    inicio_video_s = medir_inicio_video(ffprobe, clipe)
    if inicio_video_s is None or inicio_video_s < MEIO_QUADRO_AAC_S:
        return
    alinhado = clipe.with_name("alinhado.mp4")
    try:
        rodar(comando_alinhar(ffmpeg, clipe, alinhado, inicio_video_s), timeout=timeout)
        if alinhado.exists() and alinhado.stat().st_size > 0:
            alinhado.replace(clipe)
    except (ErroCorte, OSError, subprocess.SubprocessError):
        logger.exception("não consegui alinhar o clipe — segue o corte sem alinhar")


def cortar_e_enviar(job: dict, fonte: SourceConfig, trecho: Trecho, pasta: Path, presign: Callable[[str, bool], dict], *, rodar=_rodar, enviar=enviar_arquivo) -> dict:
    """Corta, tira a capa, sobe tudo e devolve o corpo do `result`. Bloqueante (rode numa thread)."""
    ffmpeg = localizar("ffmpeg")
    if not ffmpeg:
        raise ErroCorte(MSG_SEM_FFMPEG, "ffmpeg não encontrado")
    ffprobe = localizar("ffprobe")
    formato_audio = "aac" if fonte.kind == "tv" else _formato_audio(ffprobe, trecho.arquivos[0])
    ext = extensao(str(fonte.kind), formato_audio)

    lista = pasta / "lista.txt"
    relogio = inicio_do_relogio(ffprobe, trecho.arquivos[0])
    inicio = None
    if fonte.kind == "tv":
        inicio = achar_quadro_chave(ffprobe, trecho.arquivos[0], trecho.deslocamento_s + relogio)
    # sempre UTF-8 (0.3.17): no Windows o padrão é cp1252, e o ffmpeg lê a lista como UTF-8
    lista.write_text(conteudo_lista(trecho, relogio, inicio), encoding="utf-8")
    saida = pasta / f"clipe.{ext}"
    def cortar(recodificar_som: bool) -> None:
        rodar(comando_corte(ffmpeg, lista, saida, trecho, kind=str(fonte.kind), formato_audio=formato_audio,
                            inicio=inicio, recodificar_som=recodificar_som),
              timeout=max(120, trecho.duracao_s))

    try:
        cortar(False)
    except ErroCorte as exc:
        if formato_audio == "mp3" or not som_estragado(exc.detalhe):
            raise
        logger.warning("clipe %s: som com quadro estragado na gravação; corto de novo refazendo só o som",
                       job.get("id"))
        try:
            cortar(True)
        except ErroCorte as exc2:
            raise ErroCorte(MSG_DEFEITO_NA_GRAVACAO, exc2.detalhe) from exc2
    if not saida.exists() or saida.stat().st_size == 0:
        raise ErroCorte(MSG_CORTE_FALHOU, "o corte não gerou arquivo")
    if inicio and ffprobe:
        _alinhar(ffmpeg, ffprobe, saida, rodar, max(120, trecho.duracao_s))

    capa = None
    if fonte.kind == "tv":
        capa = pasta / "capa.jpg"
        try:
            rodar([ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
                   "-ss", f"{trecho.duracao_s / 2:.3f}", "-i", str(saida),
                   "-frames:v", "1", "-vf", "scale=640:-2", "-q:v", "3", str(capa)], timeout=60)
        except ErroCorte:
            capa = None  # sem capa não impede o clipe
        if capa is not None and not capa.exists():
            capa = None

    urls = presign(ext, capa is not None)
    enviar(urls["video"]["url"], saida, urls["video"]["content_type"])
    if capa is not None and urls.get("capa"):
        enviar(urls["capa"]["url"], capa, urls["capa"]["content_type"])

    return {
        "video_key": urls["video"]["key"],
        "capa_key": urls["capa"]["key"] if capa is not None and urls.get("capa") else None,
        "bytes": saida.stat().st_size,
        "duracao_ms": obter_duracao_ms_via_ffprobe(saida),
    }


# ── o laço ────────────────────────────────────────────────────────────────────


def _segmentos_da_fonte(conn: sqlite3.Connection, slug: str, inicio: datetime, fim: datetime) -> list[Segment]:
    """Segmentos do dia anterior ao início até o dia do fim — barato e cobre a virada."""
    from lupa_recorder.catalog.models import listar_segmentos_do_dia

    dias = {(_local(inicio) - timedelta(days=1)).date(), _local(inicio).date(), _local(fim).date()}
    lista: list[Segment] = []
    for dia in sorted(dias):
        lista += listar_segmentos_do_dia(conn, slug, dia.isoformat(), incluir_purgados=True)
    return sorted(lista, key=lambda s: s.started_at)


async def _manter_prazo(http, lupa, job_id, intervalo_s: float) -> None:
    """Roda junto com o corte e é cancelada no fim dele."""
    while True:
        await asyncio.sleep(intervalo_s)
        try:
            status, _ = await asyncio.to_thread(http, lupa.url, lupa.recorder_key, "POST", f"/{job_id}/renovar")
        except (urllib.error.URLError, OSError, ValueError):
            continue  # Lupa fora do ar agora: tenta no próximo minuto
        if status in (404, 405):
            return  # Lupa de antes desta rota: o prazo continua de 15 min
        if status == 409:
            logger.warning("clipe #%s: a Lupa diz que este corte não é mais desta máquina", job_id)
            return


async def _avisar_lupa(http, lupa, caminho: str, corpo: dict) -> int | None:
    """Numa thread (0.3.16): a resposta pode levar até 30 s, e nesse tempo os outros pedidos
    precisam continuar andando. Sem resposta (Lupa fora do ar), devolve `None`."""
    try:
        status, _ = await asyncio.to_thread(http, lupa.url, lupa.recorder_key, "POST", caminho, corpo)
        return status
    except (urllib.error.URLError, OSError, ValueError) as exc:
        logger.warning("clipe: não consegui avisar a Lupa (%s %s)", caminho, exc)
        return None


def espera_maxima_s(fonte: SourceConfig) -> float:
    return ESPERA_BLOCO_LONGO_S if fonte.segment_seconds > BLOCO_LONGO_S else ESPERA_MAX_S


async def processar_job(cfg: Config, conn: sqlite3.Connection, job: dict, *, http=chamar_lupa, cortar=cortar_e_enviar, sleep=asyncio.sleep, espera_max_s: float | None = None, renovar_a_cada_s: float = RENOVAR_A_CADA_S, trava: asyncio.Lock | None = None) -> None:
    lupa = cfg.agent.lupa
    assert lupa is not None
    prazo = asyncio.ensure_future(_manter_prazo(http, lupa, job["id"], renovar_a_cada_s))
    try:
        await _processar_job(cfg, conn, job, http=http, cortar=cortar, sleep=sleep, espera_max_s=espera_max_s,
                             trava=trava or asyncio.Lock())
    finally:
        prazo.cancel()


async def _processar_job(cfg: Config, conn: sqlite3.Connection, job: dict, *, http, cortar, sleep, espera_max_s: float | None, trava: asyncio.Lock) -> None:
    lupa = cfg.agent.lupa
    job_id = job["id"]

    async def falhar(motivo: str, detalhe: str = "") -> None:
        logger.warning("clipe #%s falhou: %s%s", job_id, motivo, f" — {detalhe}" if detalhe else "")
        await _avisar_lupa(http, lupa, f"/{job_id}/fail", {"erro": motivo})

    fonte = next((f for f in cfg.channels.sources if f.slug == job["fonte"]), None)
    if fonte is None:
        return await falhar(MSG_CANAL_REMOVIDO, f"fonte {job['fonte']!r}")
    inicio = datetime.fromisoformat(job["inicio"].replace("Z", "+00:00"))
    fim = datetime.fromisoformat(job["fim"].replace("Z", "+00:00"))

    if espera_max_s is None:
        espera_max_s = espera_maxima_s(fonte)
    esperado = 0.0
    while True:
        try:
            trecho = escolher_trecho(_segmentos_da_fonte(conn, fonte.slug, inicio, fim), inicio, fim, nominal_s=fonte.segment_seconds)
            break
        except AindaGravando:
            if esperado >= espera_max_s:
                return await falhar("O fim do trecho ainda não foi gravado. Tente de novo em alguns minutos.")
            await sleep(15)
            esperado += 15
        except ErroCorte as exc:
            return await falhar(*explicar(exc))

    protegido_ate = (datetime.now() + timedelta(hours=1)).isoformat(timespec="seconds")
    for seg in trecho.segmentos:
        definir_hold_until(conn, seg.source_slug, seg.started_at, protegido_ate)

    def presign(ext: str, com_capa: bool) -> dict:
        status, corpo = http(lupa.url, lupa.recorder_key, "POST", f"/{job_id}/presign", {"ext": ext, "com_capa": com_capa})
        if status != 200:
            raise ErroCorte(MSG_LUPA_RECUSOU, f"presign HTTP {status}")
        # destino "vm1" (CLIPES_DESTINO na Lupa): a URL vem relativa — o arquivo vai para a própria
        # Lupa, que grava no disco da VM1. Destino "r2": URL absoluta pré-assinada do bucket.
        for arquivo in (corpo.get("video"), corpo.get("capa")):
            if arquivo and arquivo.get("url", "").startswith("/"):
                arquivo["url"] = lupa.url + arquivo["url"]
        return corpo

    pasta = Path(tempfile.mkdtemp(prefix=f"clipe-{job_id}-", dir=cfg.agent.paths.data_root))
    try:
        async with trava:  # um corte por vez na máquina
            resultado = await asyncio.to_thread(cortar, job, fonte, trecho, pasta, presign)
    except (ErroCorte, OSError, subprocess.SubprocessError, urllib.error.URLError) as exc:
        return await falhar(*explicar(exc))
    finally:
        shutil.rmtree(pasta, ignore_errors=True)
    status = await _avisar_lupa(http, lupa, f"/{job_id}/result", resultado)
    if status is None:
        return  # sem resposta: a Lupa devolve o pedido à fila em 15 min, e ele é refeito
    if status != 200:
        logger.error("clipe #%s: a Lupa recusou o resultado (HTTP %s)", job_id, status)
    else:
        logger.info("clipe #%s pronto (%s bytes)", job_id, resultado["bytes"])


# pasta de corte: `tempfile.mkdtemp(prefix=f"clipe-{id}-")` põe 8 letras/números/_ no fim
_PASTA_DE_CORTE = re.compile(r"^clipe-\d+-[A-Za-z0-9_]{8}$")


def limpar_restos_de_corte(data_root: Path) -> int:
    """0.3.18: um corte interrompido por queda deixava a pasta temporária para sempre. Roda na
    partida, antes do 1º pedido (nenhum corte em andamento). Duas travas para nunca tocar na
    pasta de um canal, que fica ao lado: o nome exato de pasta de corte e nenhuma subpasta
    (a de canal tem uma por dia)."""
    apagadas = 0
    try:
        candidatas = [p for p in data_root.iterdir() if p.is_dir() and _PASTA_DE_CORTE.match(p.name)]
    except OSError:
        return 0
    for pasta in candidatas:
        try:
            if any(p.is_dir() for p in pasta.iterdir()):
                continue
            shutil.rmtree(pasta)
            apagadas += 1
        except OSError as exc:
            logger.warning("cortes: não consegui apagar a sobra %s: %s", pasta, exc)
    return apagadas


async def executar_loop(cfg: Config, conn: sqlite3.Connection, stop_event: asyncio.Event, *, http=chamar_lupa, sleep=asyncio.sleep, cortar=cortar_e_enviar) -> None:
    lupa = cfg.agent.lupa
    if lupa is None:
        return
    restos = await asyncio.to_thread(limpar_restos_de_corte, Path(cfg.agent.paths.data_root))
    if restos:
        logger.info("cortes: %d pasta(s) de corte interrompido apagada(s)", restos)
    falhas = 0
    trava = asyncio.Lock()
    em_andamento: set[asyncio.Task] = set()
    try:
        while not stop_event.is_set():
            try:
                if len(em_andamento) < PEDIDOS_JUNTOS:
                    status, job = await asyncio.to_thread(http, lupa.url, lupa.recorder_key, "GET", "/next")
                    falhas = 0
                    if status == 200:
                        tarefa = asyncio.ensure_future(processar_job(cfg, conn, job, http=http, sleep=sleep, cortar=cortar, trava=trava))
                        em_andamento.add(tarefa)
                        tarefa.add_done_callback(_ao_terminar(em_andamento, job.get("id")))
                        continue  # pode haver outro na fila
            except (urllib.error.URLError, OSError, ValueError) as exc:
                falhas += 1
                if falhas == 1 or falhas % 60 == 0:
                    logger.warning("cortes: não consegui falar com a Lupa (%s)", exc)
            except Exception:
                logger.exception("cortes: erro inesperado")
            await _dormir_ou_parar(sleep, INTERVALO_S, stop_event)
    finally:
        # parada do serviço: não espera o corte acabar. Sem o aviso de 1 em 1 min, a Lupa
        # devolve o pedido à fila em 15 min, e ele é refeito.
        for tarefa in em_andamento:
            tarefa.cancel()
        await asyncio.gather(*em_andamento, return_exceptions=True)


def _ao_terminar(em_andamento: set, job_id):
    def tirar(tarefa: asyncio.Task) -> None:
        em_andamento.discard(tarefa)
        if not tarefa.cancelled() and tarefa.exception() is not None:
            logger.error("clipe #%s: erro inesperado", job_id, exc_info=tarefa.exception())
    return tirar


async def _dormir_ou_parar(sleep, segundos: float, stop_event: asyncio.Event) -> None:
    parar = asyncio.ensure_future(stop_event.wait())
    dormir = asyncio.ensure_future(sleep(segundos))
    try:
        await asyncio.wait({parar, dormir}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for t in (parar, dormir):
            if not t.done():
                t.cancel()
