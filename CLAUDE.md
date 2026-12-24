# CLAUDE.md

Guia rápido para o Claude Code neste repositório.

## O que é este repo

`lupa-recorder` — o agente que roda nas máquinas gravadoras de TV/Rádio da plataforma **Lupa**
(repo-irmão em `/home/django/projetos/Lupa`, ou `github.com/vhmedeiros/Lupa`). Python 3.11+, sem
Django, sem Postgres — deliberadamente separado e leve, porque roda em dezenas de máquinas
espalhadas pelo Brasil, com ciclo de release próprio.

## Como o sistema funciona hoje — comece por aqui

[`Lupa/docs/gravacao-tv-radio/sistema-hoje.md`](../Lupa/docs/gravacao-tv-radio/sistema-hoje.md) é
o documento-mestre da gravação de TV/rádio (01/12/2026): este agente, o Estúdio e a tela
Gravadores numa leitura só — arquitetura, fluxo ponta a ponta, roteiros de operação, diagnóstico,
decisões e histórico de versões. O resumo deste repo está logo abaixo.

**Comandos** (todos os subcomandos, opções, journal, instalação, `sign-url.py`, leitor): [`docs/comandos.md`](docs/comandos.md).
Mudou um comando ou uma opção? Atualize esse guia no mesmo PR.

## Dois produtos neste repo

- **`lupa-recorder`** (`src/lupa_recorder/`): o gravador (Linux), mapa abaixo.
- **`lupa-leitor`** (`src/lupa_leitor/`): o leitor do acervo do legado SMI (Windows), **produto
  próprio** que importa o núcleo do gravador. Ver [`docs/leitor.md`](docs/leitor.md). Mudou o núcleo
  (catálogo, `http/`, `sync/`)? Rode também `tests/leitor`. O CI roda esses testes em Windows.
  Regra: o gravador **não** aceita `pasta_legado`, e o leitor **recusa** origens de gravação.

## Mapa do código (0.3.48)

| Módulo | Papel |
|---|---|
| `cli.py` | `run`, `doctor`, `status`, `bench`, `probe`, `recover`… O `run` monta o gerente de canais, GC, miniaturas, fatias, HTTP local e os laços de conversa com a Lupa |
| `config.py` | `agent.toml` + `channels.yaml` (pydantic). `SourceConfig` concentra as regras de um canal — a tela Gravadores da Lupa (`apps/recorders/forms.py`) **espelha** essas regras: mudou aqui, mude lá |
| `capture/supervisor.py` | Laço de UM canal: resolve o link, sobe o ffmpeg, vigia (watchdog, backoff, flapping), reinicia. Troca segura (0.3.32): no reinício planejado o link novo é buscado e testado em segundo plano (`_buscar_e_testar`) com o ffmpeg antigo gravando; falhou, o antigo segue (`ESPERAS_RENOVACAO_S`). `SituacaoLink` vai no heartbeat. Plano B da rádio (0.3.35, `capture/plano_b.py`): link fixo com `pagina_url` que dá erro de endereço 3 vezes procura o novo na página (`_tentar_plano_b`), troca `self.source` e chama `ao_trocar_link` |
| `capture/strategies/*.py` | O comando ffmpeg por origem: `hls`, `http_progressive`, `rtsp`, `youtube` (yt-dlp + deno), `v4l2` (placa HDMI, x264) |
| `capture/conteudo.py` | Defeitos no conteúdo de cada bloco (0.3.9): `silencedetect`, e na TV `blackdetect` + `freezedetect` só nos quadros-chave (janela 2,5× o intervalo entre eles, 0.3.48), com `nice`. No máximo 2 análises ao mesmo tempo. Resultado em `segment.conteudo` |
| `capture/gerente.py` | `GerenteDeFontes`: sobe/para/troca **um** canal sem tocar nos outros (`aplicar(novas)`). Plano B (0.3.35): `_link_trocado` troca a cópia da config (a versão nova da Lupa chega sem diferença) e avisa a Lupa (`sync/link_novo.py`) |
| `capture/fatias.py` | Índice de quadros-chave → playlist em pedaços de ~6 s (`#EXT-X-BYTERANGE`) |
| `catalog/*` | SQLite dos blocos (`db`, `models`), `recover` de `.part` órfão (nunca apaga o que falhou: mantém o `.part` ou renomeia para `.quarentena`) |
| `retention/gc.py` | Limpeza por prazo (tier) e por pressão de disco. Disco do sistema (0.3.13): apaga miniaturas, do dia mais antigo para o mais novo, nunca as de hoje nem o catálogo. Eventos e registros `purged` saem do catálogo depois de 30 dias (0.3.24) |
| `thumbs/*` | Miniaturas (sprites + VTT) dos canais de TV. A hora vira sprite 10 min depois de acabar (`FECHAR_HORA_APOS_S`, 0.3.22); o dia de ontem é terminado até a hora 23 fechar (marca `.fechado`) |
| `http/*` | Servidor local `:8383` (127.0.0.1 + Tailscale): playlist do dia, blocos, só o áudio do bloco (`audio.py`, 0.3.30, transcrição ao vivo), resumo do dia, miniaturas, ao vivo; `auth.py` = assinatura HMAC (escopo `v1\n{fonte}\n{dia}\n{expira}`) |
| `resolve/*` | Como obter o link: `static`, `ytdlp` (só aceita `live_status=is_live`, 0.3.31), `http_refresh`, `navegador` (0.3.34: Chromium sem tela pelo Playwright, pega o link no tráfego; um por vez, `_FILA`; perfil por conta em `/var/lib/lupa-recorder/sessoes/`; `SessaoExpirada`; 0.3.36: cliques por texto ou `css:<seletor>`, em todos os quadros da página). `sessao.py` (0.3.42, E5): login remoto (`sessao abrir|fechar|estado`), depuração em 127.0.0.1 para o `chrome://inspect`; trava `flock` por conta entre o serviço e o comando (`sessao_aberta`). `validade.py` lê quando o link vence (renovação 30 min antes). O "a cada N" do `http_refresh` é reinício planejado no supervisor (0.3.27), como o do YouTube. `ResolvedInput.headers` (0.3.32) vira `-user_agent`/`-referer`/`-headers` no `hls` e no `http` (`strategies/base.args_cabecalhos`). `teste_link.py`: o GET que aprova o link novo antes da troca |
| `sync/heartbeat.py` | `POST /api/recorders/me/heartbeat` a cada 60 s (versões, discos, relógio, estado + config de cada canal, versão de config aplicada/erro) |
| `sync/saude.py` | Saúde no heartbeat (0.3.8): processador, memória, espaço, último `doctor` e problemas de cada canal em 24 h; 0.3.9: defeitos (90% do bloco, 3 blocos seguidos) e o último aviso do ffmpeg. **Nunca manda link**: `sem_links` deixa só esquema e servidor |
| `sync/config_remota.py` | `GET /api/recorders/me/config?desde=` a cada 30 s → valida **canal por canal** (`config.validar_canais`, 0.3.12: o errado fica como estava ou de fora, o erro vai no heartbeat), regrava o `channels.yaml` (cópia do anterior em `.anterior`, sem instante sem arquivo), aplica a diferença |
| `sync/clipes.py` | Cortes pedidos no Estúdio: `clip-jobs/next` a cada 5 s → escolhe os blocos, corta (`-c copy`, início no `inpoint`), capa, presign, envia (R2 ou VM1), `result`/`fail`. Durante o corte, `renovar` a cada minuto (0.3.14). Até 6 pedidos juntos, o ffmpeg um por vez; bloco longo (rádio do Leitor) espera até 24 min (0.3.15). Toda chamada à Lupa fora do laço, numa thread (0.3.16). Na partida, apaga pastas `clipe-<id>-xxxxxxxx` sem subpasta, que sobraram de queda (0.3.18) |
| `health/checks.py`, `bench.py`, `probe.py`, `ferramentas.py` | `doctor`, medição de capacidade, teste de fonte, localizar binários (ffmpeg, yt-dlp, deno) |

**A Lupa nunca chama o gravador** (exceto o vídeo do Estúdio, que chega pelo repasse `/rec/<slug>/`
do Caddy da VM1 via Tailscale): heartbeat, config e cortes são sempre iniciados daqui, com a
`recorder_key` da seção `[lupa]`. Sem `[lupa]`, o agente grava normalmente e só não conversa.

**Armadilhas já pagas (não repita):**
- Corte com `concat` + `-c copy`: o início vai no `inpoint` da lista (somado ao `start_time` do
  `.ts`, ~1,4 s), **nunca** em `-ss` — com `-ss` o MP4 levava o bloco inteiro (0.2.5).
- Clipe de TV em `.ts` (0.3.4): som e imagem começam juntos no quadro-chave anterior; a 2ª passada
  (`comando_alinhar`) **mede** o clipe pronto. Não calcule a sobra de som: muda a cada corte.
- Parada do ffmpeg (0.3.6): **um** SIGTERM só. Dois seguidos fazem o ffmpeg sair sem gravar a
  memória (até 256 KB por canal). Por isso o serviço usa `KillMode=mixed`, e o bloco grava cada
  pacote na hora (`segment_format_options=flush_packets=1`) para quando ele precisa ser forçado.
- 2º pedido de parada (0.3.11): o ffmpeg só vê o 1º SIGTERM quando chega o próximo dado (HLS de
  pedaços de 10 s: até ~10 s). Se ele não sair em 5 s, o supervisor manda **outro** SIGTERM, que
  corta a espera; só depois de mais 3 s vem o SIGKILL. Isto **não** é o "dois SIGTERM seguidos"
  da 0.3.6: lá os dois chegavam juntos, e o ffmpeg ainda guardava dados na memória.
  Na troca planejada (0.3.41, `PRIMEIRO_PEDIDO_TROCA_S`), o 2º pedido sai em 1 s: era a maior parte
  do buraco de cada troca. Não encurte a parada comum, que não tem um ffmpeg novo esperando.
- Placa v4l2: x264 precisa de `format=yuv420p` (senão sai High 4:2:2, que navegador não toca);
  quadro-chave a cada 2 s (corte preciso).
- stderr do ffmpeg (0.3.9) vai para um pipe **sempre esvaziado** (`_ler_avisos`): um pipe cheio
  trava o ffmpeg e para a gravação. Nunca pare de ler antes de o processo acabar.
- Laço que espera entre uma volta e outra **sempre** acorda com o `stop_event` (0.3.10): um
  `sleep(60)` puro segurava a parada por até 60 s, e o serviço só espera 30 s.
- Link assinado **nunca** vai para log nem para saída que se cola (0.3.20): o `run` imprimia um por
  canal (24 h) e a instalação mostrava o `systemctl status`, com o link de cada canal na linha de
  comando do ffmpeg. Link de teste, só na hora: `packaging/sign-url.py`.
- Quadro de som estragado vindo da emissora (0.3.21): com `-c copy`, o `aac_adtstoasc` do MP4
  recusa o quadro e o corte inteiro falha. O corte tenta copiar; se o erro for esse, refaz
  recodificando **só o som** (`SOM_RECODIFICADO`). Não troque por recodificar sempre.
- Erro de clipe (0.3.21): o operador lê `str(ErroCorte)` no Estúdio — sempre uma das frases
  `MSG_*` de `sync/clipes.py`, em português, dizendo o que fazer. Saída do ffmpeg, código HTTP e
  afins vão em `ErroCorte.detalhe`, que só aparece no log (`clipe #N falhou: frase — detalhe`).
- Travas do serviço (`packaging/lupa-recorder-travas.conf`, drop-in): o gravador **não** escreve
  em `/home` (cache do yt-dlp/deno vai para `/var/lib/lupa-recorder/cache`), não vê outros `/dev`
  além de placa e ALSA, e não pode gerar root. Precisa escrever em outro lugar? Ajuste lá.
- Resolvedor `navegador` (0.3.34): a API **síncrona** do Playwright roda numa thread
  (`asyncio.to_thread`), nunca dentro do laço asyncio dos canais (ela recusa um laço rodando na mesma
  thread). Resposta de stream de áudio não acaba: **nunca** leia o corpo (`text()`/`body()`) dela, só o
  do m3u8. Nos testes, importe `testar_link` com apelido (`as checar_link`): com o nome `test*`, o
  pytest o coleta como teste.
- `navegador` e o `User-Agent` (0.3.40): o Chromium sem tela diz `HeadlessChrome`, e o Cloudflare (Band)
  responde com a barreira "Just a moment...". O contexto usa o UA do próprio Chromium com `Chrome` no
  lugar (`_identidade`). Não fixe um UA escrito à mão: fica velho quando o Chromium da release muda.
- Login remoto (0.3.42): o perfil da conta não pode abrir em dois Chromium. A trava é `flock` num arquivo
  (`sessoes/<conta>.trava`), porque o serviço e o `sessao abrir` são processos diferentes: um `Lock` do
  Python não serve. Os sinais (`signal.signal`) do `abrir` só funcionam na thread principal; nos testes,
  rode o `abrir` nela e olhe de outra thread.
  A sessão usa o **Chromium completo** (`channel="chromium"`, 0.3.43) sem `--enable-automation` e com
  `AutomationControlled` desligado: no *headless shell* (sem plugins, sem `window.chrome`,
  `navigator.webdriver` verdadeiro) o reCAPTCHA da Globo repetia o desafio sem fim. "Entrar com Google"
  não tem saída: o Google recusa qualquer navegador automatizado. Desde a 0.3.44 a renovação de canal
  **com conta** abre o perfil no mesmo navegador (`navegador.abrir_perfil`); sem conta, segue o shell.
- HLS com várias variantes (0.3.45): `-map 0:v:0` grava a **primeira** da playlist, na ordem do site (a
  Globo lista 360p primeiro). Com `quality_profile`, `resolve/variante.py` escolhe o programa e a
  estratégia mapeia `0:p:N` (`map_args_do_link`). O teste com o ffmpeg de verdade
  (`tests/test_variante.py`) é a contraprova: com subprocesso falso, o defeito não aparece.
- Anúncio antes do ao vivo (0.3.46): o Globoplay toca um `.mp4` antes do m3u8, às vezes por mais de 45 s.
  O `capturar` prorroga a espera **uma** vez (`ESPERA_ANUNCIO_S`) só se o player já pediu mídia; página
  sem pedido nenhum não ganha tempo. Canal parado sem link tenta de novo em 15 s; a renovação em segundo
  plano (o ffmpeg antigo grava) não muda: segue `ESPERAS_RENOVACAO_S`.
- Laço do canal (0.3.47): `run_forever` **nunca** pode terminar antes do `stop_event`. Uma exceção fora do
  try do ciclo (foi o `OverflowError` da conta da espera na tentativa 1025) matava a tarefa sem log e o canal
  parava até reiniciar o serviço. Hoje vira `erro_inesperado` e volta em 60 s; o expoente do backoff tem teto.
- YouTube barrando o IP ("Sign in to confirm you're not a bot", 24/12): o link do vídeo fica preso ao
  endereço que pediu (`/ip/...`). `-4` só no yt-dlp **piora** (o ffmpeg busca por IPv6 e leva 403); a saída é a
  máquina preferir IPv4 (`/etc/gai.conf`, no `bootstrap.sh`).
- Imagem parada (0.3.48): só os quadros-chave são decodificados, então a janela do `freezedetect` tem de
  ser maior que o intervalo entre eles (`filtro_imagem`: 2,5×, mínimo 10 s). Com janela ≤ intervalo, todo
  intervalo parece congelado (Band pelo site, um quadro-chave a cada 10 s).
- HLS: nunca `-reconnect*`; YouTube: `-thread_queue_size 1024`, restart a cada 3h (ver `bench.md`).
- YouTube/Dailymotion = duas entradas (vídeo e áudio) (0.3.37): **sempre** `-copyts` e
  `-max_interleave_delta 0`. Não troque por `-start_at_zero`: ele zera cada entrada de novo.
  E o par vem de **uma** chamada ao yt-dlp, conferido (0.3.38): o YouTube tem duas versões de lista
  da mesma live, com números de pedaço (e marcas de tempo) 35–40 s diferentes, e cada chamada pega
  uma ao acaso. Vídeo de uma versão e áudio da outra = som 35 s fora, mesmo com `-copyts`. Nunca
  volte a resolver vídeo e áudio em chamadas separadas.
- Rota só de áudio (0.3.39): saída **MPEG-TS**, nunca Matroska — o Matroska recusa o AAC que vem do `.ts`
  (toda TV). Passou 9 versões quebrada porque o teste fingia o ffmpeg; o teste agora roda o de verdade.
- Listas compartilhadas com o GC/miniaturas são mutadas **no lugar** pelo gerente (os laços
  releem a cada ciclo) — não troque por cópias. Foi uma cópia da partida que fez TV criada com o
  gravador ligado ser indexada como rádio (até 0.3.22). `slugs_tv` = todas as TVs (índice de
  pedaços); `slugs_miniaturas` = só as com `thumbnails` ligado (0.3.23).

## Onde está o plano — leia antes de codar

**O planejamento completo desta feature mora no monorepo `Lupa`, não aqui:**

- [`Lupa/docs/gravacao-tv-radio/fase1-gravador-autonomo.md`](../Lupa/docs/gravacao-tv-radio/fase1-gravador-autonomo.md)
  — **o checklist de trabalho desta fase, sub-etapa por sub-etapa.** Comece por aqui sempre. Marque
  `[x]` conforme cada item for concluído — este arquivo é a fonte de verdade do progresso, não
  duplicar em outro lugar.
- [`Lupa/docs/gravacao-tv-radio/guia-para-leigos.md`](../Lupa/docs/gravacao-tv-radio/guia-para-leigos.md)
  — visão geral sem jargão de todo o projeto de gravação, todas as 6 fases.
- [`Lupa/docs/gravacao-tv-radio/roadmap.md`](../Lupa/docs/gravacao-tv-radio/roadmap.md) — status de
  todas as fases.
- [`Lupa/docs/gravacao-tv-radio/issues.md`](../Lupa/docs/gravacao-tv-radio/issues.md) — decisões e
  riscos em aberto (catálogo `GRV-NN`).
- [`Lupa/PLANO-GRAVACAO-TV-RADIO.md`](../Lupa/PLANO-GRAVACAO-TV-RADIO.md) — o plano técnico completo
  (arquitetura, contas de capacidade, comandos exatos, justificativa de cada decisão). Denso —
  consultar a seção específica que o `fase1-gravador-autonomo.md` referencia, não ler inteiro.

Se o caminho acima não existir (repo `Lupa` não clonado ao lado deste), peça ao usuário o caminho
correto ou o conteúdo relevante antes de assumir requisitos.

## `bench.md`

Números reais medidos em campo (hardware, comportamento de cada tipo de fonte, bugs de comando já
encontrados) — [`bench.md`](bench.md), neste repo. Consultar antes de implementar qualquer
`capture/strategies/*.py` — várias decisões (ex.: nunca `-reconnect*` em HLS, `-thread_queue_size
1024` no YouTube, restart a cada 3h) já vêm de achados de campo documentados lá, não são escolha
livre.

## Convenções deste repo

- **uv em tudo, versões exatas** (regra de 01/12/2026, igual ao repo Lupa): Python fixo em
  `.python-version` (3.11.18, instalado pelo uv — não depende do Python do Debian), dependências
  com `==` no `pyproject.toml` e `uv.lock` commitado. yt-dlp e deno vêm do lock e moram no `bin/`
  do venv da release, que **não está no PATH do systemd** — por isso todo binário externo é achado
  via `lupa_recorder.ferramentas.localizar()`, nunca `shutil.which` direto nem o nome solto na
  lista do comando (um teste em `tests/test_ferramentas.py` acusa, desde a 0.3.25). `ffmpeg`/`ffprobe`
  continuam do apt (fixos pela release do Debian 12; o pacote não é travado, para receber
  correções — o `doctor` avisa se sair da linha 5.1, `FFMPEG_LINHA_ESPERADA`). Tailscale: versão
  fixa no `bootstrap.sh` (`TAILSCALE_VERSION`), também sem travar o pacote.
- `ruff.toml`: `target-version = "py311"` (não `py312`, ao contrário do repo Lupa) — desvio
  deliberado: Debian 12, a distro-alvo das máquinas de campo, vem com Python 3.11.
- `src/lupa_recorder/` é código, git-tracked. **Nunca** dado de gravação aqui dentro — isso vai em
  `data_root` (configurável em `agent.toml`, fora do repo — ver ajustes de 2026-08-28 no
  `fase1-gravador-autonomo.md`).
- `uv run pytest` + `uv run ruff check .` antes de qualquer commit — é o que o CI
  (`.github/workflows/ci.yml`) roda em todo PR e push na `main`.
- Mudanças entram por **PR** (desde 01/12/2026); o merge é do usuário.

## Testando localmente (sandbox de desenvolvimento) — limitação conhecida

Este ambiente de desenvolvimento não tem `ffmpeg`/`ffprobe`/`yt-dlp` instalados por padrão. Um
binário estático baixado à parte (`johnvansickle.com`, guardado em `.devbin/`, fora do git) serve
pra testar interativamente — mas **esse binário específico segfaulta** em qualquer cenário real de
`ffmpeg` neste sandbox: I/O de rede (qualquer protocolo, HTTP ou HTTPS) e até remux 100% local
(`-c copy` puro). `curl`/`urllib` funcionam normais (não é bloqueio de rede geral), e o mesmo
`ffmpeg` processa localmente sem rede nenhuma via `-f lavfi` sem travar — então é algo específico
desse binário/build interagindo mal com este ambiente, não um bug do código nem do `ffmpeg` em
geral. **Todo caminho que depende de um `ffmpeg`/`yt-dlp` de verdade rodando (captura real,
remux de `.part` órfão) precisa de confirmação na máquina de gravação real antes de contar como
testado de ponta a ponta** — a lógica em volta (parsing, orquestração, catálogo) já é validada por
teste automatizado com processo/subprocesso falso; só a execução real do binário fica pendente.

## Atualize a documentação junto

Mesma regra do monorepo Lupa: se o código mudou e o `fase1-gravador-autonomo.md` não reflete isso,
a tarefa está incompleta. Esse arquivo vive no repo `Lupa`, não aqui — editar lá.
