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
