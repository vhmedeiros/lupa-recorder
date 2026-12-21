"""Checagens de pré-condição da máquina (sub-etapa 1.8, adaptação da lista de 16 itens
do plano §1.8 — os 6 itens de DVB ficam de fora até a 1.3 / GRV-01).

Cada checagem é uma função pura de orquestração sobre I/O injetável — dá pra testar a
lógica de aprovação/reprovação sem `ffmpeg`, `chrony` ou rede de verdade. `rodar_todas`
devolve a lista pro `doctor` imprimir, pro `run` decidir se sobe, e pro timer systemd
gravar como evento no catálogo.
"""

from __future__ import annotations

import json
import shutil
import socket
import subprocess
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from enum import StrEnum
from pathlib import Path

from lupa_recorder.config import Config, Protocol, UrlResolver
from lupa_recorder.ferramentas import localizar

OFFSET_RELOGIO_MAX_S = 2.0  # plano §1.8 / §19 gap 2: acima disso, captura não deve começar
HOST_DNS_TESTE = "one.one.one.one"


class Status(StrEnum):
    ok = "ok"
    aviso = "aviso"
    falha = "falha"


@dataclass
class Checagem:
    nome: str
    status: Status
    detalhe: str

    @property
    def simbolo(self) -> str:
        return {Status.ok: "✅", Status.aviso: "⚠️ ", Status.falha: "❌"}[self.status]


# ── executores injetáveis (trocados por fakes no teste) ──────────────────────


def _rodar(cmd: list[str], timeout: float = 10) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)


Rodar = Callable[[list[str]], subprocess.CompletedProcess]


# ── checagens individuais ────────────────────────────────────────────────────


IDADE_MAX_YTDLP_DIAS = 60  # o YouTube quebra extrações com frequência; acima disso, atualizar


def _versao(caminho: str, rodar: Rodar) -> str | None:
    """Primeira linha de `<ferramenta> --version`/`-version`; None se não deu pra ler."""
    flag = "-version" if Path(caminho).name in ("ffmpeg", "ffprobe") else "--version"
    try:
        proc = rodar([caminho, flag])
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    return proc.stdout.strip().splitlines()[0]


def _idade_ytdlp_dias(versao: str, hoje: date) -> int | None:
    """yt-dlp versiona por data: `2026.11.23` (às vezes com sufixo `.123456`)."""
    try:
        ano, mes, dia = (int(x) for x in versao.split(".")[:3])
        return (hoje - date(ano, mes, dia)).days
    except ValueError:
        return None


# ffmpeg do apt do Debian 12 (decisão de 06/12/2026): o Debian só aplica correções dentro da 5.1,
# por isso não travamos o pacote (travar bloquearia as correções de segurança). Se a linha mudar
# (outro Debian, outro repositório), os comandos de captura e corte precisam ser revalidados.
FFMPEG_LINHA_ESPERADA = "5.1"


def checar_ferramentas(
    cfg: Config | None = None,
    *,
    which: Callable[[str], str | None] = localizar,
    rodar: Rodar = _rodar,
    hoje: date | None = None,
) -> list[Checagem]:
    out = []
    for ferramenta in ("ffmpeg", "ffprobe"):
        caminho = which(ferramenta)
        if caminho:
            versao = _versao(caminho, rodar) if ferramenta == "ffmpeg" else None
            status = Status.ok
            if versao and not versao.startswith(f"ffmpeg version {FFMPEG_LINHA_ESPERADA}."):
                status = Status.aviso
                versao += (f" — esperado {FFMPEG_LINHA_ESPERADA}.x (Debian 12); revalide captura e corte "
                           "antes de seguir com esta versão")
            out.append(Checagem(ferramenta, status, versao or caminho))
        else:
            out.append(Checagem(ferramenta, Status.falha, "não encontrado no PATH"))

    fontes_youtube = (
        sum(s.protocol == Protocol.youtube for s in cfg.channels.sources) if cfg is not None else 0
    )

    # com fonte protocol=youtube cadastrada, yt-dlp/deno ausente não é inconveniência: aquela
    # captura fica em loop de erro pra sempre. Vira falha pra aparecer no `doctor`.
    caminho = which("yt-dlp")
    if caminho:
        versao = _versao(caminho, rodar)
        idade = _idade_ytdlp_dias(versao, hoje or date.today()) if versao else None
        if idade is not None and idade > IDADE_MAX_YTDLP_DIAS:
            out.append(
                Checagem(
                    "yt-dlp",
                    Status.aviso,
                    f"{versao} tem {idade} dias — o YouTube costuma quebrar versões velhas; "
                    "atualize o pin no pyproject.toml e publique uma release",
                )
            )
        else:
            out.append(Checagem("yt-dlp", Status.ok, versao or caminho))
    elif fontes_youtube:
        out.append(
            Checagem(
                "yt-dlp",
                Status.falha,
                f"ausente e {fontes_youtube} fonte(s) protocol=youtube cadastrada(s) — reinstale a release",
            )
        )
    else:
        out.append(Checagem("yt-dlp", Status.aviso, "ausente — só bloqueia fontes protocol=youtube"))

    caminho = which("deno")
    if caminho:
        out.append(Checagem("deno", Status.ok, _versao(caminho, rodar) or caminho))
    elif fontes_youtube:
        out.append(
            Checagem(
                "deno",
                Status.falha,
                "ausente — o YouTube exige runtime de JS pro yt-dlp; reinstale a release",
            )
        )
    else:
        out.append(Checagem("deno", Status.aviso, "ausente — só bloqueia fontes protocol=youtube"))
    return out


def _abrir_chromium(abrir_de_verdade: bool) -> str:
    """Caminho (e versão, se abrir) do Chromium da release. Erro vira exceção com a 1ª linha."""
    import os

    from lupa_recorder.resolve.navegador import ARGS_CHROMIUM, PASTA_NAVEGADOR

    os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(PASTA_NAVEGADOR))
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        caminho = p.chromium.executable_path
        if not Path(caminho).exists():
            raise FileNotFoundError(f"Chromium ausente em {caminho}")
        if not abrir_de_verdade:
            return caminho
        navegador = p.chromium.launch(headless=True, args=ARGS_CHROMIUM)
        try:
            return f"Chromium {navegador.version}"
        finally:
            navegador.close()


def checar_navegador(cfg: Config | None, *, abrir: Callable[[bool], str] = _abrir_chromium) -> Checagem:
    """0.3.34 (E4): o Chromium do `url_resolver=navegador`. Com canal usando, abre de verdade (pega
    biblioteca do sistema faltando e trava do serviço) e a falta é falha; sem canal, só confere."""
    canais = sum(s.url_resolver == UrlResolver.navegador for s in cfg.channels.sources) if cfg is not None else 0
    try:
        detalhe = abrir(bool(canais))
    except Exception as exc:  # noqa: BLE001
        primeira = (str(exc).strip().splitlines() or [type(exc).__name__])[0][:200]
        if canais:
            return Checagem("navegador", Status.falha, f"{canais} canal(is) url_resolver=navegador e o Chromium não "
                            f"abre: {primeira} — reinstale a release")
        return Checagem("navegador", Status.aviso, f"Chromium indisponível ({primeira}) — só bloqueia canais "
                        "url_resolver=navegador")
    return Checagem("navegador", Status.ok, detalhe)


def _parsear_offset_chrony(saida: str) -> float | None:
    """`System time     : 0.000000123 seconds slow of NTP time` → 1.23e-7."""
    for linha in saida.splitlines():
        if linha.strip().startswith("System time"):
            partes = linha.split(":", 1)[1].split()
            try:
                return abs(float(partes[0]))
            except (IndexError, ValueError):
                return None
    return None


def chrony_sincronizado(saida: str) -> bool:
    """`Leap status : Not synchronised` (achado de 06/12/2026, conferido com o chrony do Debian 12):
    sem servidor de hora, o chrony mostra `System time : 0.000000000` — diferença zero — e a
    checagem dizia "sincronizado (offset 0 ms)". O que vale é o `Leap status`."""
    for linha in saida.splitlines():
        if linha.strip().startswith("Leap status"):
            return "not synchronised" not in linha.lower()
    return True  # saída sem a linha (versão antiga do chrony): fica só o offset


def checar_relogio(*, which=shutil.which, rodar: Rodar = _rodar) -> Checagem:
    """`chrony` é obrigatório (plano §1.8) e o offset tem que ser < 2s (gap 2) — um
    gravador com relógio errado nomeia os segmentos na hora errada e a barra do dia fica
    mentindo. `aviso` (não `falha`) quando o `chrony` está ausente: quem decide barrar a
    captura é o `run`, e barrar por falta de pacote numa máquina de teste é pior que
    gravar com um relógio provavelmente ok."""
    if not which("chronyc"):
        return Checagem("relógio", Status.aviso, "chronyc ausente — instale chrony (bootstrap.sh faz)")
    try:
        proc = rodar(["chronyc", "tracking"])
    except (OSError, subprocess.SubprocessError) as exc:
        return Checagem("relógio", Status.aviso, f"chronyc falhou: {exc}")
    if proc.returncode != 0:
        return Checagem("relógio", Status.aviso, "chronyc tracking retornou erro (chrony parado?)")
    if not chrony_sincronizado(proc.stdout):
        return Checagem("relógio", Status.falha, "não sincronizado — o chrony não alcança nenhum servidor de hora")
    offset = _parsear_offset_chrony(proc.stdout)
    if offset is None:
        return Checagem("relógio", Status.aviso, "não consegui ler o offset da saída do chronyc")
    if offset > OFFSET_RELOGIO_MAX_S:
        return Checagem("relógio", Status.falha, f"offset {offset:.3f}s > {OFFSET_RELOGIO_MAX_S:.0f}s")
    return Checagem("relógio", Status.ok, f"sincronizado (offset {offset * 1000:.0f} ms)")


def checar_config(cfg: Config | None, erro_carga: str | None) -> list[Checagem]:
    if cfg is None:
        return [Checagem("config", Status.falha, erro_carga or "agent.toml/channels.yaml inválidos")]
    n = len(cfg.channels.sources)
    out = [Checagem("config", Status.ok, f"agent.toml + channels.yaml válidos ({n} fonte(s))")]
    problemas = cfg.validate_environment()
    if problemas:
        out.extend(Checagem("volumes", Status.falha, p) for p in problemas)
    else:
        out.append(Checagem("volumes", Status.ok, "data_root e system_root existem e têm espaço"))
    for fonte in cfg.channels.sources:
        if fonte.protocol == Protocol.youtube and _url_de_video_avulso(fonte.url or ""):
            out.append(
                Checagem(
                    f"url {fonte.slug}",
                    Status.aviso,
                    "aponta pra um vídeo (watch?v=/youtu.be) — o ID muda quando a live reinicia "
                    "e a fonte morre; use https://www.youtube.com/@canal/live",
                )
            )
    return out


def _url_de_video_avulso(url: str) -> bool:
    """Achado de campo 01/12/2026: `watch?v=<id>` da TV Assembleia morreu em 01/09 quando a
    transmissão reiniciou com outro ID; a fonte ficou 3 meses em loop de erro."""
    return any(t in url for t in ("watch?v=", "youtu.be/", "youtube.com/live/"))


def checar_placas_captura(cfg: Config | None, *, existe=lambda c: Path(c).exists()) -> list[Checagem]:
    """Fontes `protocol=v4l2`: o device de vídeo existe? Duas fontes no mesmo device? (Placas
    iguais repetem o nome em /dev/v4l/by-id — por isso o cadastro é por by-path; dois
    cadastros apontando pro mesmo device é erro de digitação que só aparece como uma fonte
    eternamente em "device ocupado".)"""
    if cfg is None:
        return []
    fontes = [s for s in cfg.channels.sources if s.protocol == Protocol.v4l2]
    out = []
    vistos: dict[str, str] = {}
    for fonte in fontes:
        dev = fonte.video_device or ""
        if dev in vistos:
            out.append(
                Checagem(
                    f"placa {fonte.slug}",
                    Status.falha,
                    f"{dev} já é usado pela fonte {vistos[dev]} — a placa só abre pra um processo",
                )
            )
            continue
        vistos[dev] = fonte.slug
        if existe(dev):
            out.append(Checagem(f"placa {fonte.slug}", Status.ok, dev))
        else:
            out.append(
                Checagem(
                    f"placa {fonte.slug}",
                    Status.falha,
                    f"{dev} não existe — placa desconectada ou em outra porta USB",
                )
            )
    return out


def checar_escrita(cfg: Config | None) -> list[Checagem]:
    if cfg is None:
        return []
    out = []
    for nome, caminho in (
        ("data_root", cfg.agent.paths.data_root),
        ("system_root", cfg.agent.paths.system_root),
    ):
        teste = caminho / ".lupa-recorder-write-test"
        try:
            teste.write_bytes(b"x")
            teste.unlink()
            out.append(Checagem(f"escrita {nome}", Status.ok, "gravável"))
        except OSError as exc:
            out.append(Checagem(f"escrita {nome}", Status.falha, f"não gravável: {exc}"))
    return out


def checar_sobras(cfg: Config | None, agora: float | None = None) -> list[Checagem]:
    """`.part`/`.remux` com mais de 1 dia: sobra de recuperação interrompida ou de canal parado.
    Só avisa — o `recover` do próximo boot trata o `.part`; apagar à mão é decisão do operador."""
    if cfg is None or not cfg.agent.paths.data_root.is_dir():
        return []
    limite = (agora or time.time()) - 24 * 3600
    sobras = [
        p for p in cfg.agent.paths.data_root.glob("*/*/*")
        if p.name.endswith((".part", ".remux")) and p.stat().st_mtime < limite
    ]
    if not sobras:
        return [Checagem("sobras no acervo", Status.ok, "nenhum .part/.remux com mais de 1 dia")]
    return [Checagem("sobras no acervo", Status.aviso,
                     f"{len(sobras)} .part/.remux com mais de 1 dia (ex.: {sobras[0].name})")]


def checar_porta_http(cfg: Config | None) -> Checagem:
    if cfg is None:
        return Checagem("porta HTTP", Status.aviso, "config não carregou")
    porta = cfg.agent.http.port
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", porta))
        return Checagem("porta HTTP", Status.ok, f"{porta}/tcp livre")
    except OSError:
        pass
    finally:
        s.close()

    # porta ocupada — o caso normal é o próprio serviço rodando. Confirma batendo no
    # /v1/health: se responder no formato do agente, é ✅ (não um aviso permanente que
    # polui o `doctor` toda vez que o timer roda com o serviço no ar).
    if _health_responde(porta):
        return Checagem("porta HTTP", Status.ok, f"{porta}/tcp em uso pelo próprio lupa-recorder")
    return Checagem(
        "porta HTTP", Status.aviso, f"{porta}/tcp ocupada por outro processo (não é o lupa-recorder)"
    )


def _health_responde(porta: int, *, abrir=urllib.request.urlopen) -> bool:
    url = f"http://127.0.0.1:{porta}/v1/health"
    try:
        with abrir(url, timeout=2) as resp:
            bruto = resp.read()
    except urllib.error.HTTPError as exc:
        bruto = exc.read()  # /v1/health devolve 503 quando degradado — ainda é o agente
    except (urllib.error.URLError, OSError):
        return False
    try:
        corpo = json.loads(bruto)
    except ValueError:
        return False
    return isinstance(corpo, dict) and "uptime_s" in corpo


def checar_dns(*, resolver=socket.getaddrinfo) -> Checagem:
    try:
        resolver(HOST_DNS_TESTE, 443)
        return Checagem("DNS", Status.ok, f"resolve {HOST_DNS_TESTE}")
    except OSError as exc:
        return Checagem("DNS", Status.aviso, f"não resolveu {HOST_DNS_TESTE}: {exc}")


def checar_tailscale(*, which=shutil.which, rodar: Rodar = _rodar) -> Checagem:
    if not which("tailscale"):
        return Checagem("tailscale", Status.aviso, "ausente — a Lupa não vai enxergar este gravador")
    try:
        proc = rodar(["tailscale", "status"])
    except (OSError, subprocess.SubprocessError) as exc:
        return Checagem("tailscale", Status.aviso, f"tailscale status falhou: {exc}")
    if proc.returncode != 0:
        return Checagem("tailscale", Status.aviso, "não autenticado (rode `tailscale up`)")
    return Checagem("tailscale", Status.ok, "conectado")


def checar_dvb() -> Checagem:
    return Checagem(
        "DVB", Status.aviso, "adaptadores/sinal/kernel homologado — checagem adiada com GRV-01"
    )


# ── orquestração ────────────────────────────────────────────────────────────


def rodar_todas(
    cfg: Config | None,
    *,
    erro_carga_config: str | None = None,
    incluir_rede: bool = True,
) -> list[Checagem]:
    out: list[Checagem] = []
    out.extend(checar_ferramentas(cfg))
    out.append(checar_navegador(cfg))
    out.append(checar_relogio())
    out.extend(checar_config(cfg, erro_carga_config))
    out.extend(checar_placas_captura(cfg))
    out.extend(checar_escrita(cfg))
    out.extend(checar_sobras(cfg))
    out.append(checar_porta_http(cfg))
    if incluir_rede:
        out.append(checar_dns())
        out.append(checar_tailscale())
    out.append(checar_dvb())
    return out


def resumir(checagens: list[Checagem]) -> tuple[int, int, int]:
    """`(ok, avisos, falhas)`."""
    return (
        sum(c.status == Status.ok for c in checagens),
        sum(c.status == Status.aviso for c in checagens),
        sum(c.status == Status.falha for c in checagens),
    )


def linha_de_evento(checagens: list[Checagem]) -> str:
    """Resumo de uma linha pro evento no catálogo / `/v1/health`."""
    ok, avisos, falhas = resumir(checagens)
    if falhas:
        nomes = ", ".join(c.nome for c in checagens if c.status == Status.falha)
        return f"doctor: {falhas} falha(s) ({nomes}), {avisos} aviso(s), {ok} ok"
    return f"doctor: verde — {ok} ok, {avisos} aviso(s)"
