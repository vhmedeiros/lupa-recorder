"""Defeitos no conteúdo de cada bloco: silêncio, imagem preta e imagem congelada (0.3.9).

O gravador só percebia quando **não chegava nada**. Um canal podia passar horas gravando tela preta
e silêncio (tv-band, 04/12/2026: o TV box travou de madrugada) e a Lupa achava que estava tudo bem.

Cada bloco que fecha passa por dois ffmpeg, com a menor prioridade da máquina:
- som: `silencedetect`;
- imagem (só TV): `blackdetect` e `freezedetect`, decodificando **só os quadros-chave**.

Medido no gravador em 04/12/2026: 8,3% de um núcleo para 26 canais (0,5% da máquina).

O tamanho do arquivo **não** serve para isso: o som é gravado em taxa fixa, então uma rádio muda
tem o mesmo tamanho de uma que fala (medido: o menor bloco de cada rádio ficou entre 95% e 100%).
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

from lupa_recorder.ferramentas import localizar

TEMPO_MAXIMO_S = 60  # o normal é 1 a 2 s; a parada do gravador espera as análises em andamento
# Defeito precisa durar 10 s para contar: pausas curtas (fala, vinheta) não são defeito.
SOM = "silencedetect=n=-50dB:d=10"
IMAGEM = "scale=320:-2,blackdetect=d=10:pix_th=0.10,freezedetect=n=0.003:d=10"


def _baixa_prioridade() -> list[str]:
    prefixo = ["nice", "-n", "19"] if shutil.which("nice") else []
    if shutil.which("ionice"):
        prefixo += ["ionice", "-c", "3"]
    return prefixo


def _soma(padrao: str, texto: str) -> float:
    return sum(float(x) for x in re.findall(padrao, texto))


def segundos_mudo(texto: str) -> float:
    return _soma(r"silence_duration: ([0-9.]+)", texto)


def segundos_preto(texto: str) -> float:
    return _soma(r"black_duration:([0-9.]+)", texto)


def segundos_congelado(texto: str, duracao_s: float) -> float:
    """No ffmpeg 5.1, uma imagem congelada até o fim do bloco só tem o início no texto."""
    inicios = [float(x) for x in re.findall(r"freeze_start: ([0-9.]+)", texto)]
    fins = [float(x) for x in re.findall(r"freeze_end: ([0-9.]+)", texto)]
    fins += [duracao_s] * (len(inicios) - len(fins))
    return sum(max(fim - inicio, 0.0) for inicio, fim in zip(inicios, fins, strict=False))


def _rodar(comando: list[str]) -> str:
    resultado = subprocess.run(
        _baixa_prioridade() + comando, capture_output=True, text=True, errors="replace", timeout=TEMPO_MAXIMO_S
    )
    return resultado.stderr


def faixas(arquivo: Path) -> set[str]:
    ffprobe = localizar("ffprobe")
    if not ffprobe:
        raise FileNotFoundError("ffprobe não encontrado")
    saida = subprocess.run(
        [ffprobe, "-v", "error", "-show_entries", "stream=codec_type", "-of", "csv=p=0", str(arquivo)],
        capture_output=True, text=True, timeout=30,
    ).stdout
    return set(saida.split())


def analisar(arquivo: Path, duracao_s: float, *, tem_video: bool) -> str:
    """Bloqueante (roda numa thread). Devolve o JSON guardado em `segment.conteudo`:
    `{"mudo": s, "preto": s, "parado": s}` (segundos; `None` = não se aplica). Faixa que devia
    existir e sumiu conta como o bloco inteiro com defeito."""
    ffmpeg = localizar("ffmpeg")
    if not ffmpeg:
        raise FileNotFoundError("ffmpeg não encontrado")
    tem = faixas(arquivo)
    base = [ffmpeg, "-nostdin", "-hide_banner", "-nostats"]
    resultado: dict[str, float | None] = {"mudo": duracao_s, "preto": None, "parado": None}
    if "audio" in tem:
        texto = _rodar(base + ["-i", str(arquivo), "-map", "0:a:0", "-af", SOM, "-f", "null", "-"])
        resultado["mudo"] = round(segundos_mudo(texto), 1)
    if tem_video:
        resultado["preto"] = resultado["parado"] = duracao_s
        if "video" in tem:
            texto = _rodar(base + ["-skip_frame", "nokey", "-i", str(arquivo), "-map", "0:v:0",
                                   "-vf", IMAGEM, "-an", "-f", "null", "-"])
            resultado["preto"] = round(segundos_preto(texto), 1)
            resultado["parado"] = round(segundos_congelado(texto, duracao_s), 1)
    return json.dumps(resultado)
