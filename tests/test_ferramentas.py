"""`ferramentas.localizar`: venv da release primeiro, PATH depois."""

from __future__ import annotations

import sys

from lupa_recorder import ferramentas


def test_prefere_o_binario_do_venv(tmp_path, monkeypatch):
    (tmp_path / "python").touch()
    exe = tmp_path / "yt-dlp"
    exe.write_text("#!/bin/sh\n")
    exe.chmod(0o755)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "python"))
    monkeypatch.setattr(ferramentas.shutil, "which", lambda _: "/usr/local/bin/yt-dlp")
    assert ferramentas.localizar("yt-dlp") == str(exe)


def test_cai_pro_path_quando_nao_esta_no_venv(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "executable", str(tmp_path / "python"))
    monkeypatch.setattr(ferramentas.shutil, "which", lambda n: f"/usr/bin/{n}")
    assert ferramentas.localizar("ffmpeg") == "/usr/bin/ffmpeg"


def test_ninguem_procura_ffmpeg_ytdlp_ou_deno_sem_o_localizar():
    """0.3.25: quatro pontos usavam `shutil.which` ou o nome solto, e podiam achar outro
    programa que não o da release (foi assim que o YouTube ficou 3 meses parado)."""
    import re
    from pathlib import Path

    import lupa_recorder

    raiz = Path(lupa_recorder.__file__).parent
    errados = []
    padrao = re.compile(r'shutil\.which\(\s*"(ffmpeg|ffprobe|yt-dlp|deno)"|\[\s*"(ffmpeg|ffprobe|yt-dlp|deno)"\s*,|^\s*"(ffmpeg|ffprobe)",\s*$')
    for arquivo in raiz.rglob("*.py"):
        if arquivo.name == "ferramentas.py":
            continue
        for n, linha in enumerate(arquivo.read_text(encoding="utf-8").splitlines(), 1):
            if padrao.search(linha) and "localizar(" not in linha:
                errados.append(f"{arquivo.relative_to(raiz)}:{n}")
    assert errados == []
