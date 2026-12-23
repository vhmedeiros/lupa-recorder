"""`url_resolver=navegador` (0.3.34, E4 do plano `Lupa/docs/gravacao-tv-radio/renovacao-de-link.md`).

Abre a página do canal (`pagina_url`) num Chromium sem tela e pega o link do stream **no tráfego de
rede**, não na tela: não procura botão nem elemento, só o pedido do m3u8 (ou do áudio). Mudança de
layout do site quebra menos. Serve para canal cujo link vence e só sai da página (Globo, Band, rádio
com token).

- **Um navegador por vez** na máquina (`_FILA`): cada renovação abre, pega o link e fecha. Duas na
  mesma hora esperam a vez. Roda numa thread (API síncrona do Playwright), fora do laço dos canais.
- **Perfil por conta** (`conta`): `/var/lib/lupa-recorder/sessoes/<conta>/`, pasta 0700, onde fica o
  login feito uma vez por uma pessoa (E5). Sem conta, perfil novo e descartado a cada vez. O perfil é
  dado sensível: nunca vai para log nem diagnóstico.
- **Cabeçalhos:** `User-Agent`, `Referer`, `Origin` e `Cookie` do pedido capturado seguem para o
  ffmpeg e para o teste do link (`ResolvedInput.headers`): muitos CDNs recusam o link sem eles.
- **Sessão expirada:** nenhum link apareceu e a página mostra um campo de senha → `SessaoExpirada`
  (`codigo="sessao_expirada"`), para a Lupa pedir o login de novo.
- **Identidade (0.3.40):** o Chromium sem tela se apresenta como `HeadlessChrome`, e o Cloudflare
  (Band) devolve a barreira "Just a moment...". O contexto usa o `User-Agent` do próprio Chromium com
  `HeadlessChrome` trocado por `Chrome` (`_identidade`, lida uma vez por processo).
- **Canal com conta (0.3.44):** abre o perfil no **Chromium completo** sem tela e sem marcas de
  automação (`abrir_perfil`), o mesmo navegador do login remoto. No *headless shell*, a Globo logada
  não tocava o ao vivo (nenhum m3u8) mesmo com o login feito. Sem o completo, cai no shell.
- **Login remoto (0.3.42):** com conta, a captura pega a trava da conta (`sessao.trava_da_conta`) sem
  esperar. Com o `sessao abrir` em curso, falha com `sessao_aberta` e a renovação tenta de novo depois.
- Mensagens de erro **sem link** (só o servidor), como manda a regra do `sem_links`.

O Chromium vem da release (`playwright install --with-deps --only-shell chromium`, em
`PASTA_NAVEGADOR`); o `doctor` confere.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from lupa_recorder.config import Protocol, SourceConfig
from lupa_recorder.resolve.base import ResolvedInput, ResolveError
from lupa_recorder.resolve.sessao import trava_da_conta
from lupa_recorder.resolve.validade import ler_validade

PASTA_NAVEGADOR = Path("/opt/lupa-recorder/navegador")
PASTA_SESSOES = Path("/var/lib/lupa-recorder/sessoes")

ESPERA_LINK_S = 45.0
# 0.3.46: o Globoplay passa um anúncio (.mp4) antes do ao vivo, às vezes mais longo que os 45 s. Se o
# player pediu vídeo ou áudio nesse tempo e o m3u8 não veio, espera mais isto, uma vez só.
ESPERA_ANUNCIO_S = 60.0
ESPERA_PAGINA_S = 30.0
ESPERA_CLIQUE_S = 8.0
PREFIXO_CSS = "css:"
PADRAO_HLS = r"\.m3u8(\?|$)"
PADRAO_AUDIO = r"(\.(mp3|aac|aacp|ogg|opus)(\?|$)|/stream(/|\?|$)|/;|/live(/|\?|$))"
TIPOS_HLS = ("mpegurl",)
TIPOS_AUDIO = ("audio/", "application/ogg")
# 0.3.44: o que passou de vídeo/áudio quando o link não aparece (só extensão e servidor, nunca o link)
PADRAO_MIDIA = re.compile(r"\.(m3u8|mpd|m4s|ts|mp4|aac|mp3)(\?|$)", re.IGNORECASE)
CABECALHOS_REPASSADOS = ("user-agent", "referer", "origin", "cookie")
ARGS_CHROMIUM = [
    "--mute-audio",
    "--autoplay-policy=no-user-gesture-required",
    "--disable-dev-shm-usage",
    "--no-first-run",
]

# o que deixa o Chromium parecido com um Chrome comum (0.3.43 no login remoto; 0.3.44 também na renovação
# de canal com conta): sem `navigator.webdriver` nem `--enable-automation`, em português e no fuso de Brasília
ARGS_SEM_AUTOMACAO = ["--disable-blink-features=AutomationControlled"]
IGNORAR_ARGS_PADRAO = ["--enable-automation"]
OPCOES_PESSOA = {"locale": "pt-BR", "timezone_id": "America/Sao_Paulo"}

_FILA = threading.Lock()
_IDENTIDADE: str | None = None


class SessaoExpirada(ResolveError):
    codigo = "sessao_expirada"


class LinkNaoEncontrado(ResolveError):
    codigo = "link_nao_encontrado"


@dataclass
class Captura:
    url: str
    headers: dict[str, str]


def servidor(url: str) -> str:
    try:
        return urlsplit(url).hostname or "?"
    except ValueError:
        return "?"


def preparar_ambiente() -> None:
    """Aponta o Playwright para o Chromium da release, se a pasta existir e ninguém tiver apontado antes
    (o serviço já define `PLAYWRIGHT_BROWSERS_PATH`; isto vale para o `probe` e o `doctor` à mão). Sem
    a pasta (desenvolvimento, CI), fica o padrão do Playwright."""
    if "PLAYWRIGHT_BROWSERS_PATH" not in os.environ and PASTA_NAVEGADOR.is_dir():
        os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(PASTA_NAVEGADOR)


def pasta_da_conta(conta: str, raiz: Path | None = None) -> Path:
    pasta = (raiz or PASTA_SESSOES) / conta
    pasta.mkdir(parents=True, exist_ok=True)
    pasta.chmod(0o700)
    return pasta


def _bate(url: str, tipo: str, padrao: re.Pattern, tipos: tuple[str, ...]) -> bool:
    return bool(padrao.search(url)) or any(t in tipo for t in tipos)


def _alvo(quadro, clique: str):
    """`css:<seletor>` (0.3.36) = elemento pelo seletor CSS (botão só com ícone, `css:#play`); senão,
    pelo texto do botão."""
    if clique.startswith(PREFIXO_CSS):
        return quadro.locator(clique[len(PREFIXO_CSS):].strip())
    return quadro.get_by_text(clique)


def _clicar(pagina, clique: str, espera_s: float = ESPERA_CLIQUE_S) -> bool:
    """Clica no primeiro elemento que bater, na página **ou dentro de um quadro** (iframe, 0.3.36: o
    player de muita rádio vem num quadro da empresa de streaming). O quadro pode carregar depois da
    página: procura de novo até `espera_s`. Não achou: segue sem clicar (botão que não apareceu
    desta vez, como o aviso de cookies já aceito)."""
    limite = time.monotonic() + espera_s
    while True:
        for quadro in pagina.frames:
            try:
                alvo = _alvo(quadro, clique)
                if alvo.count() > 0:
                    alvo.first.click(timeout=3000)
                    return True
            except Exception:  # noqa: BLE001 - quadro que saiu no meio, seletor ruim, botão escondido
                continue
        if time.monotonic() >= limite:
            return False
        pagina.wait_for_timeout(250)


def _cabecalhos(pedido) -> dict[str, str]:
    todos = pedido.all_headers()
    return {k: v for k, v in ((k.lower(), v) for k, v in todos.items()) if k in CABECALHOS_REPASSADOS and v}


def _escolher(candidatos: list, hls: bool):
    """No HLS, só vale resposta que é playlist (`#EXTM3U`); a principal (com variantes) primeiro."""
    if not hls:
        return candidatos[0] if candidatos else None
    validos = []
    for resposta in candidatos:
        try:
            texto = resposta.text()
        except Exception:  # noqa: BLE001 - resposta que sumiu (página navegou): ignora
            continue
        if texto.lstrip().startswith("#EXTM3U"):
            validos.append((resposta, "#EXT-X-STREAM-INF" in texto))
    principais = [r for r, master in validos if master]
    return (principais or [r for r, _ in validos] or [None])[0]


def resumo_midia(urls: list[str], limite: int = 4) -> str:
    """`3 .mpd (a.globo.com), 12 .m4s (b.globo.com)`: para o erro dizer o que o player pediu."""
    contagem: dict[tuple[str, str], int] = {}
    for url in urls:
        achado = PADRAO_MIDIA.search(urlsplit(url).path + "?")
        if achado:
            chave = (achado.group(1).lower(), servidor(url))
            contagem[chave] = contagem.get(chave, 0) + 1
    itens = sorted(contagem.items(), key=lambda item: -item[1])[:limite]
    return ", ".join(f"{n} .{ext} ({host})" for (ext, host), n in itens)


def _pede_login(pagina) -> bool:
    try:
        return pagina.locator("input[type=password]").count() > 0
    except Exception:  # noqa: BLE001
        return False


def chrome_comum(ua: str) -> str:
    """O `User-Agent` do Chromium sem tela, como o de um Chrome comum."""
    return ua.replace("HeadlessChrome", "Chrome")


def _identidade(p) -> str | None:
    """`User-Agent` do Chromium desta release, sem o `HeadlessChrome`. Lido uma vez (abre um navegador
    vazio por ~1 s). Falhou: `None`, e o contexto fica com o padrão."""
    global _IDENTIDADE
    if _IDENTIDADE is None:
        try:
            navegador = p.chromium.launch(headless=True, args=ARGS_CHROMIUM)
            try:
                _IDENTIDADE = chrome_comum(navegador.new_page().evaluate("navigator.userAgent"))
            finally:
                navegador.close()
        except Exception:  # noqa: BLE001
            return None
    return _IDENTIDADE


def abrir_perfil(p, perfil: str, *, args: list[str] | None = None, ua: str | None = None, avisar=None):
    """Perfil de conta no Chromium completo, como um Chrome comum (login remoto e renovação usam o mesmo
    navegador: a sessão da plataforma não estranha a troca). Sem o completo instalado, cai no shell."""
    opcoes = {
        "headless": True,
        "args": [*ARGS_CHROMIUM, *ARGS_SEM_AUTOMACAO, *(args or [])],
        "ignore_default_args": IGNORAR_ARGS_PADRAO,
        **OPCOES_PESSOA,
        **({"user_agent": ua} if ua else {}),
    }
    try:
        return p.chromium.launch_persistent_context(perfil, channel="chromium", **opcoes)
    except Exception as exc:  # noqa: BLE001 - release sem o Chromium completo
        if avisar:
            avisar(f"  ⚠️ Chromium completo indisponível ({str(exc).splitlines()[0][:100]}); usando o sem tela, "
                   "que o site pode recusar. Reinstale a release.")
        return p.chromium.launch_persistent_context(perfil, **opcoes)


def capturar(
    source: SourceConfig,
    *,
    espera_link_s: float = ESPERA_LINK_S,
    espera_anuncio_s: float = ESPERA_ANUNCIO_S,
    pasta_sessoes: Path | None = None,
    abrir=None,
) -> Captura:
    """Abre a página e devolve o primeiro link de stream que passou. Síncrono: rode numa thread."""
    if abrir is None:
        preparar_ambiente()
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:  # pragma: no cover - release sem o Playwright
            raise ResolveError("Playwright não instalado nesta release; reinstale a release") from exc
        abrir = sync_playwright

    hls = source.protocol == Protocol.hls
    padrao = re.compile(source.padrao_link or (PADRAO_HLS if hls else PADRAO_AUDIO), re.IGNORECASE)
    tipos = TIPOS_HLS if hls else TIPOS_AUDIO
    pagina_url = source.pagina_url or ""
    onde = servidor(pagina_url)

    trava = (
        trava_da_conta(source.conta, pasta_sessoes or PASTA_SESSOES) if source.conta else contextlib.nullcontext()
    )
    with _FILA, trava, abrir() as p:
        navegador = None
        ua = _identidade(p)
        opcoes = {"user_agent": ua} if ua else {}
        try:
            if source.conta:
                contexto = abrir_perfil(p, str(pasta_da_conta(source.conta, pasta_sessoes)), ua=ua)
            else:
                navegador = p.chromium.launch(headless=True, args=ARGS_CHROMIUM)
                contexto = navegador.new_context(**opcoes)
        except Exception as exc:
            raise ResolveError(f"não consegui abrir o navegador: {str(exc).splitlines()[0][:200]}") from exc
        try:
            candidatos: list = []
            vistos_midia: list[str] = []

            def ao_responder(resposta) -> None:
                if len(vistos_midia) < 500:
                    vistos_midia.append(resposta.url)
                if resposta.status < 400 and _bate(
                    resposta.url, (resposta.headers.get("content-type") or "").lower(), padrao, tipos
                ):
                    candidatos.append(resposta)

            contexto.on("response", ao_responder)
            pagina = contexto.new_page()
            try:
                pagina.goto(pagina_url, wait_until="domcontentloaded", timeout=ESPERA_PAGINA_S * 1000)
            except Exception as exc:
                raise ResolveError(f"a página {onde} não abriu: {str(exc).splitlines()[0][:200]}") from exc
            for clique in source.cliques:
                _clicar(pagina, clique)

            limite = time.monotonic() + espera_link_s
            esperou_s = espera_link_s
            prorrogou = False
            escolhida = None
            vistos = 0
            while True:
                if time.monotonic() >= limite:
                    if prorrogou or not espera_anuncio_s or not resumo_midia(vistos_midia):
                        break
                    # o player está tocando algo (o anúncio) e o ao vivo ainda não veio: mais um tempo
                    prorrogou = True
                    limite += espera_anuncio_s
                    esperou_s += espera_anuncio_s
                pagina.wait_for_timeout(500)
                if len(candidatos) > vistos:
                    vistos = len(candidatos)
                    escolhida = _escolher(list(candidatos), hls)
                    if escolhida is not None:
                        break
            if escolhida is None:
                if _pede_login(pagina):
                    if source.conta:
                        raise SessaoExpirada(
                            f"sessão expirada: a página {onde} pediu login de novo; refaça o login da conta "
                            f"{source.conta} no gravador"
                        )
                    raise SessaoExpirada(f"a página {onde} pede login; cadastre uma conta para este canal")
                tipo = "m3u8" if hls else "stream de áudio"
                midia = resumo_midia(vistos_midia)
                raise LinkNaoEncontrado(
                    f"nenhum {tipo} apareceu em {esperou_s:.0f} s na página {onde} "
                    "(o player não tocou, ou o padrão do link não bate)"
                    + (f"; o player pediu: {midia}" if midia else "; nenhum pedido de vídeo ou áudio")
                )
            return Captura(url=escolhida.url, headers=_cabecalhos(escolhida.request))
        finally:
            try:
                contexto.close()
            finally:
                if navegador is not None:
                    navegador.close()


class NavegadorResolver:
    def __init__(self, *, capturador=capturar) -> None:
        self._capturar = capturador

    async def resolve(self, source: SourceConfig) -> ResolvedInput:
        if not source.pagina_url:
            raise ResolveError(f"fonte {source.slug!r}: url_resolver=navegador sem pagina_url.")
        captura = await asyncio.to_thread(self._capturar, source)
        return ResolvedInput(urls=[captura.url], headers=captura.headers, expira_em=ler_validade(captura.url))
