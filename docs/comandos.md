# Guia de comandos do gravador

Todos os comandos do `lupa-recorder` (e do `lupa-leitor`, no Windows), para que servem, como usar e
como ler a saída. O **porquê** de cada peça está no [README](../README.md); aqui é o "como".

Versão de referência: **0.3.47** (24/12/2026).

## Sumário

1. [Antes de começar](#1-antes-de-começar)
2. [O serviço (systemd)](#2-o-serviço-systemd)
3. [Os registros (journal)](#3-os-registros-journal)
4. [`lupa-recorder` — os subcomandos](#4-lupa-recorder--os-subcomandos)
   - [`status`](#status--o-que-cada-canal-está-fazendo) · [`doctor`](#doctor--a-máquina-está-pronta)
     · [`probe`](#probe--testar-um-link-antes-de-cadastrar) · [`sessao`](#sessao--login-de-uma-conta-globo-etc)
     · [`bench`](#bench--quantos-canais-a-máquina-aguenta) · [`recover`](#recover--refazer-o-catálogo)
     · [`consertar-catalogo`](#consertar-catalogo--blocos-com-registro-errado) · [`run`](#run--gravar-o-que-o-serviço-roda)
     · [`--version`, `scan`, `signal`](#--version-scan-e-signal)
5. [Instalar, atualizar e voltar versão](#5-instalar-atualizar-e-voltar-versão)
6. [Links assinados e o servidor de vídeo (`sign-url.py`)](#6-links-assinados-e-o-servidor-de-vídeo-sign-urlpy)
7. [Disco](#7-disco)
8. [Receitas](#8-receitas)
9. [`lupa-leitor` (Windows, legado)](#9-lupa-leitor-windows-legado)
10. [Desenvolver](#10-desenvolver)
11. [Comandos do lado da Lupa](#11-comandos-do-lado-da-lupa)

---

## 1. Antes de começar

- Os comandos rodam **no gravador** (Debian), por SSH. Exemplos com `<canal>` usam o identificador do
  canal na Lupa (ex.: `tv-globo-df`); `<conta>`, o da conta (ex.: `globo-df`).
- O programa instalado fica em `/opt/lupa-recorder/current/bin/lupa-recorder`. Para encurtar:

  ```bash
  LR=/opt/lupa-recorder/current/bin/lupa-recorder
  ```

- **`sudo -u lupa`**: o serviço roda como o usuário `lupa`, dono dos dados e da configuração. Rode
  como ele tudo que lê a configuração ou o acervo (`status`, `doctor`, `sessao`, `bench`, `recover`).
  O `probe` sozinho não precisa (só testa um link).
- **Onde está a configuração**: sem `--config`/`--channels`, o programa procura `agent.toml` e
  `channels.yaml` na pasta atual e, se não achar, em `/var/lib/lupa-recorder/`. Com a gerência pela
  Lupa ligada, o `channels.yaml` é escrito pela Lupa: não edite à mão.
- **Links**: o programa nunca imprime um link com token (só o servidor, ex.: `cc6.streammaximum.com`).
  Ao colar saídas no chat ou num chamado, mantenha assim.

## 2. O serviço (systemd)

| Quero | Comando |
|---|---|
| Ver se está ligado | `systemctl status lupa-recorder` |
| Reiniciar (todos os canais param por alguns segundos) | `sudo systemctl restart lupa-recorder` |
| Parar / ligar | `sudo systemctl stop lupa-recorder` / `sudo systemctl start lupa-recorder` |
| Limite de memória em vigor | `systemctl show lupa-recorder -p MemoryHigh -p MemoryMax` |
| Nota de segurança das travas | `systemd-analyze security lupa-recorder` |
| Checagem diária (timer do `doctor`) | `systemctl list-timers lupa-recorder-doctor.timer` |

Mudou um canal? **Não reinicie**: pela Lupa, a máquina aplica em até 30 s e reinicia só aquele canal.

## 3. Os registros (journal)

| Quero | Comando |
|---|---|
| Acompanhar ao vivo | `sudo journalctl -u lupa-recorder -f` |
| Últimas 40 linhas | `sudo journalctl -u lupa-recorder -n 40 --no-pager` |
| Só os problemas de hoje | `sudo journalctl -u lupa-recorder --since today -p warning` |
| Problemas, pelo texto (se o de cima vier vazio) | `sudo journalctl -u lupa-recorder --since today \| grep -E "WARNING\|ERROR"` |
| Um canal só | `sudo journalctl -u lupa-recorder --since "-2 h" \| grep <canal>` |
| Renovações do link | `sudo journalctl -u lupa-recorder \| grep -E 'link novo testado\|renovacao'` |
| Plano B das rádios | `sudo journalctl -u lupa-recorder \| grep plano_b` |
| Quedas cortadas pelo vigia (>90 s sem bloco) | `sudo journalctl -u lupa-recorder --since today \| grep watchdog` |
| Links do ao vivo de cada canal (escritos ao ligar) | `sudo journalctl -u lupa-recorder \| grep 'ao vivo  ('` |

**Eventos** que aparecem no journal e no `status`:

| Evento | Quer dizer |
|---|---|
| `link_renovado` | trocou para o link novo sem parar de gravar (troca segura) |
| `renovacao_falhou` | o link novo não respondeu; **segue gravando com o atual** e tenta de novo |
| `fonte_indisponivel` | não conseguiu abrir a fonte (link morto, live não começou, site fora) |
| `watchdog` | ficou mais de 90 s sem bloco novo; o canal foi reiniciado |
| `sigkill` | o ffmpeg não fechou sozinho e foi encerrado à força |
| `plano_b_procura` / `plano_b_trocou` | a rádio mudou de servidor; procurou e achou o link novo na página |
| `plano_b_falhou` | a página não deu um link que sirva; tenta de novo em 1 h |
| `plano_b_esgotado` | já houve 3 trocas em 24 h; parou de procurar até alguém olhar |
| `erro_inesperado` | erro do próprio programa: mande o trecho do journal (desde a 0.3.47 o canal volta sozinho em 60 s) |

## 4. `lupa-recorder` — os subcomandos

```text
lupa-recorder {run,status,doctor,recover,consertar-catalogo,bench,sessao,probe,scan,signal} [opções]
```

`--config <arquivo>` e `--channels <arquivo>` valem em `run`, `status`, `doctor`, `recover`,
`consertar-catalogo` e `bench` (`sessao` só tem `--channels`; `probe` só `--config`).

### `status` — o que cada canal está fazendo

```bash
sudo -u lupa $LR status
```

Lê o catálogo e mostra, por canal, quantos blocos há (prontos e parciais) e os 3 últimos eventos:

```text
tv-globo-df (hls): 412 segmento(s) — 410 ready, 2 partial
    [link_renovado] ...
```

Bloco `partial` é o que está gravando agora (ou sobra de queda, que o `recover` fecha). Quando renovou
o link, quando vence e as falhas seguidas aparecem na Lupa (canal → "Sessão" e a linha do erro na aba
Canais), que recebe isso pelo heartbeat.

### `doctor` — a máquina está pronta?

```bash
sudo -u lupa $LR doctor              # tudo
sudo -u lupa $LR doctor --sem-rede   # pula DNS e Tailscale (o que o timer diário usa)
sudo -u lupa $LR doctor --json       # para colar num chamado ou ler por script
```

Confere ffmpeg/ffprobe, yt-dlp e deno (se há canal do YouTube; yt-dlp com mais de 60 dias = ⚠️),
o Chromium (se há canal `navegador`), relógio (±2 s), configuração, discos (existem, aceitam escrita,
mais de 1 GB livre), placas HDMI, porta, DNS e Tailscale. ❌ impede gravar; ⚠️ só avisa. Tabela
completa no [README §9](../README.md#o-que-o-doctor-confere).

### `probe` — testar um link antes de cadastrar

**Link direto** (rádio, m3u8 fixo, YouTube):

```bash
$LR probe "https://link-do-canal"
$LR probe "https://link-do-canal" --segundos 10   # grava 10 s em vez de 20
$LR probe "https://link-do-canal" --sem-captura   # só lê o que é (codec, resolução), sem gravar
$LR probe "https://link-do-canal" --json          # o formato que a tela da Lupa lê
```

Diz se o link abre, o que tem dentro (vídeo/áudio, codec, resolução), quantos GB por dia vai gastar,
quantos dias cabem no disco (lê o `agent.toml`; outro arquivo com `--config`) e sugere o cadastro.

**Página do ao vivo** (resolvedor `navegador`, 0.3.34): o programa abre a página num Chromium, espera o
player tocar e pega o link no tráfego.

```bash
$LR probe --navegador "https://pagina-do-ao-vivo"                     # TV (procura .m3u8)
$LR probe --navegador --protocolo http "https://pagina-da-radio"      # rádio (procura áudio)
$LR probe --navegador "https://pagina" --clique "Assistir"            # clica num botão pelo texto
$LR probe --navegador "https://pagina" --clique "css:#play"           # ...ou pelo seletor CSS
$LR probe --navegador "https://pagina" --clique "Aceitar" --clique "css:.play"   # vários, em ordem
$LR probe --navegador "https://pagina" --padrao 'live.*\.m3u8'        # link com outra cara
sudo -u lupa $LR probe --navegador "https://pagina" --conta globo-df  # com o login da conta
```

| Opção | Para quê |
|---|---|
| `--protocolo hls` (padrão) / `http` | TV procura `.m3u8`; rádio procura `.mp3`, `.aac`, `/stream`, `/;`, `/live` |
| `--clique` | o player só toca depois de um clique. Texto do botão ou `css:<seletor>`; vale dentro de iframes; repita para vários |
| `--padrao` | expressão regular do link procurado, quando o padrão não acha |
| `--conta` | usa o perfil com login da conta (precisa de `sudo -u lupa`, o perfil é dele) |

Saída que deu certo:

```text
▸ Abrindo a página no navegador (www.radiofolha.fm)
  link achado ............. cc6.streammaximum.com (o link não é impresso: pode ter token)
  cabeçalhos repassados ... referer, user-agent
  vence em ................ não dá para ler no link (vale o refresh_interval_seconds)
  teste do link ........... ✅ responde
▸ Cadastro sugerido (channels.yaml ou tela Gravadores):
  protocol: http
  url_resolver: navegador
  pagina_url: https://www.radiofolha.fm/…
```

Erros comuns:

| Saída | O que fazer |
|---|---|
| `nenhum m3u8 apareceu em 45 s ...; nenhum pedido de vídeo ou áudio` | o player não tocou: procure o botão e use `--clique`; rádio sem `--protocolo http` também dá isso |
| `nenhum ... apareceu ...` com pedidos de mídia listados | o link tem outra cara: `--padrao` com um pedaço do que aparece |
| `a página ... não abriu: Page.goto: Timeout 30000ms` | o site não respondeu em 30 s (fora do ar, ou bloqueia fora do Brasil/estado). Teste de novo no gravador da praça |
| `sessão expirada` | refaça o login: [`sessao`](#sessao--login-de-uma-conta-globo-etc) |

> **Página da rádio (plano B)**: o mesmo teste diz se a página serve para o plano B. Deu ✅ com
> `--protocolo http`? Ponha o endereço em "Página da rádio (plano B)" na Lupa (e o `--clique`, se usou,
> em "Cliques").

### `sessao` — login de uma conta (Globo etc.)

```bash
sudo -u lupa $LR sessao abrir <conta>                    # abre o navegador para o login
sudo -u lupa $LR sessao abrir <conta> --url "https://..."  # noutra página
sudo -u lupa $LR sessao abrir <conta> --minutos 30       # fecha sozinho em 30 min (padrão 15)
sudo -u lupa $LR sessao abrir <conta> --porta 9333       # outra porta de depuração (padrão 9222)
sudo -u lupa $LR sessao estado <conta>                   # aberta? até quando, porta, último uso do perfil
sudo -u lupa $LR sessao fechar <conta>
```

Passo a passo do login pelo `chrome://inspect` (túnel SSH, captcha, "Entrar com Google" não funciona)
no [README §9](../README.md#9-operação-do-dia-a-dia). Enquanto a sessão está aberta, as renovações
dessa conta esperam; o canal segue com o link atual. **Nunca copie** a pasta
`/var/lib/lupa-recorder/sessoes/<conta>/`: ela guarda o login.

### `bench` — quantos canais a máquina aguenta

```bash
sudo -u lupa $LR bench                              # 60 s por canal, todos
sudo -u lupa $LR bench --segundos 30 --fontes tv-globo-df,radio-93-fm
```

Grava cada canal por um tempo e mede CPU, memória e disco. O resultado vai para
`<system_root>/bench.json`. Grava de verdade: rode fora do horário de jornal.

### `recover` — refazer o catálogo

```bash
sudo systemctl stop lupa-recorder
sudo -u lupa $LR recover
sudo systemctl start lupa-recorder
```

Fecha os `.part` que sobraram de uma queda de energia e reconstrói o catálogo dos blocos a partir do
disco. **Só com o serviço parado.**

### `consertar-catalogo` — blocos com registro errado

```bash
sudo -u lupa $LR consertar-catalogo            # só mostra o que está errado
sudo -u lupa $LR consertar-catalogo --aplicar  # copia o catálogo e grava o conserto
```

Mede de novo a duração dos blocos cujo registro não bate com o arquivo (clipe que sai curto ou com
buraco). Sem `--aplicar`, não muda nada.

### `run` — gravar (o que o serviço roda)

```bash
sudo -u lupa $LR run                          # é o que o systemd chama
sudo -u lupa $LR run --ignorar-relogio        # sobe mesmo com o relógio fora (não use em produção)
```

Grava os canais e sobe o servidor de vídeo (`:8383`). Na máquina instalada, quem roda é o systemd:
não rode à mão com o serviço ligado (dois processos na mesma placa e na mesma pasta).

### `--version`, `scan` e `signal`

```bash
$LR --version     # ex.: lupa-recorder 0.3.47
```

`scan` e `signal` são da placa de TV aberta (DVB), que ainda não existe (GRV-01): só respondem
"indisponível".

## 5. Instalar, atualizar e voltar versão

| Quero | Comando |
|---|---|
| Preparar uma máquina nova (uma vez; idempotente) | `sudo ./packaging/bootstrap.sh` |
| ...com outro disco | `sudo ACERVO_MOUNT=/mnt/acervo DATA_SUBDIR=lupa-recorder ./packaging/bootstrap.sh` |
| Atualizar para uma versão | ver abaixo |
| Versões instaladas | `ls /opt/lupa-recorder/releases` |
| Versão em uso | `$LR --version` ou `readlink /opt/lupa-recorder/current` |

**Atualizar** (interrompe a gravação por alguns segundos; evite horário de jornal):

```bash
cd ~/lupa-recorder && git checkout main && git pull
sudo lupa-recorder-install-release <versão> ~/lupa-recorder --restart
$LR --version
sudo journalctl -u lupa-recorder -n 40 --no-pager
```

`<versão>` é a do `pyproject.toml`; se não bater, o instalador recusa. Sem `--restart`, instala e só
troca na próxima reinicialização do serviço. Máquina com o instalador anterior a 22/12/2026: copie-o
uma vez à mão, `sudo install -m 0755 packaging/install-release.sh /usr/local/sbin/lupa-recorder-install-release`.

**Voltar** para uma versão que ainda está na máquina:

```bash
sudo ln -sfn releases/<versão> /opt/lupa-recorder/current
sudo systemctl restart lupa-recorder
```

## 6. Links assinados e o servidor de vídeo (`sign-url.py`)

O servidor de vídeo (`:8383`) só responde a link assinado. O `packaging/sign-url.py` assina, lendo o
segredo do `/var/lib/lupa-recorder/agent.toml` (por isso o `sudo`). Rode na pasta do código.

```bash
C=<canal>; D=$(date +%F)

# saúde (não precisa de assinatura)
curl -s http://127.0.0.1:8383/v1/health

# situação dos canais
curl -s "http://127.0.0.1:8383$(sudo python3 packaging/sign-url.py path /v1/status)"

# a playlist do dia de um canal
curl -s "http://127.0.0.1:8383/v1/play/$C/$D.m3u8?$(sudo python3 packaging/sign-url.py scope $C $D)"

# ao vivo no VLC (link de 24 h; abra no PC pela Tailscale)
echo "http://$(tailscale ip -4):8383$(sudo python3 packaging/sign-url.py live $C)"
```

Outro segredo ou outro arquivo: `--secret <valor>` ou `--config <caminho>`. **Não cole** esses links
em chat ou chamado: são a chave do vídeo por 24 h.

**Rota só de áudio** (transcrição ao vivo; `<hhmmss>` é o início de um bloco, como no `status`):

```bash
curl -s -o /tmp/bloco.mka -w '%{http_code} %{size_download} bytes\n' \
  "http://127.0.0.1:8383/v1/audio/$C/$D/<hhmmss>.mka?$(sudo python3 packaging/sign-url.py scope $C $D)"
rm /tmp/bloco.mka
```

Certo: `200` e poucos MB.

## 7. Disco

| Quero | Comando |
|---|---|
| Espaço livre | `df -h /mnt/acervo` |
| Espaço por canal | `sudo du -sh /mnt/acervo/lupa-recorder/*` |
| Disco montado? | `findmnt /mnt/acervo` (nada = não montado: `sudo mount -a`) |

A limpeza é sozinha (retenção por `tier` do canal). Regras no [README §10](../README.md#10-espaço-em-disco-e-limpeza).

## 8. Receitas

**Canal novo de TV ou rádio**

1. `$LR probe "<link>"` (ou `probe --navegador [--protocolo http] "<página>"`).
2. Na Lupa: Gravadores → aba **Canais** → **Novo canal** (TV ou Rádio) → escolha o gravador → copie o
   cadastro sugerido.
3. Em 30 s: `sudo journalctl -u lupa-recorder -n 20` mostra o canal subindo, e `sudo -u lupa $LR status` os primeiros blocos.

**Rádio de link fixo ganhando plano B**

1. Ache a página com o player da rádio.
2. `$LR probe --navegador --protocolo http "<página>"`; se não tocar, tente `--clique`.
3. ✅? Na Lupa, no canal: "Página da rádio (plano B)" = a página (e "Cliques", se usou).

**Canal com conta pedindo login de novo** (`sessão expirada` na Lupa)

1. `sudo -u lupa $LR sessao abrir <conta>` e o login pelo `chrome://inspect` (README §9).
2. `sudo -u lupa $LR probe --navegador "<página>" --conta <conta>` deve dar ✅.

**Canal parado ou caindo**

1. `sudo -u lupa $LR status` (blocos e últimos eventos).
2. `sudo journalctl -u lupa-recorder --since "-1 h" | grep <canal>`.
3. Link morto? `probe` no link; renovável (YouTube/navegador)? veja `renovacao_falhou` e o último erro na Lupa.
4. Na Lupa, o motivo aparece embaixo do canal na aba **Canais**.

**Canal do YouTube parado com "Sign in to confirm you're not a bot"**

O YouTube barrou o endereço da máquina. Confira se o IPv4 passa (não imprime link):

```bash
B=/opt/lupa-recorder/current/bin
sudo -u lupa env HOME=/var/lib/lupa-recorder/cache $B/yt-dlp -4 --js-runtimes deno:$B/deno \
    --skip-download --print "%(live_status)s" "https://www.youtube.com/@SBT/live"
```

`is_live`? Faça a máquina preferir IPv4 e reinicie (todos os canais param por alguns segundos):

```bash
grep -qxF 'precedence ::ffff:0:0/96  100' /etc/gai.conf || echo 'precedence ::ffff:0:0/96  100' | sudo tee -a /etc/gai.conf
sudo systemctl restart lupa-recorder
```

**Depois de atualizar**

```bash
$LR --version
sudo -u lupa $LR doctor
sudo -u lupa $LR status
sudo journalctl -u lupa-recorder --since "-10 min" -p warning
```

**Mandar diagnóstico para alguém**: `sudo -u lupa $LR doctor --json` e `sudo -u lupa $LR status`. Nunca
a pasta `sessoes/`, o `agent.toml` (tem o segredo e a chave da Lupa) nem links assinados.

## 9. `lupa-leitor` (Windows, legado)

Nos gravadores Windows do SMI (BOV06, SPO08), no PowerShell. Detalhes em [`leitor.md`](leitor.md).

| Quero | Comando |
|---|---|
| Instalar ou atualizar | `powershell -ExecutionPolicy Bypass -File .\packaging\windows\install.ps1` |
| Estado do serviço | `Get-Service LupaLeitor` |
| Reiniciar (depois de mudar o `leitor.toml`) | `Restart-Service LupaLeitor` |
| Registros | `Get-Content C:\lupa-leitor\logs\LupaLeitor.err.log -Tail 50 -Encoding UTF8` |
| Canais que ele acha nas pastas do legado | `& C:\lupa-leitor\current\Scripts\lupa-leitor.exe descobrir --config C:\lupa-leitor\leitor.toml` |
| Recuperação do serviço (3 reinícios) | `sc.exe qfailure LupaLeitor` |
| Tarefa vigia | `Get-ScheduledTask -TaskName "Lupa Leitor - vigia" \| Get-ScheduledTaskInfo` |
| Serviço parou ou a máquina sumiu | `powershell -ExecutionPolicy Bypass -File .\packaging\windows\diagnostico-servico.ps1` e mande a saída |

`lupa-leitor run [--config] [--canais]` é o que o serviço roda.

## 10. Desenvolver

No seu computador, na pasta do repositório:

```bash
uv sync                              # instala as versões exatas do uv.lock
uv run ruff check .
uv run pytest                        # usa um ffmpeg falso
uv run lupa-recorder doctor --sem-rede
uv run lupa-recorder probe "<link>"  # testa link daqui também
```

O `probe --navegador` local precisa do Chromium do Playwright (`uv run playwright install chromium`).
Lançar versão: README §17.

## 11. Comandos do lado da Lupa

Rodam na VM1, na pasta `/opt/lupa/repo`:

```bash
# canais com o link para revisar (token em link fixo, rádio sem plano B, YouTube agendado, HLS sem qualidade)
docker compose -f docker-compose.vm1.yml exec django python manage.py revisar_links
docker compose -f docker-compose.vm1.yml exec django python manage.py revisar_links --gravador casa-01
```

Só lê e nunca mostra o link. Explicação de cada item no `docs/gravacao-tv-radio/praca-nova.md` da Lupa.
