"""CLI do lupa-recorder — `lupa-recorder <comando>`.

`probe`/`run`/`status`/`recover`/`doctor`/`bench` completos. `scan`/`signal` (DVB) não
existem — só fazem sentido quando a placa existir (GRV-01).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import signal
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

from lupa_recorder import __version__
from lupa_recorder.bench import escrever as escrever_bench
from lupa_recorder.bench import rodar_bench
from lupa_recorder.capture.fatias import preencher_pendentes as preencher_fatias_pendentes
from lupa_recorder.capture.gerente import GerenteDeFontes
from lupa_recorder.catalog.consertar import achar_errados, consertar, copiar_catalogo
from lupa_recorder.catalog.db import conectar
from lupa_recorder.catalog.models import (
    Event,
    SegmentState,
    listar_eventos,
    listar_segmentos,
    registrar_evento,
)
from lupa_recorder.catalog.recover import reconstruir_catalogo_da_fonte, recuperar_orfaos
from lupa_recorder.config import Config, ConfigError, carregar_canais_tolerante, load_agent_config
from lupa_recorder.health.checks import (
    Status,
    checar_relogio,
    linha_de_evento,
    resumir,
    rodar_todas,
)
from lupa_recorder.http.app import (
    ContextoServidor,
    encerrar_servidores,
    iniciar_servidores,
)
from lupa_recorder.probe import ProbeError, ResultadoProbe, probe, resultado_para_json
from lupa_recorder.retention.gc import executar_loop as executar_loop_gc
from lupa_recorder.sync.clipes import executar_loop as executar_loop_cortes
from lupa_recorder.sync.config_remota import EstadoConfig
from lupa_recorder.sync.config_remota import executar_loop as executar_loop_config
from lupa_recorder.sync.heartbeat import executar_loop as executar_loop_heartbeat
from lupa_recorder.sync.saude import ColetorDeSaude
from lupa_recorder.thumbs.manager import executar_loop as executar_loop_thumbs

NOME_ARQUIVO_CATALOGO = "catalog.sqlite3"

logger = logging.getLogger(__name__)

# Layout de instalação (bootstrap.sh / systemd). Um `lupa-recorder doctor` rodado à mão,
# fora de qualquer diretório, ainda tem que achar a config — o systemd resolve isso com
# WorkingDirectory, mas o operador digitando o comando não.
DIRETORIO_CONFIG_SISTEMA = Path("/var/lib/lupa-recorder")


def _resolver_caminho_config(valor: str) -> Path:
    """`--config`/`--channels`: um caminho absoluto ou que já existe no diretório atual vale
    como veio; o default relativo (`agent.toml`, `channels.yaml`), quando não está aqui, cai
    pro layout de instalação em /var/lib/lupa-recorder."""
    p = Path(valor)
    if p.is_absolute() or p.exists():
        return p
    do_sistema = DIRETORIO_CONFIG_SISTEMA / p.name
    return do_sistema if do_sistema.exists() else p

# Comandos DVB — só fazem sentido quando a placa existir (GRV-01). Ficam registrados
# pra dar uma mensagem clara em vez de "invalid choice" do argparse.
COMANDOS_DVB = {"scan", "signal"}


def _montar_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="lupa-recorder", description="Gravador autônomo de TV/rádio da Lupa.")
    parser.add_argument("--version", action="version", version=f"lupa-recorder {__version__}")
    sub = parser.add_subparsers(dest="comando", required=True)

    p_run = sub.add_parser("run", help="Grava as fontes do channels.yaml e sobe o HTTP local (:8383).")
    p_run.add_argument("--config", default="agent.toml")
    p_run.add_argument("--channels", default="channels.yaml")
    p_run.add_argument(
        "--ignorar-relogio",
        action="store_true",
        help="Sobe a captura mesmo com o relógio fora de sincronia (default: recusa — gap 2).",
    )

    p_status = sub.add_parser("status", help="Mostra o estado atual das capturas.")
    p_status.add_argument("--config", default="agent.toml")
    p_status.add_argument("--channels", default="channels.yaml")

    p_doctor = sub.add_parser("doctor", help="Confere as pré-condições da máquina.")
    p_doctor.add_argument("--config", default="agent.toml")
    p_doctor.add_argument("--channels", default="channels.yaml")
    p_doctor.add_argument("--json", action="store_true", help="Saída em JSON.")
    p_doctor.add_argument(
        "--sem-rede", action="store_true", help="Pula DNS/tailscale (útil pro timer systemd)."
    )

    p_recover = sub.add_parser("recover", help="Varre .part órfão e reconstrói o catálogo.")
    p_recover.add_argument("--config", default="agent.toml")
    p_recover.add_argument("--channels", default="channels.yaml")

    p_consertar = sub.add_parser(
        "consertar-catalogo", help="Mede de novo os blocos com registro errado (sem --aplicar, só mostra)."
    )
    p_consertar.add_argument("--config", default="agent.toml")
    p_consertar.add_argument("--channels", default="channels.yaml")
    p_consertar.add_argument("--aplicar", action="store_true", help="Copia o catálogo e grava o conserto.")

    p_bench = sub.add_parser("bench", help="Mede a capacidade da máquina → system_root/bench.json.")
    p_bench.add_argument("--config", default="agent.toml")
    p_bench.add_argument("--channels", default="channels.yaml")
    p_bench.add_argument("--segundos", type=int, default=60, help="Duração da captura de teste por fonte.")
    p_bench.add_argument("--fontes", help="Só estas fontes (slugs separados por vírgula).")

    for dvb in sorted(COMANDOS_DVB):
        sub.add_parser(dvb, help="DVB — indisponível até a placa existir (GRV-01).")

    p_sessao = sub.add_parser("sessao", help="Login remoto de uma conta (navegador): abrir, fechar, estado.")
    p_sessao.add_argument("acao", choices=["abrir", "fechar", "estado"])
    p_sessao.add_argument("conta", help="Identificador da conta na Lupa (ex.: globo-df).")
    p_sessao.add_argument("--url", help="Página a abrir. Padrão: a página do ao vivo de um canal com esta conta.")
    p_sessao.add_argument("--porta", type=int, default=9222, help="Porta da depuração remota (só 127.0.0.1).")
    p_sessao.add_argument("--minutos", type=int, default=15, help="Fecha sozinho depois disso.")
    p_sessao.add_argument("--channels", default="channels.yaml")

    p_probe = sub.add_parser("probe", help="Testa uma URL de fonte e sugere o cadastro em channels.yaml.")
    p_probe.add_argument("url")
    p_probe.add_argument("--dvb", action="store_true", help="Reservado — DVB ainda não suportado (GRV-01).")
    p_probe.add_argument("--json", action="store_true", help="Saída em JSON (pra tela da Lupa consumir).")
    p_probe.add_argument("--config", default="agent.toml", help="Pra saber o disco livre e projetar retenção.")
    p_probe.add_argument("--segundos", type=int, default=20, help="Duração do teste de captura real.")
    p_probe.add_argument("--sem-captura", action="store_true", help="Pula o teste de captura real (só metadata).")
    # 0.3.34 (E4): testar a receita de um canal url_resolver=navegador antes de cadastrar
    p_probe.add_argument("--navegador", action="store_true",
                         help="A URL é a página do player: abre no Chromium e pega o link no tráfego.")
    p_probe.add_argument("--protocolo", choices=["hls", "http"], default="hls",
                         help="Com --navegador: hls (m3u8, TV) ou http (áudio, rádio).")
    p_probe.add_argument("--conta", help="Com --navegador: slug da conta (perfil com login).")
    p_probe.add_argument("--padrao", help="Com --navegador: expressão do link procurado.")
    p_probe.add_argument("--clique", action="append", default=[], help="Com --navegador: texto do botão a clicar, ou css:<seletor> (ex.: css:#play).")

    return parser


def _url_da_conta(args: argparse.Namespace, conta: str) -> str | None:
    """A página do ao vivo do primeiro canal que usa a conta (channels.yaml), para o `sessao abrir`."""
    try:
        canais, _erros = carregar_canais_tolerante(_resolver_caminho_config(args.channels))
    except ConfigError:
        return None
    for fonte in canais.sources:
        if fonte.conta == conta and fonte.pagina_url:
            return fonte.pagina_url
    return None


def _comando_sessao(args: argparse.Namespace, *, raiz: Path | None = None, abrir=None) -> int:
    """`sessao abrir|fechar|estado <conta>` (0.3.42, E5): login remoto pelo `chrome://inspect`."""
    from lupa_recorder.resolve import sessao
    from lupa_recorder.resolve.base import ResolveError
    from lupa_recorder.resolve.navegador import PASTA_SESSOES

    raiz = raiz or PASTA_SESSOES
    conta = args.conta
    if not re.fullmatch(r"[a-z0-9-]{1,64}", conta):
        print("Erro: a conta é o identificador dela na Lupa (minúsculas, números e hífen).", file=sys.stderr)
        return 1

    if args.acao == "estado":
        e = sessao.ler_estado(conta, raiz)
        if e.aberta:
            fecha = time.strftime("%H:%M", time.localtime(e.fecha_em)) if e.fecha_em else "?"
            print(f"{conta}: sessão ABERTA (processo {e.pid}, porta {e.porta}, fecha às {fecha}); "
                  "renovações desta conta em pausa")
        else:
            print(f"{conta}: sessão fechada")
        if e.perfil_existe and e.perfil_usado_em:
            print(f"  perfil usado pela última vez em {time.strftime('%d/%m %H:%M', time.localtime(e.perfil_usado_em))}")
        elif not e.perfil_existe:
            print("  perfil ainda não existe: faça o primeiro login com `sessao abrir`")
        return 0

    if args.acao == "fechar":
        if sessao.fechar(conta, raiz):
            print(f"{conta}: sessão fechada. A próxima tentativa de renovação já usa o login.")
        else:
            print(f"{conta}: não havia sessão aberta.")
        return 0

    url = args.url or _url_da_conta(args, conta)
    if not url:
        print(f"  (nenhum canal com a conta {conta} tem página do ao vivo; a aba abre vazia, use --url)")
    print(f"""\
▸ Login remoto da conta {conta}
  1. No seu PC, abra o túnel (deixe o terminal aberto):
       ssh -L {args.porta}:127.0.0.1:{args.porta} {os.environ.get("SUDO_USER") or "<usuário>"}@<este gravador>
  2. No Chrome do seu PC: chrome://inspect → Configure… → localhost:{args.porta}
     A aba aparece em "Remote Target": clique em inspect e faça o login na tela.
  3. Terminou: Ctrl+C aqui, ou `lupa-recorder sessao fechar {conta}`. Fecha sozinho em {args.minutos} min.
""")
    try:
        (abrir or sessao.abrir)(conta, url or "", raiz, porta=args.porta, duracao_s=args.minutos * 60)
    except ResolveError as exc:
        print(f"Erro: {exc}", file=sys.stderr)
        return 1
    print(f"{conta}: sessão fechada. A próxima tentativa de renovação já usa o login.")
    return 0


def _comando_probe(args: argparse.Namespace) -> int:
    if args.dvb:
        print("--dvb ainda não é suportado nesta fase (GRV-01 — placa adiada por custo).", file=sys.stderr)
        return 1
    if getattr(args, "navegador", False):
        return _probe_navegador(args)

    disco_livre_gb = None
    dias_retencao = 5
    config_path = _resolver_caminho_config(args.config)
    if config_path.exists():
        try:
            cfg = Config.load(agent_path=config_path, channels_path=_channels_path_ao_lado_do_agent(config_path))
            disco_livre_gb = cfg.agent.paths.disco_do_acervo_disponivel_gb()
        except ConfigError:
            pass  # probe funciona sem config — só perde a projeção de disco

    with tempfile.TemporaryDirectory(prefix="lupa-recorder-probe-") as tmp:
        try:
            resultado = probe(
                args.url,
                disco_livre_gb=disco_livre_gb,
                dias_retencao=dias_retencao,
                testar_captura_real=not args.sem_captura,
                segundos_teste=args.segundos,
                diretorio_scratch=Path(tmp),
            )
        except ProbeError as exc:
            print(f"Erro: {exc}", file=sys.stderr)
            return 1

    if args.json:
        print(json.dumps(resultado_para_json(resultado), ensure_ascii=False, indent=2))
    else:
        _imprimir_resultado_probe(resultado)

    return 1 if resultado.erro and not resultado.alcancavel else 0


def _probe_navegador(args: argparse.Namespace, *, capturar=None, testar=None) -> int:
    """`probe --navegador`: abre a página, mostra o que achou e testa o link, **sem imprimir o link**
    (só o servidor; a saída é colada em conversa). Sugere o cadastro."""
    from pydantic import ValidationError

    from lupa_recorder.config import SourceConfig
    from lupa_recorder.resolve.base import ResolvedInput, ResolveError
    from lupa_recorder.resolve.navegador import capturar as capturar_padrao
    from lupa_recorder.resolve.navegador import servidor
    from lupa_recorder.resolve.teste_link import testar_link
    from lupa_recorder.resolve.validade import ler_validade
    from lupa_recorder.sync.saude import sem_links

    cadastro = {
        "protocol": args.protocolo, "url_resolver": "navegador", "pagina_url": args.url,
        **({"conta": args.conta} if args.conta else {}),
        **({"padrao_link": args.padrao} if args.padrao else {}),
        **({"cliques": args.clique} if args.clique else {}),
    }
    try:
        fonte = SourceConfig(id=1, slug="probe", kind="tv" if args.protocolo == "hls" else "radio", **cadastro)
    except ValidationError as exc:
        print(f"Erro: {exc.errors()[0]['msg'].removeprefix('Value error, ')}", file=sys.stderr)
        return 1
    print(f"▸ Abrindo a página no navegador ({servidor(args.url)})")
    try:
        captura = (capturar or capturar_padrao)(fonte)
    except ResolveError as exc:
        print(f"  ❌ {sem_links(str(exc))}" + (f"  [{exc.codigo}]" if exc.codigo != "erro" else ""))
        return 1
    print(f"  link achado ............. {servidor(captura.url)} (o link não é impresso: pode ter token)")
    print(f"  cabeçalhos repassados ... {', '.join(sorted(captura.headers)) or 'nenhum'}")
    expira = ler_validade(captura.url)
    if expira:
        print(f"  vence em ................ {(expira - time.time()) / 60:.0f} min "
              "(a renovação fica para 30 min antes)")
    else:
        print("  vence em ................ não dá para ler no link (vale o refresh_interval_seconds)")
    try:
        (testar or testar_link)(ResolvedInput(urls=[captura.url], headers=captura.headers), fonte)
    except ResolveError as exc:
        print(f"  teste do link ........... ❌ {sem_links(str(exc))}")
        return 1
    print("  teste do link ........... ✅ responde")
    print("\n▸ Cadastro sugerido (channels.yaml ou tela Gravadores):")
    for chave, valor in cadastro.items():
        print(f"  {chave}: {valor}")
    return 0


def _avisador_de_link(cfg):
    """Plano B da rádio (0.3.35): como avisar a Lupa do link novo. Sem [lupa], ninguém a avisar."""
    lupa = cfg.agent.lupa
    if lupa is None:
        return None
    from lupa_recorder.sync import link_novo

    return lambda slug, url, motivo: link_novo.avisar(lupa.url, lupa.recorder_key, slug, url, motivo)


def _channels_path_ao_lado_do_agent(agent_path: Path) -> Path:
    candidato = agent_path.parent / "channels.yaml"
    return candidato


def _imprimir_resultado_probe(r: ResultadoProbe) -> None:
    print(f"▸ Resolvendo {r.url}")
    print(f"  tipo detectado ......... {r.protocolo_detectado}")
    print(f"  alcançável .............. {'sim' if r.alcancavel else 'não'}" + (
        f" (HTTP, {r.latencia_ms:.0f} ms)" if r.latencia_ms else ""
    ))
    if r.erro:
        print(f"  erro .................... {r.erro}")
    print(f"  token na URL ............ {'sim' if r.tem_token else 'não'}")

    if r.renditions:
        print(f"  renditions disponíveis ({len(r.renditions)}):")
        for rend in r.renditions:
            marca = "  ← recomendada" if rend is r.rendition_recomendada else ""
            resolucao = rend.resolution or "—"
            bw = f"{rend.bandwidth_bps / 1_000_000:.1f} Mbps" if rend.bandwidth_bps else "—"
            print(f"     {resolucao:>10}   {bw:>10}{marca}")

    if r.faixas_audio is not None:
        print(f"  faixas de áudio ......... {r.faixas_audio}")
    if r.legendas is not None:
        print(f"  legendas ................ {r.legendas}")

    if r.captura:
        print(f"\n▸ Teste de captura ({r.captura.duracao_s:.0f}s)")
        print(f"  bitrate real medido ..... {r.captura.bitrate_bps / 1_000_000:.2f} Mbps")
        print(f"  projeção nesta máquina .. {r.captura.gb_por_dia_real:.1f} GB/dia")

    if r.gb_por_dia_projetado is not None:
        dias = r.dias_retencao
        projecao = r.gb_por_dia_projetado * dias
        status = "✅ cabe" if r.cabe_no_disco else "❌ não cabe"
        livre = f"{r.disco_livre_gb:.0f} GB" if r.disco_livre_gb is not None else "?"
        print(f"                           {r.gb_por_dia_projetado:.1f} GB/dia × {dias} dias = {projecao:.0f} GB")
        print(f"                           acervo livre: {livre}   {status}")

    elif r.captura is None and r.renditions and r.rendition_recomendada and r.rendition_recomendada.bandwidth_bps == 0:
        print("\n  (projeção de disco indisponível — rode sem --sem-captura pra medir o bitrate real)")

    print("\n▸ Cadastro sugerido:")
    for chave, valor in r.cadastro_sugerido().items():
        print(f"    {chave:<16} {valor}")


def _carregar_config_tolerante(args: argparse.Namespace) -> tuple[Config | None, str | None]:
    try:
        cfg = Config.load(
            _resolver_caminho_config(args.config), _resolver_caminho_config(args.channels)
        )
        return cfg, None
    except ConfigError as exc:
        return None, str(exc)


def _comando_doctor(args: argparse.Namespace) -> int:
    cfg, erro = _carregar_config_tolerante(args)
    checagens = rodar_todas(cfg, erro_carga_config=erro, incluir_rede=not args.sem_rede)
    ok, avisos, falhas = resumir(checagens)

    if args.json:
        print(
            json.dumps(
                {
                    "resumo": {"ok": ok, "avisos": avisos, "falhas": falhas},
                    "checagens": [
                        {"nome": c.nome, "status": str(c.status), "detalhe": c.detalhe}
                        for c in checagens
                    ],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    else:
        print("== lupa-recorder doctor ==\n")
        for c in checagens:
            print(f"{c.simbolo} {c.nome}: {c.detalhe}")
        print(f"\n{ok} ok · {avisos} aviso(s) · {falhas} falha(s)")

    # registra o resultado no catálogo (alimenta o /v1/health da 1.7) — best-effort
    if cfg is not None:
        try:
            conn = conectar(cfg.agent.paths.system_root / NOME_ARQUIVO_CATALOGO)
            registrar_evento(conn, Event(kind="doctor", message=linha_de_evento(checagens)))
            conn.close()
        except Exception:  # noqa: BLE001 — doctor não pode falhar por causa do catálogo
            pass

    return 1 if falhas else 0


def _live_root_utilizavel(live_root: Path | None) -> Path | None:
    """O ao vivo mora em tmpfs (/run/lupa-recorder, criado pelo systemd). Rodando à mão, fora
    do serviço, a pasta pode não existir nem ser criável — aí o ao vivo fica desligado em vez
    de cada ffmpeg tentar (e falhar) abrir a saída."""
    if live_root is None:
        return None
    alvo = live_root if live_root.exists() else live_root.parent
    if alvo.exists() and os.access(alvo, os.W_OK):
        return live_root
    logger.warning("ao vivo desligado: %s não existe ou não é gravável", live_root)
    return None


def _comando_run(args: argparse.Namespace) -> int:
    # achado ao vivo (2026-08-28): sem isso, `run_forever`/`_matar` logavam sem hora
    # nenhuma — reconstruir a linha do tempo de um `kill -9` real exigia adivinhar pela
    # data de modificação dos arquivos de segmento em vez de olhar o log.
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    cfg = _carregar_config_ou_falhar(args, tolerante=True)
    if cfg is None:
        return 1
    for erro in cfg.erros_canais:
        logging.error("channels.yaml: %s", erro)

    problemas = cfg.validate_environment()
    if problemas:
        for p in problemas:
            print(f"Erro: {p}", file=sys.stderr)
        return 1

    if not cfg.channels.sources:
        # 0.3.12: antes, saía com erro. Tirar o último canal pela Lupa impedia o próximo boot e,
        # com ele, a chegada de uma configuração nova. Agora liga e espera a Lupa.
        logging.warning("nenhum canal no channels.yaml: ligado, esperando a configuração da Lupa")

    # gate de relógio (plano §19 gap 2): um gravador com relógio errado nomeia os
    # segmentos na hora errada e a barra do dia fica mentindo — melhor não gravar.
    relogio = checar_relogio()
    if relogio.status == Status.falha and not args.ignorar_relogio:
        print(f"Erro: relógio fora de sincronia ({relogio.detalhe}).", file=sys.stderr)
        print("       Espere o chrony convergir, ou rode com --ignorar-relogio.", file=sys.stderr)
        return 1
    if relogio.status != Status.ok:
        logging.warning("relógio: %s", relogio.detalhe)

    return asyncio.run(_supervisionar_todas_as_fontes(cfg, _resolver_caminho_config(args.channels)))


def _comando_bench(args: argparse.Namespace) -> int:
    cfg = _carregar_config_ou_falhar(args)
    if cfg is None:
        return 1
    problemas = cfg.validate_environment()
    if problemas:
        for p in problemas:
            print(f"Erro: {p}", file=sys.stderr)
        return 1

    slugs = [s.strip() for s in args.fontes.split(",")] if args.fontes else None
    fontes = [f for f in cfg.channels.sources if slugs is None or f.slug in slugs]
    if not fontes:
        print("nenhuma fonte pra medir.", file=sys.stderr)
        return 1

    print(f"medindo {len(fontes)} fonte(s) por {args.segundos}s cada — pode demorar…")
    with tempfile.TemporaryDirectory(prefix="lupa-recorder-bench-") as tmp:
        resultado = rodar_bench(cfg, Path(tmp), segundos=args.segundos, slugs=slugs)
    alvo = escrever_bench(resultado, cfg.agent.paths.system_root)

    print(json.dumps(resultado.para_json(), ensure_ascii=False, indent=2))
    print(f"\nescrito em {alvo}")
    return 0


async def _supervisionar_todas_as_fontes(cfg: Config, caminho_channels: Path) -> int:
    data_root = cfg.agent.paths.data_root
    catalog_conn = conectar(cfg.agent.paths.system_root / NOME_ARQUIVO_CATALOGO)
    stop_event = asyncio.Event()

    loop = asyncio.get_running_loop()
    for sinal in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sinal, stop_event.set)

    # Gerente de fontes (0.3.0): sobe/para/troca UMA fonte sem mexer nas outras — a config
    # pode mudar com o agente rodando (sync/config_remota.py). O recover de cada fonte roda
    # antes de ela subir, nunca ao mesmo tempo (plano §1.4).
    system_root = cfg.agent.paths.system_root
    tier_por_fonte: dict = {}
    slugs_tv: list[str] = []
    slugs_miniaturas: list[str] = []
    gerente = GerenteDeFontes(
        data_root,
        catalog_conn,
        system_root,
        _live_root_utilizavel(cfg.agent.paths.live_root),
        tier_por_fonte=tier_por_fonte,
        slugs_tv=slugs_tv,
        slugs_miniaturas=slugs_miniaturas,
        avisar_link=_avisador_de_link(cfg),
    )
    tarefas = [gerente.rodar(list(cfg.channels.sources), stop_event)]
    tarefas.append(
        executar_loop_gc(
            catalog_conn,
            data_root,
            tier_por_fonte,
            stop_event,
            system_root=system_root,
            watermark_high_system=cfg.agent.retention.watermark_high_system,
            watermark_low_system=cfg.agent.retention.watermark_low_system,
            watermark_high=cfg.agent.retention.watermark_high_data,
            watermark_low=cfg.agent.retention.watermark_low_data,
        )
    )
    tarefas.append(executar_loop_thumbs(system_root, slugs_miniaturas, stop_event))

    # Índice de fatias dos segmentos gravados antes da 0.2.3 (playlist em pedaços de ~6 s).
    tarefas.append(
        # a lista do gerente, não uma cópia da partida (0.3.23): uma TV criada com o gravador
        # ligado entrava aqui como rádio, e o índice de pedaços saía sem os quadros-chave
        preencher_fatias_pendentes(catalog_conn, slugs_tv, stop_event)
    )

    # Heartbeat, cortes de clipe e config vinda da Lupa — só com [lupa] no agent.toml.
    if cfg.agent.lupa is not None:
        estado_config = EstadoConfig(erro="; ".join(cfg.erros_canais))
        tarefas.append(executar_loop_cortes(cfg, catalog_conn, stop_event))
        tarefas.append(
            executar_loop_heartbeat(
                cfg, catalog_conn, gerente.estados, stop_event,
                estado_config=estado_config.para_heartbeat,
                saude=ColetorDeSaude(
                    data_root, system_root, system_root / NOME_ARQUIVO_CATALOGO, avisos=gerente.avisos,
                    rodando_desde=gerente.rodando_desde,
                ),
                links=gerente.links,
            )
        )
        tarefas.append(
            executar_loop_config(cfg, gerente, caminho_channels, estado_config, stop_event)
        )

    # HTTP local (sub-etapa 1.7) — servidores síncronos em threads próprias, isolados do
    # event loop da captura: um request travado não estagna a vigilância ("a captura
    # sempre ganha"). Abrem a própria conexão só-leitura no catálogo (SQLite não é
    # thread-safe entre conexões compartilhadas).
    ctx = ContextoServidor(
        config=cfg,
        caminho_catalogo=cfg.agent.paths.system_root / NOME_ARQUIVO_CATALOGO,
    )
    servidores: list = []
    try:
        servidores = iniciar_servidores(ctx)
        for srv in servidores:
            print(f"HTTP local escutando em http://{srv.server_address[0]}:{srv.server_address[1]}/v1/")
        # 0.3.20: não imprime mais um link assinado (24 h) por canal: ficava guardado no journal,
        # e quem lia o log abria o vídeo. Link de teste, só quando preciso:
        print("  link de teste de um canal: sudo python3 packaging/sign-url.py scope <canal> <AAAA-MM-DD>", flush=True)

        await asyncio.gather(*tarefas)
    finally:
        encerrar_servidores(servidores)
        catalog_conn.close()
    print("parado.")
    return 0


def _carregar_config_ou_falhar(args: argparse.Namespace, *, tolerante: bool = False) -> Config | None:
    """`tolerante` (só o `run`, 0.3.12): canal errado fica de fora em vez de impedir a partida."""
    try:
        if tolerante:
            canais, erros = carregar_canais_tolerante(_resolver_caminho_config(args.channels))
            return Config(
                agent=load_agent_config(_resolver_caminho_config(args.config)), channels=canais, erros_canais=erros
            )
        return Config.load(
            _resolver_caminho_config(args.config), _resolver_caminho_config(args.channels)
        )
    except ConfigError as exc:
        print(f"Erro: {exc}", file=sys.stderr)
        return None


def _comando_status(args: argparse.Namespace) -> int:
    cfg = _carregar_config_ou_falhar(args)
    if cfg is None:
        return 1

    caminho_db = cfg.agent.paths.system_root / NOME_ARQUIVO_CATALOGO
    if not caminho_db.exists():
        print("Catálogo ainda não existe — rode `lupa-recorder run` (ou `recover`) primeiro.")
        return 0

    conn = conectar(caminho_db)
    try:
        for fonte in cfg.channels.sources:
            segmentos = listar_segmentos(conn, source_slug=fonte.slug)
            prontos = sum(1 for s in segmentos if s.state == SegmentState.ready)
            parciais = sum(1 for s in segmentos if s.state == SegmentState.partial)
            print(f"{fonte.slug} ({fonte.protocol}): {len(segmentos)} segmento(s) — {prontos} ready, {parciais} partial")
            for evento in listar_eventos(conn, source_slug=fonte.slug, limite=3):
                print(f"    [{evento.kind}] {evento.message}")
    finally:
        conn.close()
    return 0


def _comando_recover(args: argparse.Namespace) -> int:
    cfg = _carregar_config_ou_falhar(args)
    if cfg is None:
        return 1

    problemas = cfg.validate_environment()
    if problemas:
        for p in problemas:
            print(f"Erro: {p}", file=sys.stderr)
        return 1

    conn = conectar(cfg.agent.paths.system_root / NOME_ARQUIVO_CATALOGO)
    try:
        for fonte in cfg.channels.sources:
            resultado = recuperar_orfaos(conn, cfg.agent.paths.data_root, fonte.slug)
            novos, ja_catalogados = reconstruir_catalogo_da_fonte(conn, cfg.agent.paths.data_root, fonte.slug)
            print(
                f"{fonte.slug}: {len(resultado.recuperados)} recuperado(s), "
                f"{len(resultado.falhas)} com falha (arquivo mantido), catálogo — {novos} novo(s), "
                f"{ja_catalogados} já cadastrado(s)"
            )
    finally:
        conn.close()
    return 0


def _comando_consertar_catalogo(args: argparse.Namespace) -> int:
    cfg = _carregar_config_ou_falhar(args)
    if cfg is None:
        return 1
    caminho_db = cfg.agent.paths.system_root / NOME_ARQUIVO_CATALOGO
    if not caminho_db.exists():
        print("Catálogo ainda não existe.", file=sys.stderr)
        return 1

    conn = conectar(caminho_db)
    try:
        # canal removido fica de fora: sem o cadastro não dá para saber se era TV ou rádio
        slugs = {f.slug for f in cfg.channels.sources}
        errados = [e for e in achar_errados(conn) if e[0].source_slug in slugs]
        print(f"{len(errados)} registro(s) errado(s).")
        if not args.aplicar or not errados:
            return 0
        copia = caminho_db.with_name(f"catalog-antes-do-conserto-{datetime.now():%Y%m%d-%H%M%S}.sqlite3")
        copiar_catalogo(conn, copia)
        print(f"Cópia: {copia}")
        slugs_tv = {f.slug for f in cfg.channels.sources if f.kind == "tv"}
        r = consertar(conn, errados, slugs_tv)
        print(f"{r.consertados} consertado(s), {r.sem_medida} sem medida (mantidos como estavam).")
    finally:
        conn.close()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = _montar_parser()
    args = parser.parse_args(argv)

    comandos = {
        "probe": _comando_probe,
        "sessao": _comando_sessao,
        "doctor": _comando_doctor,
        "run": _comando_run,
        "status": _comando_status,
        "recover": _comando_recover,
        "consertar-catalogo": _comando_consertar_catalogo,
        "bench": _comando_bench,
    }
    if args.comando in comandos:
        return comandos[args.comando](args)

    if args.comando in COMANDOS_DVB:
        print(
            f"`lupa-recorder {args.comando}` só faz sentido com placa DVB — adiado com GRV-01.",
            file=sys.stderr,
        )
        return 2
    print(f"`lupa-recorder {args.comando}` não implementado.", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
