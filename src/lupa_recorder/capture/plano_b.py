"""Plano B da rádio que muda de servidor (0.3.35, E4b do plano de renovação de link, decisão D8).

Canal de link fixo (`url_resolver=static`) com `pagina_url`: quando o link **morre de vez** (erro de
endereço 3 vezes seguidas), o gravador procura o link novo na página da rádio com o resolvedor
`navegador`, confere que é a rádio ao vivo e não um anúncio, passa a gravar com ele e avisa a Lupa,
que troca o link do canal guardando o anterior.

- **Erro de endereço** (`classificar_queda`): HTTP 404, 410, 403, 401 ou servidor que não existe
  (DNS). Servidor que não responde, lento ou 5xx é queda passageira: não dispara nada.
- **Confere** (`confirmar_ao_vivo`): link diferente do antigo, que responde **sem cabeçalhos** (link
  fixo tem que funcionar sozinho), sem duração fixa no `ffprobe` (anúncio é um arquivo com fim) e com
  20 s de áudio no ffmpeg.
- **Link com token** (`parece_token`) não vira link fixo: o gravador usa agora, mas não avisa a Lupa
  como fixo; o caminho é trocar o canal para `url_resolver=navegador`.
- **Limites** (`EstadoPlanoB`): procura que falhou espera 1 h; no máximo 3 trocas em 24 h, depois para
  e alerta.
"""

from __future__ import annotations

import re
import socket
import subprocess
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field

from lupa_recorder.ferramentas import localizar
from lupa_recorder.resolve.base import ResolvedInput, ResolveError

ERROS_PARA_PROCURAR = 3
ESPERA_APOS_PROCURA_FALHA_S = 3600.0
TROCAS_POR_DIA = 3
SEGUNDOS_DE_AUDIO = 20
CODIGOS_DE_ENDERECO = {401, 403, 404, 410}
USER_AGENT = "Lavf/59.27.100"  # o mesmo do ffmpeg 5.1 (teste_link.py)

ENDERECO, PASSAGEIRO, RESPONDE = "endereco", "passageiro", "responde"
_TEMPO = re.compile(r"time=(\d+):(\d+):(\d+(?:\.\d+)?)")


def classificar_queda(url: str, *, abrir=urllib.request.urlopen, timeout_s: float = 10) -> str:
    """Por que o link fixo não grava: `endereco` (morreu de vez), `passageiro` ou `responde`."""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with abrir(req, timeout=timeout_s) as resp:
            resp.read(1)
        return RESPONDE
    except urllib.error.HTTPError as exc:
        return ENDERECO if exc.code in CODIGOS_DE_ENDERECO else PASSAGEIRO
    except urllib.error.URLError as exc:
        return ENDERECO if isinstance(exc.reason, socket.gaierror) else PASSAGEIRO
    except (TimeoutError, OSError, ValueError):
        return PASSAGEIRO


def _rodar(cmd: list[str], timeout: float) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)  # noqa: S603


def _segundos(texto: str) -> float:
    achados = _TEMPO.findall(texto)
    if not achados:
        return 0.0
    h, m, s = achados[-1]
    return int(h) * 3600 + int(m) * 60 + float(s)


def confirmar_ao_vivo(
    url: str,
    *,
    testar: Callable[[ResolvedInput], None],
    rodar: Callable[[list[str], float], subprocess.CompletedProcess] = _rodar,
) -> None:
    """Levanta `ResolveError` (com o motivo, sem o link) se o link achado não for a rádio ao vivo."""
    testar(ResolvedInput(urls=[url]))  # responde sem cabeçalhos
    ffprobe = localizar("ffprobe") or "ffprobe"
    sonda = rodar([ffprobe, "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0",
                   "-rw_timeout", "15000000", url], 30)
    duracao = (sonda.stdout or "").strip()
    try:
        if float(duracao) > 0:
            raise ResolveError(f"achei só um arquivo de {float(duracao):.0f} s (anúncio?), não a rádio ao vivo")
    except ValueError:
        pass  # "N/A": stream ao vivo, sem duração
    ffmpeg = localizar("ffmpeg") or "ffmpeg"
    teste = rodar([ffmpeg, "-hide_banner", "-nostdin", "-rw_timeout", "15000000", "-i", url, "-vn",
                   "-t", str(SEGUNDOS_DE_AUDIO), "-f", "null", "-"], SEGUNDOS_DE_AUDIO + 40)
    tocou = _segundos(teste.stderr or "")
    if tocou < SEGUNDOS_DE_AUDIO - 2:
        raise ResolveError(f"o link novo só entregou {tocou:.0f} s de áudio (precisa de {SEGUNDOS_DE_AUDIO})")


@dataclass
class EstadoPlanoB:
    """Contadores do plano B de um canal (na memória: reiniciar o serviço zera, o que é aceitável)."""

    erros_seguidos: int = 0
    proxima_procura_em: float = 0.0
    trocas: list[float] = field(default_factory=list)
    esgotado_avisado: bool = False

    def registrar(self, classe: str) -> None:
        self.erros_seguidos = self.erros_seguidos + 1 if classe == ENDERECO else 0

    def trocas_nas_ultimas_24h(self, agora: float) -> int:
        self.trocas = [t for t in self.trocas if agora - t < 86400]
        return len(self.trocas)

    def pode_procurar(self, agora: float) -> bool:
        return (
            self.erros_seguidos >= ERROS_PARA_PROCURAR
            and agora >= self.proxima_procura_em
            and self.trocas_nas_ultimas_24h(agora) < TROCAS_POR_DIA
        )

    def esgotou(self, agora: float) -> bool:
        return self.erros_seguidos >= ERROS_PARA_PROCURAR and self.trocas_nas_ultimas_24h(agora) >= TROCAS_POR_DIA

    def procura_falhou(self, agora: float) -> None:
        self.proxima_procura_em = agora + ESPERA_APOS_PROCURA_FALHA_S

    def trocou(self, agora: float) -> None:
        self.trocas.append(agora)
        self.erros_seguidos = 0
        self.esgotado_avisado = False


