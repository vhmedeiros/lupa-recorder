"""Descoberta dos canais do legado — o que aparece na tela Gravadores da Lupa como "Canais
encontrados na máquina" (o usuário clica em Adicionar e escolhe o veículo). **Só lê.**

Estrutura do SMI: `<raiz>\\<origem>\\<AAAA-MM-DD>\\<canal>\\HH.MM.SS-HH.MM.SS.ext`, com `<raiz>` =
`?:\\Sistema\\ftp\\arquivos`, `<origem>` = `stream` ou o IP do encoder, `<canal>` = nome (BOV06) ou
o id do veículo no banco do legado (SPO08).

O link do stream de cada canal vem da linha de comando do ffmpeg do legado que escreve naquela
pasta (`... -i "<link>" ... "D:\\...\\<canal>\\stream-%03d-123.mp4"`) — lida com
`Get-CimInstance Win32_Process` (só leitura; precisa do serviço rodando como administrador ou
conta de sistema para enxergar processos de outros usuários).
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
from dataclasses import asdict, dataclass
from datetime import date, datetime
from pathlib import Path, PureWindowsPath

from lupa_leitor.indexador import NOME_BLOCO

logger = logging.getLogger(__name__)

RE_ENTRADA = re.compile(r'-i\s+"([^"]+)"|-i\s+(\S+)')
RE_SAIDA = re.compile(r'"([A-Za-z]:\\[^"]+?\\(?:stream-%03d-\d+|[^"\\]+)\.(?:mp4|mp3))"\s*$')


@dataclass
class CanalDescoberto:
    pasta: str          # padrão com {data}, pronto para o campo "pasta" do canal
    nome: str           # a pasta do canal (nome ou id do legado)
    origem: str         # "stream" ou IP do encoder
    tipo: str           # "tv" (mp4) | "radio" (mp3)
    ultimo_bloco: str   # ISO do último bloco fechado
    blocos_hoje: int
    link: str = ""      # do ffmpeg do legado, quando rodando


def links_do_legado(linhas: list[str]) -> dict[str, str]:
    """{pasta_do_canal (minúsculas, sem a data): link} a partir das linhas de comando do ffmpeg."""
    mapa: dict[str, str] = {}
    for linha in linhas:
        entrada = RE_ENTRADA.search(linha)
        saida = RE_SAIDA.search(linha.strip())
        if not entrada or not saida:
            continue
        link = entrada.group(1) or entrada.group(2)
        pasta_canal = PureWindowsPath(saida.group(1)).parent  # ...\<origem>\<data>\<canal>
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", pasta_canal.parent.name):
            continue
        chave = str(pasta_canal.parent.parent / pasta_canal.name).lower()
        mapa[chave] = link
    return mapa


def linhas_de_comando_ffmpeg() -> list[str]:
    """Linhas de comando dos ffmpeg rodando (Windows: CIM; Linux, em teste: ps)."""
    try:
        if os.name == "nt":
            r = subprocess.run(
                ["powershell", "-NoProfile", "-Command",
                 "Get-CimInstance Win32_Process -Filter \"Name='ffmpeg.exe'\" | Select-Object -ExpandProperty CommandLine | ConvertTo-Json"],
                capture_output=True, text=True, timeout=30,
            )
            dados = json.loads(r.stdout or "[]")
            return [dados] if isinstance(dados, str) else [d for d in dados if d]
        r = subprocess.run(["ps", "-eo", "args"], capture_output=True, text=True, timeout=10)
        return [linha for linha in r.stdout.splitlines() if "ffmpeg" in linha]
    except (OSError, subprocess.SubprocessError, ValueError):
        return []


def descobrir(raizes: list[Path], *, hoje: date | None = None, linhas_ffmpeg: list[str] | None = None) -> list[CanalDescoberto]:
    hoje_iso = (hoje or date.today()).isoformat()
    links = links_do_legado(linhas_ffmpeg if linhas_ffmpeg is not None else linhas_de_comando_ffmpeg())
    achados: list[CanalDescoberto] = []
    for raiz in raizes:
        try:
            origens = [o for o in raiz.iterdir() if o.is_dir()]
        except OSError:
            continue
        for origem in origens:
            pasta_dia = origem / hoje_iso
            if not pasta_dia.is_dir():
                continue
            for canal in sorted(c for c in pasta_dia.iterdir() if c.is_dir()):
                blocos = [f for f in canal.iterdir() if NOME_BLOCO.match(f.name)]
                if not blocos:
                    continue
                ultimo = max(blocos, key=lambda f: f.stat().st_mtime)
                padrao = str(PureWindowsPath(str(origem)) / "{data}" / canal.name) if os.name == "nt" \
                    else str(origem / "{data}" / canal.name)
                chave = str(PureWindowsPath(str(origem)) / canal.name).lower()
                achados.append(CanalDescoberto(
                    pasta=padrao, nome=canal.name, origem=origem.name,
                    tipo="tv" if ultimo.suffix.lower() == ".mp4" else "radio",
                    ultimo_bloco=datetime.fromtimestamp(ultimo.stat().st_mtime).astimezone().isoformat(timespec="seconds"),
                    blocos_hoje=len(blocos), link=links.get(chave, ""),
                ))
    return achados


def para_heartbeat(achados: list[CanalDescoberto]) -> list[dict]:
    return [asdict(a) for a in achados]
