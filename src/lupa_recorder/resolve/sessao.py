"""Login remoto (0.3.42, E5 do plano `Lupa/docs/gravacao-tv-radio/renovacao-de-link.md`, §6).

`lupa-recorder sessao abrir <conta>` abre o perfil da conta (`sessoes/<conta>/`) num Chromium sem tela
com **depuração remota em 127.0.0.1**. Pelo túnel SSH, a pessoa abre `chrome://inspect` no próprio PC,
vê a página e faz o login à mão (o hCaptcha da Globo não deixa automatizar). O login fica no perfil, e
o resolvedor `navegador` passa a usá-lo nas renovações.

- **Trava da conta** (`<conta>.trava`, `flock`): o perfil não pode abrir duas vezes. O resolvedor pega
  a trava sem esperar; se o login remoto está aberto, a renovação falha com `sessao_aberta` e tenta de
  novo em 1, 2, 5 e 10 min (o ffmpeg antigo segue gravando). O `abrir` espera uma renovação em curso.
- **Fecha sozinho** em `DURACAO_S` (15 min), com `sessao fechar`, Ctrl+C ou SIGTERM.
- **Só em 127.0.0.1**: nada sai da máquina sem o túnel SSH (que já passa pela Tailscale).
- **Chromium completo** (0.3.43), não o *headless shell* do resolvedor: o shell não tem plugins nem
  `window.chrome`, e o reCAPTCHA da Conta Globo pedia o desafio de novo a cada vez, sem chegar à
  senha. Também sem as marcas de automação do Playwright (`navigator.webdriver`, `--enable-automation`),
  em português e no fuso de Brasília. Sem o completo instalado, cai no shell com um aviso.
- O arquivo `<conta>.sessao.json` diz que há uma sessão aberta (processo e hora de fechar): é o que o
  `fechar` e o `estado` leem. Nada de cookie ou senha sai daqui.
"""

from __future__ import annotations

import contextlib
import json
import os
import signal
import socket
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from lupa_recorder.resolve.base import ResolveError

PORTA_PADRAO = 9222
DURACAO_S = 15 * 60
ESPERA_TRAVA_S = 120.0  # uma renovação em curso leva até ~80 s (página + espera do link)
ESPERA_FECHAR_S = 15.0
# o que deixa o Chromium da sessão parecido com um Chrome comum (ver docstring)
ARGS_SEM_AUTOMACAO = ["--disable-blink-features=AutomationControlled"]
IGNORAR_ARGS_PADRAO = ["--enable-automation"]
OPCOES_PESSOA = {"locale": "pt-BR", "timezone_id": "America/Sao_Paulo"}


class ContaEmUso(ResolveError):
    codigo = "sessao_aberta"


@dataclass
class EstadoSessao:
    aberta: bool
    pid: int | None = None
    fecha_em: float | None = None
    porta: int | None = None
    perfil_existe: bool = False
    perfil_usado_em: float | None = None


def _caminho_trava(conta: str, raiz: Path) -> Path:
    return raiz / f"{conta}.trava"


def caminho_estado(conta: str, raiz: Path) -> Path:
    return raiz / f"{conta}.sessao.json"


@contextlib.contextmanager
def trava_da_conta(conta: str, raiz: Path, *, esperar_s: float = 0.0) -> Iterator[None]:
    """Uso exclusivo do perfil da conta, entre processos (o serviço e o `sessao abrir` à mão). Sem esperar
    (`esperar_s=0`), ocupada → `ContaEmUso` na hora."""
    import fcntl  # aqui, não no topo: o lupa-leitor (Windows) importa o núcleo e não tem fcntl

    raiz.mkdir(parents=True, exist_ok=True)
    fd = os.open(_caminho_trava(conta, raiz), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        limite = time.monotonic() + esperar_s
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= limite:
                    raise ContaEmUso(
                        f"a conta {conta} está com o login remoto aberto (ou numa renovação); "
                        "a renovação fica para depois e o canal segue gravando"
                    ) from None
                time.sleep(0.5)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def porta_livre(porta: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        try:
            s.bind(("127.0.0.1", porta))
        except OSError:
            return False
    return True


def _processo_vivo(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def ler_estado(conta: str, raiz: Path) -> EstadoSessao:
    perfil = raiz / conta
    usado_em = None
    if perfil.is_dir():
        with contextlib.suppress(OSError):
            usado_em = max((p.stat().st_mtime for p in perfil.rglob("*") if p.is_file()), default=None)
    base = {"perfil_existe": perfil.is_dir(), "perfil_usado_em": usado_em}
    try:
        dados = json.loads(caminho_estado(conta, raiz).read_text())
    except (OSError, ValueError):
        return EstadoSessao(aberta=False, **base)
    pid = int(dados.get("pid") or 0)
    if not pid or not _processo_vivo(pid):
        return EstadoSessao(aberta=False, **base)  # sobra de uma sessão que caiu
    return EstadoSessao(aberta=True, pid=pid, fecha_em=dados.get("fecha_em"), porta=dados.get("porta"), **base)


def fechar(conta: str, raiz: Path, *, espera_s: float = ESPERA_FECHAR_S) -> bool:
    """Pede para a sessão aberta fechar (SIGTERM) e espera ela sair. `False` se não havia sessão."""
    estado = ler_estado(conta, raiz)
    if not estado.aberta or estado.pid is None:
        caminho_estado(conta, raiz).unlink(missing_ok=True)
        return False
    os.kill(estado.pid, signal.SIGTERM)
    limite = time.monotonic() + espera_s
    while time.monotonic() < limite and _processo_vivo(estado.pid):
        time.sleep(0.2)
    return True


def abrir(
    conta: str,
    url: str,
    raiz: Path,
    *,
    porta: int = PORTA_PADRAO,
    duracao_s: float = DURACAO_S,
    abrir_playwright=None,
    avisar=print,
    esperar_trava_s: float = ESPERA_TRAVA_S,
) -> None:
    """Abre o perfil da conta com depuração remota e segura até fechar (tempo, `fechar`, Ctrl+C). Bloqueia."""
    from lupa_recorder.resolve.navegador import (
        ARGS_CHROMIUM,
        _identidade,
        pasta_da_conta,
        preparar_ambiente,
    )

    if not porta_livre(porta):
        raise ResolveError(f"a porta {porta} já está em uso nesta máquina; escolha outra com --porta")
    if abrir_playwright is None:
        preparar_ambiente()
        from playwright.sync_api import sync_playwright

        abrir_playwright = sync_playwright

    parar = {"motivo": ""}

    def pedir_parada(signum, _frame) -> None:
        parar["motivo"] = "pedido de fechar" if signum == signal.SIGTERM else "Ctrl+C"

    anteriores = {s: signal.signal(s, pedir_parada) for s in (signal.SIGTERM, signal.SIGINT)}
    try:
        if esperar_trava_s:
            avisar("▸ Esperando a conta ficar livre (uma renovação pode estar em curso)…")
        with trava_da_conta(conta, raiz, esperar_s=esperar_trava_s), abrir_playwright() as p:
            ua = _identidade(p)
            opcoes = {
                "headless": True,
                "args": [*ARGS_CHROMIUM, *ARGS_SEM_AUTOMACAO,
                         f"--remote-debugging-port={porta}", "--remote-debugging-address=127.0.0.1"],
                "ignore_default_args": IGNORAR_ARGS_PADRAO,
                **OPCOES_PESSOA,
                **({"user_agent": ua} if ua else {}),
            }
            perfil = str(pasta_da_conta(conta, raiz))
            # o estado vai antes do navegador: com a porta aberta, o `sessao estado` já diz "aberta"
            estado = caminho_estado(conta, raiz)
            fecha_em = time.time() + duracao_s
            contexto = None
            try:
                estado.write_text(json.dumps({"pid": os.getpid(), "fecha_em": fecha_em, "porta": porta}))
                estado.chmod(0o600)
                try:
                    contexto = p.chromium.launch_persistent_context(perfil, channel="chromium", **opcoes)
                except Exception as exc:  # noqa: BLE001 - release sem o Chromium completo
                    avisar(f"  ⚠️ Chromium completo indisponível ({str(exc).splitlines()[0][:100]}); usando o "
                           "sem tela, que o captcha pode recusar. Reinstale a release.")
                    contexto = p.chromium.launch_persistent_context(perfil, **opcoes)
                fechou = {"sim": False}
                contexto.on("close", lambda *_: fechou.update(sim=True))
                pagina = contexto.pages[0] if contexto.pages else contexto.new_page()
                if url:
                    try:
                        pagina.goto(url, wait_until="domcontentloaded", timeout=30_000)
                    except Exception as exc:  # noqa: BLE001 - a pessoa ainda pode navegar pelo inspect
                        avisar(f"  ⚠️ a página não abriu sozinha ({str(exc).splitlines()[0][:120]}); "
                               "navegue pelo inspect")
                avisar(f"▸ Sessão aberta: conta {conta}, depuração em 127.0.0.1:{porta}, "
                       f"fecha às {time.strftime('%H:%M', time.localtime(fecha_em))}")
                limite = time.monotonic() + duracao_s
                while not parar["motivo"] and not fechou["sim"]:
                    if time.monotonic() >= limite:
                        parar["motivo"] = f"{duracao_s / 60:.0f} min"
                        break
                    try:
                        pagina.wait_for_timeout(500)  # deixa o Playwright atender os eventos
                    except Exception:  # noqa: BLE001 - a aba foi fechada pelo inspect
                        if not contexto.pages:
                            break
                        pagina = contexto.pages[0]
                avisar(f"▸ Fechando a sessão ({parar['motivo'] or 'navegador fechado'})")
            finally:
                estado.unlink(missing_ok=True)
                if contexto is not None:
                    with contextlib.suppress(Exception):
                        contexto.close()
    finally:
        for s, h in anteriores.items():
            signal.signal(s, h)
