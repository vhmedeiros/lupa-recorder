# Lupa Leitor (`lupa-leitor`)

> Produto **próprio**, separado do `lupa-recorder` (decisão de 01/12/2026). Mora neste repositório
> só para reaproveitar o núcleo já testado (catálogo, player, corte de clipe, conversa com a Lupa).
> Visão de conjunto de toda a gravação de TV/rádio: `Lupa/docs/gravacao-tv-radio/sistema-hoje.md`.

## O que é

Os gravadores **Windows** espalhados pelo Brasil rodam o sistema **legado SMI**
(`ConversionWebApp`, `RecorderMonitor`, `LimparArquivo`), que já grava TV e rádio 24h. O Lupa
Leitor roda nessas máquinas e **só lê** o que o legado grava. Com isso, a Lupa ganha:
- o **Estúdio** assistindo o dia de cada canal;
- **clipes cortados na própria máquina**;
- heartbeat, alertas e configuração pela tela **Gravadores**.

**O legado continua funcionando em paralelo:** nada dele é alterado, movido ou apagado. Mais tarde,
essas máquinas viram gravadoras da Lupa (`lupa-recorder`) e o legado sai.

| | Gravador (`lupa-recorder`) | **Leitor (`lupa-leitor`)** |
|---|---|---|
| Faz | Grava com ffmpeg próprio | Só lê as pastas do legado |
| Sistema | Debian (systemd) | Windows (serviço `LupaLeitor`) |
| Comando | `lupa-recorder run` | `lupa-leitor run` |
| Pasta e config | `/var/lib/lupa-recorder/agent.toml` + `channels.yaml` | `C:\lupa-leitor\leitor.toml` + `canais.yaml` |
| Canais | hls, http, youtube, rtsp, v4l2 | só `pasta_legado` (recusa os outros) |
| Ao vivo | Sim | Não: o mais recente é o último bloco fechado |

## Em produção (02/12/2026)

| Máquina | Conteúdo | Fuso | IP Tailscale | Versão |
|---|---|---|---|---|
| **BOV06** (Boa Vista) | 8 TVs | UTC−4 | `100.119.27.91` | 0.1.5 |
| **SPO08** (São Paulo) | ~60 rádios + 5 TVs | UTC−3 | `100.96.189.5` | 0.1.5 |

Plano, andamento e passo a passo (instalar, cadastrar, atualizar): `Lupa/docs/gravacao-tv-radio/leitor-legado.md`.

## Como o legado grava (o que o leitor lê)

```
D:\Sistema\ftp\arquivos\<origem>\<AAAA-MM-DD>\<canal>\
    stream-133-953792.mp4      ← o ffmpeg do legado escrevendo (ignorado)
    21.40.00-21.44.00.mp4      ← bloco fechado e renomeado (início-fim, arredondado ao minuto)
    21.40.00-21.44.00.jpg      ← miniatura do legado (usada no rolo de quadros)
```
- **`<origem>`:** `stream` ou o IP do encoder.
- **`<canal>`:** o nome (ex.: `Band`) ou o **id do veículo no banco do legado** (ex.: `45195`).
- **Blocos:** TV em MP4 de 4 min; rádio em MP3 de 10 min.

## Como funciona

| Módulo | Papel |
|---|---|
| `config.py` | `leitor.toml` (`[agent]`, `[paths]`, `[legado].raizes`, `[security]`, `[http]`, `[lupa]`) e `canais.yaml` (`CanalLegado`: `pasta` com `{data}`, `id_legado`) |
| `indexador.py` | A cada 30 s lê a pasta de hoje e a de ontem de cada canal. Pega os blocos renomeados e parados há 30 s e os grava no catálogo. **Início = fim da escrita − duração** (ffprobe). Os pedaços do player são cortados nos quadros-chave (~6 s). Bloco que o legado apagou vira `purged` (o leitor nunca apaga nada). |
| `http_leitor.py` | Servidor do núcleo (assinatura HMAC, CORS, `/v1/day`). A playlist do dia lista pedaços com **URL própria** (`/v1/fatia/...`), gerados **na hora** do MP4/MP3 (`ffmpeg -c copy -output_ts_offset`, ~75 ms), com cache curto (2 GB). O salto vai **1 ms depois** do corte (0.1.17): o corte é o quadro-chave arredondado ao milésimo e, arredondado para baixo, o ffmpeg voltava ao quadro-chave anterior — o pedaço repetia 1,2 s do anterior e o player deixava a voz à frente da imagem |
| Miniaturas (`http_leitor.py`) | O rolo de quadros do Estúdio usa os **`.jpg` do próprio legado**, um por bloco de 4 min. `/v1/thumbs/<canal>/<dia>.vtt` monta o WebVTT no formato do gravador (segundos desde a meia-noite, no fuso da Lupa) e `/v1/thumbs/<canal>/<dia>/legado/<bloco>.jpg` serve a imagem (só lendo). Não gasta processamento. Mais quadros por bloco, extraídos do MP4, ficam para depois, se fizer falta |
| `descoberta.py` | A cada 5 min acha as pastas de canal com gravação hoje e o **link do stream** de cada uma, lido da linha de comando do ffmpeg do legado. Vai no heartbeat e aparece na Lupa como "Canais encontrados na máquina" |
| `cli.py` | `lupa-leitor run` monta: `GerenteDeFontes` do núcleo (troca **um** canal sem mexer nos outros) com um indexador por canal, cortes de clipe, heartbeat (`agente: "lupa-leitor"`, versão própria, disco do legado, canais descobertos), config da Lupa (`/me/config`) validada pelas regras do leitor e o HTTP do leitor |

Os **clipes** usam o mesmo código do gravador (`sync/clipes.py`): `concat` + `inpoint` sobre os
MP4/MP3 originais, sem recodificar. O buraco tolerado é de 10 s, o que cobre os 6–8 s entre blocos de
algumas TVs do legado. TV sai em MP4 com capa, rádio em MP3.

## Instalar ou atualizar (na máquina Windows)

1. Copie a pasta do repositório `lupa-recorder` para a máquina (RustDesk) e abra o **PowerShell como administrador** dentro dela.
2. Rode:
   ```powershell
   powershell -ExecutionPolicy Bypass -File .\packaging\windows\install.ps1
   ```
   O instalador:
   - baixa **uv 0.13.10**, **ffmpeg 7.1.1** e **WinSW 2.12.0** em versão fixa, conferindo o SHA-256;
   - instala o Python 3.11.18 e o lupa-leitor em `C:\lupa-leitor\releases\<versão>`;
   - cria `leitor.toml` (com um segredo novo, mostrado no fim) e `canais.yaml`;
   - registra o serviço **LupaLeitor**, que reinicia sozinho se cair (ver "Reiniciar sozinho" abaixo);
   - liga o modo **unattended** da Tailscale (conecta mesmo sem ninguém logado);
   - libera a porta 8383 no firewall **só** para a Tailscale.
3. Instale a **Tailscale para Windows** e entre na rede da Lupa.
4. Na Lupa:
   1. **Gravadores → Novo gravador**, com tipo **Leitor (legado SMI)**. Cole o segredo mostrado pelo instalador em "Segredo do vídeo".
   2. Copie a chave para a seção `[lupa]` do `C:\lupa-leitor\leitor.toml`.
   3. Na máquina: `Restart-Service LupaLeitor`.
   4. Acrescente a rota `/rec/<slug>/` no Caddy da VM1 (`docs/deploy.md` da Lupa).
5. Quando a máquina aparecer online: **Gerenciar pela Lupa** → em **"Canais encontrados na máquina"**, clique em **Adicionar** e escolha o veículo.

**Atualizar:** copie a versão nova do repositório e rode o mesmo `install.ps1`. Os dados e a configuração ficam.
Se o serviço não parar em 90 s (leitor ocupado, por exemplo servindo a transcrição ao vivo), o instalador encerra o
processo; durante a troca, a recuperação do Windows fica desligada, para não religar a versão antiga (achado na
BOV06, 13/12/2026: `Stop-Service` desistia e o serviço voltava na versão anterior).

## Configuração (`C:\lupa-leitor\leitor.toml`)

| Seção | Campo | O quê |
|---|---|---|
| `[agent]` | `name` | Identidade da máquina (o instalador usa `leitor-<nome-do-computador>`) |
| `[paths]` | `system_root`, `data_root` | Catálogo + cache de pedaços (`dados`) e rascunho dos clipes (`temp`) |
| `[legado]` | `raizes` | Onde o legado grava. Vazio = `?:\Sistema\ftp\arquivos` em todos os discos |
| `[legado]` | `fuso_lupa_horas` | Fuso da Lupa (padrão −3, Brasília). O "dia" do Estúdio é montado nele, mesmo com a máquina em outro fuso. **O relógio da máquina não é alterado** |
| `[security]` | `hmac_secret` | Gerado pelo instalador; o mesmo valor vai na Lupa como "Segredo do vídeo" |
| `[http]` | `port` | 8383 (firewall aberto só para a Tailscale) |
| `[lupa]` | `url`, `recorder_key` | Endereço da Lupa e a chave mostrada em Gravadores → Novo gravador |

## Operar

```powershell
Get-Service LupaLeitor                     # estado do serviço
Restart-Service LupaLeitor                 # depois de mudar o leitor.toml
Get-Content C:\lupa-leitor\logs\LupaLeitor.err.log -Tail 50 -Encoding UTF8   # os registros do leitor saem aqui
& C:\lupa-leitor\current\Scripts\lupa-leitor.exe descobrir --config C:\lupa-leitor\leitor.toml
sc.exe qfailure LupaLeitor                 # a recuperação: 3 reinícios
sc.exe qc LupaLeitor                       # partida: AUTO_START (DELAYED)
Get-ScheduledTask -TaskName "Lupa Leitor - vigia" | Get-ScheduledTaskInfo   # a vigia: última e próxima rodada
tailscale status                           # a máquina na Tailscale
```

Serviço parou ou a máquina sumiu? Rode o `diagnostico-servico.ps1` (seção abaixo) e mande a saída.

## Reiniciar sozinho (0.1.16)

O serviço não voltava em dois casos:

- **Saída "limpa" fora de uma parada pedida.** O WinSW só pede ao Windows para reiniciar quando o leitor sai
  com código de erro; com 0, o serviço fica parado. Agora o leitor sai com erro se parar sem pedido, e o
  instalador liga o `failureflag` (a recuperação vale também para parada com erro), três tentativas
  (10 s, 30 s, 60 s) e a partida **atrasada** no boot (depois da rede).
- **Qualquer outro caso** (inclusive o que ainda não conhecemos): a tarefa agendada **"Lupa Leitor - vigia"**
  (conta SYSTEM, a cada 5 min e 3 min depois do boot) religa o serviço se ele estiver parado com partida
  Automática. Para deixar o leitor parado de propósito: `Set-Service LupaLeitor -StartupType Manual`.

A máquina **sumir da Tailscale** depois de reiniciar é outra coisa: sem o modo unattended, a Tailscale para
Windows só conecta com alguém logado. O instalador liga esse modo (`tailscale set --unattended=true`).

Para descobrir por que ele parou numa máquina (eventos do Windows, log do WinSW, partidas e paradas do
leitor, estado da Tailscale), sem mudar nada:

```powershell
powershell -ExecutionPolicy Bypass -File .\packaging\windows\diagnostico-servico.ps1
```

## Limites

- **Rolo de quadros:** um quadro a cada 4 min (o `.jpg` do legado). No zoom "4 min por quadro" cai certo; ao aproximar, o mesmo quadro se repete.
- **Sem ao vivo:** atraso de até 4 min na TV e 10 min no rádio (o legado só fecha o bloco no fim).
- **Precisão do corte:** igual ao intervalo de quadros-chave do legado. Assistir e saltar no Estúdio é exato; só o corte do clipe pode começar até um intervalo depois.
- **Disco:** o leitor não ocupa o disco do legado. O cache de pedaços fica em `C:\lupa-leitor\dados` (teto de 2 GB).
- **Serviço como conta de sistema (LocalSystem):** é o que permite ler a linha de comando do ffmpeg do legado e as pastas dele. O leitor só lê.

## Histórico de versões

| Versão | PR | O quê |
|---|---|---|
| 0.1.0 | #9 | Primeira versão: indexador, pedaços do player do MP4/MP3, descoberta, cortes, heartbeat, config pela Lupa, instalador Windows, CI em Windows |
| 0.1.1 | #10 | Heartbeat informa o disco das gravações (achado na BOV06: `C:` vazio, `D:` com o acervo) |
| 0.1.2 | #11 | Indexa **hoje primeiro**, do mais novo ao mais antigo; para o canal no meio do lote; instalador reconstrói o pacote sempre |
| 0.1.3 | #12 | Dia no **fuso da Lupa** (BOV06 em UTC−4: às 00:40 de Brasília o Estúdio via "0% do dia"); instalador acha a Tailscale em Program Files |
| 0.1.4 | #13 | Rolo de quadros do Estúdio com os `.jpg` do legado |
| 0.1.5 | #30 | Núcleo do gravador 0.3.14: canal errado vindo da Lupa não derruba os outros (0.3.12); corte longo não volta para a fila (0.3.14) |
| 0.1.6 | #31 | Clipe de rádio recente não falha mais por esperar pouco (espera de até 24 min no bloco de 10 min) nem segura a fila dos outros cortes |
| 0.1.7 | #32 | Aviso de "pronto" ou "falhou" à Lupa não trava os outros cortes |
| 0.1.8 | #33 | Corte com acento ou apóstrofo no caminho não quebra mais |
| 0.1.9 | #34 | Pastas de corte que sobraram de uma queda (em `C:\lupa-leitor\temp`) são apagadas na partida |
| 0.1.10 | #35 | Arquivo que o ffprobe não lê (ou com horário repetido) não é medido de novo a cada 30 s; ffprobe lento não derruba a volta do canal; o que o legado apagou antes de ontem passa a aparecer como apagado (um dia antigo conferido por volta) |
| 0.1.11 | #36 | Cache de pedaços: o mesmo pedaço pedido duas vezes ao mesmo tempo é gerado uma vez; arquivo em uso não quebra a limpeza; restos `.parcial` são apagados |
| 0.1.12 | #37 | Página de teste do player: versão exata do `hls.js`, com conferência do arquivo; só toca a playlist da própria máquina |
| 0.1.13 | #38 | Servidor local fecha conexão parada há 60 s (antes, cada navegador que sumia prendia uma thread) |
| 0.1.14 | #40 | Clipe com quadro de som estragado não falha mais: o corte refaz só o som. Erro de clipe em frase simples; o detalhe técnico fica no log |
| 0.1.15 | #47 | Nome de canal só sem acento, a mesma regra do gravador |
| 0.1.16 | #53, #54 | Rota `/v1/audio/...mka` (só o áudio do MP4/MP3 do legado, para a transcrição ao vivo); reinicia sozinho: sai com erro se parar sem pedido, `failureflag`, 3 tentativas, partida atrasada, tarefa "vigia" e Tailscale unattended; `diagnostico-servico.ps1`. Instalador (#54): para o serviço sem desistir (90 s, depois encerra o processo) e sem a recuperação religar a versão antiga |
| 0.1.17 | — | **Voz à frente da imagem no Estúdio** (BOV06): 40% dos pedaços começavam no quadro-chave anterior ao corte e repetiam 1,2 s do pedaço de antes (o corte arredondado ao milésimo caía uma fração antes do quadro-chave real, que no legado tem fração de milésimo). O hls.js joga fora o áudio repetido, mas não o vídeo, e a imagem ficava para trás. O salto agora vai 1 ms depois do corte; cache de pedaços em pasta nova (`dados\cache-fatias\v2`), para não servir os pedaços antigos |
| 0.1.18 | — | **Imagem atrás do som no Estúdio** (SPO08): com quadros B, o corte pela duração deixava no fim de cada pedaço o começo do seguinte (0,17 a 0,28 s), e o hls.js empurrava a imagem: 0,12 a 0,28 s de atraso depois da primeira emenda. O pedaço de TV agora termina no quadro-chave seguinte (`-f segment`), sem repetir imagem; o relógio soma 10 s em todos os pedaços, para o primeiro do bloco não ficar 0,08 s fora; cache em `v3`. Rádio não muda |
| 0.1.19 | — | **O leitor não subia** (0.1.18, nas duas máquinas, 30/12/2026): o gerente de canais, dividido com o gravador, passou a ler `url_resolver` (gravador 0.3.35), que o canal do leitor não tem. Teste novo sobe o leitor inteiro, com canais e sinal para a Lupa (`tests/leitor/test_partida.py`) |

## Validação

- **Prova do player**, com hls.js 1.7.4 (o do Estúdio), em WebKit e Firefox, sobre arquivos no formato do legado:
  - salto no segundo exato, mesmo com quadro-chave a cada 10 s;
  - virada entre pedaços e entre blocos sem travar;
  - MP3 também funciona.
- **Leitor real em container**, contra uma pasta que imita o legado:
  - descobriu os canais e indexou os blocos, ignorando o arquivo em gravação;
  - tocou no navegador;
  - clipe de TV de 70 s cruzando dois blocos saiu com **70,0 s**, na mesma taxa da gravação; MP3 de 45 s saiu com 45,0 s.
- **CI:** testes do leitor também em Windows.
- **Campo (02/12):** BOV06 (8 TVs) e SPO08 (rádios e TVs) em produção — Estúdio tocando, clipes cortados na máquina e prontos na Lupa.
