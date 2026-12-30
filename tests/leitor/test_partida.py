"""O leitor inteiro no ar (`lupa-leitor run`), com um canal e uma Lupa de mentira.

0.1.19: a 0.1.18 caía na partida nas duas máquinas. O gerente (código do gravador) passou a ler
`url_resolver`, que o canal do leitor não tem, e nenhum teste subia o leitor com um canal."""

from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest


@pytest.mark.skipif(os.name == "nt", reason="para o processo com SIGTERM")
def test_leitor_sobe_com_canal_atende_e_da_sinal(tmp_path):
    recebidos, pedidos = [], []

    class Lupa(BaseHTTPRequestHandler):
        def _responder(self):
            pedidos.append(self.path)
            corpo = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            if "heartbeat" in self.path:
                recebidos.append(json.loads(corpo))
            if "heartbeat" not in self.path:  # nada de novo: sem clipe para cortar nem configuração
                self.send_response(204)
                return self.end_headers()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b"{}")

        do_GET = do_POST = _responder

        def log_message(self, *a):
            pass

    lupa = ThreadingHTTPServer(("127.0.0.1", 0), Lupa)
    threading.Thread(target=lupa.serve_forever, daemon=True).start()
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        porta = s.getsockname()[1]

    pasta = tmp_path / "legado"
    (pasta / datetime.now().strftime("%Y-%m-%d") / "Band").mkdir(parents=True)
    toml, canais = tmp_path / "leitor.toml", tmp_path / "canais.yaml"
    toml.write_text(f"""
[agent]
name = "leitor-teste"
[paths]
system_root = '{tmp_path / "dados"}'
data_root = '{tmp_path / "temp"}'
[legado]
raizes = ['{pasta}']
[security]
hmac_secret = "{'s' * 40}"
[http]
port = {porta}
bind_tailnet = false
[lupa]
url = "http://127.0.0.1:{lupa.server_address[1]}"
recorder_key = "lrk_teste_0123456789abcdef"
""", encoding="utf-8")
    canais.write_text(json.dumps({"sources": [
        {"id": 1, "slug": "tv-band", "kind": "tv", "pasta": f"{pasta}/{{data}}/Band"},
        {"id": 2, "slug": "radio-x", "kind": "radio", "pasta": f"{pasta}/{{data}}/Radio"},
    ]}), encoding="utf-8")

    log = tmp_path / "log.txt"
    with log.open("w") as saida:
        proc = subprocess.Popen([sys.executable, "-c", "from lupa_leitor.cli import main; raise SystemExit(main())",
                                 "run", "--config", str(toml), "--canais", str(canais)], stdout=saida, stderr=saida)
    try:
        status, fim = None, time.time() + 20
        while time.time() < fim and proc.poll() is None and not (status and recebidos):
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{porta}/v1/health", timeout=2) as r:
                    status = r.status
            except urllib.error.HTTPError as exc:
                status = exc.code  # respondeu: está atendendo
            except OSError:
                pass
            time.sleep(0.2)
        time.sleep(1)
        assert proc.poll() is None, log.read_text()[-3000:]
        assert status, log.read_text()[-3000:]
        assert recebidos and recebidos[0]["agente"] == "lupa-leitor", (pedidos, log.read_text()[-3000:])
        assert {f["slug"] for f in recebidos[0]["fontes"]} == {"tv-band", "radio-x"}
        assert "Traceback" not in log.read_text(), log.read_text()[-3000:]
    finally:
        if proc.poll() is None:
            proc.send_signal(signal.SIGTERM)
        assert proc.wait(timeout=20) is not None
        lupa.shutdown()
