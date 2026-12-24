# lupa-recorder

Programa que **grava TV e rádio 24 horas por dia** para a plataforma
[Lupa](https://github.com/vhmedeiros/Lupa). Roda em máquinas próprias, guarda a gravação no disco
delas e corta os clipes pedidos no Estúdio.

> **Estado:** ✅ em produção. Versão do código: **0.3.48**.

Este repositório tem **dois programas**:

| Programa | O que faz | Onde roda | Versão | Documento |
|---|---|---|---|---|
| **`lupa-recorder`** (gravador) | Grava os canais | Debian 12 | 0.3.48 | este README |
| **`lupa-leitor`** (leitor) | Só lê o que o sistema antigo (SMI) já grava | Windows | 0.1.16 | [`docs/leitor.md`](docs/leitor.md) |

> **Visão de conjunto** (gravador, Estúdio e tela Gravadores):
> [`sistema-hoje.md`](https://github.com/vhmedeiros/Lupa/blob/main/docs/gravacao-tv-radio/sistema-hoje.md),
> no repositório da Lupa.

## Sumário

1. [Em linguagem simples](#1-em-linguagem-simples)
2. [Como funciona](#2-como-funciona)
3. [De onde ele grava](#3-de-onde-ele-grava)
4. [Requisitos](#4-requisitos)
5. [Instalar do zero](#5-instalar-do-zero)
6. [Atualizar e voltar versão](#6-atualizar-e-voltar-versão)
7. [Configuração](#7-configuração)
8. [Cadastrar e mudar canais](#8-cadastrar-e-mudar-canais)
9. [Operação do dia a dia](#9-operação-do-dia-a-dia) — guia de todos os comandos: [`docs/comandos.md`](docs/comandos.md)
10. [Espaço em disco e limpeza](#10-espaço-em-disco-e-limpeza)
11. [Corte de clipes](#11-corte-de-clipes)
12. [Capacidade](#12-capacidade)
13. [Quando algo dá errado](#13-quando-algo-dá-errado)
14. [Segurança](#14-segurança)
15. [API](#15-api)
16. [O código](#16-o-código)
17. [Desenvolver](#17-desenvolver)
18. [Limites conhecidos](#18-limites-conhecidos)
19. [Histórico](#19-histórico)

---

## 1. Em linguagem simples

1. A máquina grava cada canal sem parar, em **blocos** de 4 minutos.
2. O funcionário abre o **Estúdio** na Lupa e assiste a qualquer momento do dia.
3. Ele marca um trecho e pede um clipe.
4. Esta máquina corta o trecho e envia o arquivo.
5. O clipe chega ao cliente pelo portal, por e-mail e por WhatsApp.
6. A **transcrição ao vivo** ([`lupa-transcricao-aovivo`](https://github.com/vhmedeiros/lupa-transcricao-aovivo), na
   `transcricao-02`) lê daqui cada bloco que fica pronto, **só o áudio** (rota `/v1/audio`, 0.3.30), e acha as
   palavras-chave dos clientes. Esta máquina só serve o arquivo: a transcrição não roda aqui.

**Se a Lupa ou a internet cair, a máquina continua ligada.** Sem a Lupa, a gravação segue normal. Sem
internet, param os canais que vêm dela; a placa HDMI continua.

## 2. Como funciona

```mermaid
graph LR
    subgraph M["Máquina gravadora"]
        F["Canais<br/>internet · YouTube · placa HDMI"] --> S["Um ffmpeg por canal,<br/>vigiado"]
        S --> D[("Blocos de 4 min<br/>no HD")]
        S --> V["Ao vivo<br/>(memória)"]
        D --> H["Servidor de vídeo :8383"]
        V --> H
        D --> C["Corte de clipes"]
    end
    L["Lupa (VM1)"]
    E["Estúdio"]
    A["Arquivo do clipe<br/>(VM1 ou R2)"]
    M -- "estado · configuração · pedidos" --> L
    E -- "vídeo, pela VM1 e Tailscale" --> H
    C --> A
```

Quem chama a Lupa é **sempre a máquina**:

| A cada | O que ela faz |
|---|---|
| 60 s | Conta como está (heartbeat) |
| 30 s | Pergunta se a configuração dos canais mudou |
| 5 s | Pergunta se há clipe para cortar |

O caminho contrário só existe para o **vídeo do Estúdio**. Ele chega pela Tailscale, com endereço
assinado. Nenhuma porta precisa ser aberta no roteador.

### O que acontece quando dá problema

| Situação | O que o programa faz |
|---|---|
| Um canal cai | Reinicia só ele, esperando cada vez mais (até 60 s) |
| Um canal trava sem cair | Após 90 s sem gravar nada, reinicia só ele |
| Um canal grava, mas sem som, com imagem preta ou parada | Cada bloco que fecha é analisado, com a menor prioridade da máquina. Com 3 blocos seguidos assim (~12 min), a Lupa mostra o canal com problema |
| Um canal cai mais de 6 vezes em 1 h | Marca como instável (*flapping*) e continua tentando |
| A live do YouTube ainda não começou | Continua tentando, com uma linha de log por vez |
| O programa cai | O systemd o liga de novo em 5 s |
| Acaba a luz | Ao voltar, recupera os blocos incompletos e retoma |
| O catálogo se perde | É refeito pelos nomes dos arquivos (`recover`) |
| O disco enche | Apaga os blocos mais antigos e menos importantes (seção 10) |
| A Lupa manda um canal errado | Aplica os outros; o canal errado fica como estava (ou de fora, se é novo) e o erro aparece na Lupa |
| Nenhum canal ou canal errado no `channels.yaml` | Liga assim mesmo: grava os canais bons e espera a configuração da Lupa |
| O relógio está mais de 2 s errado | Não começa a gravar, para não gravar com a hora errada |

A regra do projeto não é "nunca falhar". É **perceber a falha e voltar sozinho**.

## 3. De onde ele grava

| `protocol` | Origem | Como grava | Cuidado |
|---|---|---|---|
| `hls` | Vídeo ou áudio da internet (`.m3u8`) | cópia | Nunca usar `-reconnect*`: trava o ffmpeg |
| `http` | Rádio da internet | cópia | — |
| `rtsp` | Câmera ou encoder | cópia | Ainda sem teste com fonte real |
| `youtube` | Live do YouTube | cópia | Use o link `/@canal/live`; reinicia a cada 3 h; só grava se estiver ao vivo (0.3.31) |
| `v4l2` | Placa de captura HDMI | recomprime (x264) | O canal é escolhido no aparelho ligado à placa |

**Link que vence e só sai da página** (Globo, Band, rádio com token), 0.3.34: `url_resolver: navegador`
com a `pagina_url` do player. O gravador abre a página num Chromium sem tela, pega o link do `.m3u8`
(ou do áudio, em `protocol: http`) no tráfego de rede e repassa ao ffmpeg os cabeçalhos do pedido
(`User-Agent`, `Referer`, `Origin`, `Cookie`). Renova a cada `refresh_interval_seconds` ou 30 min
antes de o link vencer, se a validade estiver no link; sempre testando antes de trocar. Um navegador
por vez na máquina. Plano: [renovação de link](https://github.com/vhmedeiros/Lupa/blob/main/docs/gravacao-tv-radio/renovacao-de-link.md).

**Rádio que muda de servidor** (0.3.35, plano B): canal de link fixo com a `pagina_url` da rádio. Se o
link der **erro de endereço** (404, 410, 403, 401 ou servidor que não existe) 3 vezes seguidas, o
gravador abre a página no navegador, pega o link do áudio, confere que é a rádio ao vivo (responde sem
cabeçalhos, sem duração fixa, 20 s de áudio) e passa a gravar com ele. Com a Lupa gerenciando, avisa a
Lupa, que troca o link do canal e guarda o anterior. Servidor que só não responde (queda passageira)
não dispara nada. Procura que falhou espera 1 h; no máximo 3 trocas em 24 h. Link novo com token grava,
mas não vira link fixo.

**Cópia** guarda o sinal como veio e quase não usa processador. A placa HDMI entrega vídeo bruto, por
isso precisa recomprimir.

TV aberta por antena (DVB) foi **adiada**: ver GRV-01 nas
[decisões](https://github.com/vhmedeiros/Lupa/blob/main/docs/gravacao-tv-radio/issues.md).

## 4. Requisitos

| Item | Precisa |
|---|---|
| Sistema | Debian 12 |
| Processador | Qualquer um dos últimos 10 anos para canais de internet; a placa HDMI pede bem mais (seção 12) |
| Memória | 8 GB |
| Disco do sistema | SSD de 120 GB ou mais |
| Disco da gravação | HD comum de 1 TB ou mais, **só para isso** |
| Rede | Cabo, e acesso à Tailscale da Lupa |

⚠️ **Não grave no SSD.** A escrita contínua desgasta um SSD comum em menos de um ano.

Detalhes de compra:
[`requisitos-hardware.md`](https://github.com/vhmedeiros/Lupa/blob/main/docs/gravacao-tv-radio/requisitos-hardware.md).

## 5. Instalar do zero

### 5.1 Preparar o disco da gravação

⚠️ **O `mkfs` apaga o disco inteiro.** Confira o nome duas vezes. Troque `/dev/sdX` pelo disco certo.

```bash
lsblk
sudo mkfs.ext4 -L acervo /dev/sdX
sudo mkdir -p /mnt/acervo
echo "UUID=$(sudo blkid -s UUID -o value /dev/sdX) /mnt/acervo ext4 noatime 0 2" | sudo tee -a /etc/fstab
sudo systemctl daemon-reload
sudo mount /mnt/acervo
df -h /mnt/acervo
```

### 5.2 Baixar o código

O repositório é privado. Use uma chave só desta máquina e **só de leitura** (*deploy key*):

```bash
sudo apt install -y git curl
mkdir -p ~/.ssh && chmod 700 ~/.ssh
ssh-keygen -t ed25519 -f ~/.ssh/lupa_recorder -N "" -C "$(hostname)"
cat >> ~/.ssh/config <<'EOF'
Host github-recorder
    HostName github.com
    User git
    IdentityFile ~/.ssh/lupa_recorder
    IdentitiesOnly yes
EOF
chmod 600 ~/.ssh/config
cat ~/.ssh/lupa_recorder.pub
```

Cole a linha no GitHub, em **Settings → Deploy keys**, com "Allow write access" **desmarcado**. Depois:

```bash
cd ~
git clone git@github-recorder:vhmedeiros/lupa-recorder.git
cd lupa-recorder
```

Na primeira conexão, só digite `yes` se o código for `SHA256:+DiY3wvvV6TuJJhbpZisF/zLDA0zPMSvHdkr4UvCOqU`.

### 5.3 Preparar a máquina

```bash
sudo ./packaging/bootstrap.sh
sudo tailscale up
```

Pode rodar o `bootstrap.sh` de novo sem medo. Ele **nunca formata disco**. Ele:

1. instala ffmpeg, chrony (relógio), Tailscale e o `uv` em versão exata;
2. cria o usuário `lupa`, sem login;
3. confere se `/mnt/acervo` está montado;
4. cria as pastas e limita o tamanho dos logs;
5. registra os serviços e a checagem a cada 15 min.

### 5.4 Configurar

```bash
openssl rand -hex 32     # segredo do vídeo: copie
sudo cp agent.toml.example /var/lib/lupa-recorder/agent.toml
sudo cp channels.yaml.example /var/lib/lupa-recorder/channels.yaml
sudo nano /var/lib/lupa-recorder/agent.toml
sudo nano /var/lib/lupa-recorder/channels.yaml
sudo chown lupa:lupa /var/lib/lupa-recorder/agent.toml /var/lib/lupa-recorder/channels.yaml
sudo chmod 600 /var/lib/lupa-recorder/agent.toml
```

- Em `agent.toml`: o nome da máquina e o segredo.
- Em `channels.yaml`: os canais. Apague os de exemplo que não usar, mas **deixe pelo menos um**. Sem
  nenhum, o programa não liga.

### 5.5 Instalar e ligar

```bash
sudo lupa-recorder-install-release 0.3.35 ~/lupa-recorder
sudo -u lupa /opt/lupa-recorder/current/bin/lupa-recorder doctor
sudo systemctl enable --now lupa-recorder
sudo journalctl -u lupa-recorder -f
```

**Certo:** o `doctor` sem nenhum ❌ (o ⚠️ de DVB é normal) e `iniciando <canal>` no log.

### 5.6 Ligar à Lupa

1. Na Lupa, **Gravadores → Novo gravador**. Cole o segredo em "Segredo do vídeo".
2. Copie a chave. Ela aparece **uma única vez**.
3. Na máquina, preencha a seção `[lupa]` do `agent.toml` e reinicie.
4. Crie a rota `/rec/<nome>/` na VM1
   ([passo a passo](https://github.com/vhmedeiros/Lupa/blob/main/docs/deploy.md)).
5. Quando a máquina ficar online, ligue **Gerenciar pela Lupa**.

### 5.7 Na BIOS

Ative **Restore on AC Power Loss = Power On**. Sem isso, a máquina não liga sozinha depois de faltar luz.

### Onde fica cada coisa

| Caminho | O que é |
|---|---|
| `/opt/lupa-recorder/releases/<versão>` | versões instaladas |
| `/opt/lupa-recorder/current` | atalho para a versão em uso |
| `/var/lib/lupa-recorder/agent.toml` | configuração e segredos. **Não apague** |
| `/var/lib/lupa-recorder/channels.yaml` | canais (`.anterior` é a versão de antes) |
| `/var/lib/lupa-recorder/catalog.sqlite3` | catálogo dos blocos |
| `/var/lib/lupa-recorder/thumbs/` | miniaturas |
| `/var/lib/lupa-recorder/sessoes/<conta>/` | perfil do navegador com o login de cada conta (0.3.34). Dado sensível: **não copie** |
| `/opt/lupa-recorder/navegador/` | o Chromium dos canais `navegador` (~260 MB, instalado pela release) |
| `/mnt/acervo/lupa-recorder/<canal>/<AAAA-MM-DD>/HHMMSS.ts` | blocos (`.part` = sendo gravado) |
| `/run/lupa-recorder/live` | ao vivo, em memória |

## 6. Atualizar e voltar versão

⚠️ Atualizar **interrompe a gravação por alguns segundos**. Evite horário de jornal.

```bash
cd ~/lupa-recorder && git checkout main && git pull
sudo lupa-recorder-install-release <versão> ~/lupa-recorder --restart
/opt/lupa-recorder/current/bin/lupa-recorder --version
sudo journalctl -u lupa-recorder -n 40 --no-pager
```

`<versão>` é o número no `pyproject.toml`. Se não bater, o instalador não troca a versão em uso.
Reinstalar o número que está em uso (06/12/2026) não apaga a pasta dele: a nova vai para
`releases/<versão>-<data>`, e o `current` só troca quando ela está pronta. Isso vale também para a
pasta em que o serviço ainda roda, se a instalação anterior foi sem `--restart`. As pastas antigas
ficam em `/opt/lupa-recorder/releases/`; dá para apagar à mão as que não estão em uso.
O instalador se mantém em dia sozinho (22/12/2026): se o `packaging/install-release.sh` do repo
for diferente da cópia em `/usr/local/sbin`, ele troca a cópia e roda a versão nova (aviso "Este
script mudou no repo"). Os serviços do systemd e as travas que já existem em `/etc/systemd/system`
também são trocados quando mudam, guardando o anterior em `<arquivo>.anterior`; o que não existe não
é criado (travas tiradas de propósito continuam fora). Antes disso, a 0.3.35 instalou com o script
velho e ficou sem o Chromium. Máquina com instalador anterior a esta data: copie-o uma vez à mão,
`sudo install -m 0755 packaging/install-release.sh /usr/local/sbin/lupa-recorder-install-release`.
O resto do `packaging/` (journald, timer novo) ainda pede `sudo ./packaging/bootstrap.sh`.

**Limite de memória** (06/12/2026): `MemoryHigh=20%` e `MemoryMax=25%` da memória da máquina
(antes, 2G fixo). O teto vale para o gravador e todos os ffmpeg, e inclui o cache dos blocos recém-
-gravados. Para conferir: `systemctl show lupa-recorder -p MemoryHigh -p MemoryMax`.

**Travas do serviço** (06/12/2026): `packaging/lupa-recorder-travas.conf` vai para
`/etc/systemd/system/lupa-recorder.service.d/travas.conf` (o `bootstrap.sh` instala). Limitam o que
o gravador pode fazer na máquina: sem virar root, `/usr` e `/etc` só leitura, `/home` invisível,
só a placa de captura e o som em `/dev`. A nota do `systemd-analyze security` cai de 9,2 para ~1,8.
Se algo parar de funcionar, desligue apagando esse arquivo, `daemon-reload` e `restart`.

**Voltar** para uma versão que ainda está na máquina:

```bash
ls /opt/lupa-recorder/releases
sudo ln -sfn releases/<versão> /opt/lupa-recorder/current
sudo systemctl restart lupa-recorder
```

## 7. Configuração

### `agent.toml` (a máquina)

Depois de mudar: `sudo systemctl restart lupa-recorder`.

| Seção | Campo | Padrão | Uso |
|---|---|---|---|
| `[agent]` | `name` | obrigatório | nome da máquina |
| `[paths]` | `data_root` | obrigatório | gravações (HD) |
| `[paths]` | `system_root` | obrigatório | catálogo e miniaturas (SSD) |
| `[paths]` | `live_root` | `/run/lupa-recorder/live` | ao vivo |
| `[retention]` | `watermark_high_data` / `watermark_low_data` | `0.85` / `0.70` | disco da gravação: começa a apagar em 85% e para em 70% |
| `[retention]` | `watermark_high_system` / `watermark_low_system` | `0.85` / `0.70` | disco do sistema: apaga as miniaturas mais antigas (nunca as de hoje, nunca o catálogo) |
| `[security]` | `hmac_secret` | obrigatório | segredo do vídeo, o mesmo da Lupa |
| `[http]` | `port` | `8383` | porta do vídeo |
| `[http]` | `bind_tailnet` / `tailnet_ip` | `true` / automático | escutar na Tailscale |
| `[lupa]` | `url`, `recorder_key` | vazio | conversa com a Lupa; sem a seção, só grava |
| `[lupa]` | `intervalo_heartbeat_s` | `60` | de 15 a 600 |

### `channels.yaml` (os canais)

Com **Gerenciar pela Lupa** ligado, a Lupa escreve este arquivo. **Não o edite à mão.**

| Campo | Padrão | Uso |
|---|---|---|
| `id`, `slug` | obrigatórios | número e nome curto, sem repetir |
| `kind` | obrigatório | `tv` ou `radio` |
| `protocol` | obrigatório | ver a seção 3 |
| `url` | — | link (não vale para a placa) |
| `url_resolver` | `static` | `static` (link fixo), `yt_dlp` (YouTube), `http_refresh` (link que muda, por uma API) ou `navegador` (link que só sai da página, 0.3.34) |
| `quality_profile` | — | qualidade do YouTube, por exemplo `480p` |
| `url_refresh_url`, `url_refresh_json_path`, `refresh_interval_seconds` | —, `url`, `2400` | só `http_refresh` (o intervalo vale também no `navegador`) |
| `pagina_url` | — | `navegador`: a página com o player (`url` não é preciso). `static`: página da rádio, plano B (0.3.35, seção 3) |
| `conta` | — | `navegador`: perfil com login, em `/var/lib/lupa-recorder/sessoes/<conta>/` |
| `padrao_link` | `\.m3u8` ou áudio | `navegador` e plano B (`static` com `pagina_url`, 0.3.36): expressão do link procurado no tráfego |
| `cliques` | — | `navegador` e plano B (0.3.36): até 5 botões a clicar antes de o player tocar, pelo texto (`Aceitar`, `Assistir`) ou por seletor CSS com `css:` (`css:#play`, botão só de ícone). Procura também dentro de quadros (iframe) |
| `archive_profile` | `copy` | `copy`; na placa, `x264-720p` ou `x264-480p` |
| `tier` | `standard` | quantos dias guardar (seção 10) |
| `segment_seconds` | `240` | tamanho do bloco; precisa dividir 3600 sem sobra |
| `thumbnails` | `false` | miniaturas (só TV) |
| `live` | `true` | ao vivo |
| `transcribable` | `false` | reservado |
| `video_device`, `audio_device` | — | só placa |
| `input_format`, `video_size`, `framerate` | `mjpeg`, `1280x720`, `30` | só placa |

Na placa, use o caminho `/dev/v4l/by-path/...`: placas iguais têm o mesmo nome nos outros caminhos.

## 8. Cadastrar e mudar canais

**Pela Lupa (recomendado):** Gravadores → a máquina → **Novo canal** ou **Editar**. Em até 30 s a
máquina aplica a mudança e **reinicia só aquele canal**.

**À mão** (gerência desligada): edite o `channels.yaml` e reinicie o serviço. Todos os canais reiniciam.

Antes, teste o link:

```bash
/opt/lupa-recorder/current/bin/lupa-recorder probe "https://link-do-canal"
```

Ele diz se o link funciona, quantos GB por dia vai gastar e sugere o cadastro.

Canal `navegador` (0.3.34): dê a **página** e teste a receita antes de cadastrar. A saída mostra só o
servidor do link achado, os cabeçalhos repassados, quando ele vence e se respondeu:

```bash
/opt/lupa-recorder/current/bin/lupa-recorder probe --navegador "https://pagina-do-ao-vivo" \
    [--protocolo http] [--conta globo-df] [--padrao 'live.*\.m3u8'] [--clique "Assistir"]
```

## 9. Operação do dia a dia

> Todos os comandos, com as opções e como ler a saída: **[`docs/comandos.md`](docs/comandos.md)**.

Para encurtar os comandos: `LR=/opt/lupa-recorder/current/bin/lupa-recorder`

| Quero | Comando |
|---|---|
| Ver se está ligado | `systemctl status lupa-recorder` |
| Acompanhar | `sudo journalctl -u lupa-recorder -f` |
| Ver blocos e eventos de cada canal | `sudo -u lupa $LR status` |
| Checar a máquina | `sudo -u lupa $LR doctor` |
| Testar um link | `$LR probe "<link>"` |
| Medir a máquina | `sudo -u lupa $LR bench --segundos 60` |
| Refazer o catálogo (serviço parado) | `sudo -u lupa $LR recover` |
| Ver registros errados (grava só com `--aplicar`) | `sudo -u lupa $LR consertar-catalogo` |
| Reiniciar | `sudo systemctl restart lupa-recorder` |
| Parar / ligar | `sudo systemctl stop lupa-recorder` / `sudo systemctl start lupa-recorder` |
| Espaço no disco | `df -h /mnt/acervo` |
| Espaço por canal | `sudo du -sh /mnt/acervo/lupa-recorder/*` |
| Testar a rota só de áudio (0.3.30) | ver abaixo |
| Login de uma conta (Globo etc., 0.3.42) | `sudo -u lupa $LR sessao abrir <conta>` — ver abaixo |
| Ver se a conta tem sessão aberta | `sudo -u lupa $LR sessao estado <conta>` |

**Login de uma conta** (0.3.42; canal `navegador` com conta, como a Globo DF). Primeiro login, e
quando a Lupa avisar `sessao_expirada`:

1. Na Lupa, abra a conta do gravador e clique em "Mostrar senha".
2. No gravador: `sudo -u lupa $LR sessao abrir <conta>` (a conta é o identificador dela na Lupa). A
   aba abre na página do ao vivo do canal dessa conta (ou `--url`). Deixe o terminal aberto.
3. No seu PC, noutro terminal: `ssh -L 9222:127.0.0.1:9222 <usuário>@<gravador>`.
4. No Chrome do PC: `chrome://inspect` → **Configure…** → `localhost:9222`. Em "Remote Target",
   clique em **inspect** e faça o login na tela que aparece (captcha incluído).
5. Feche com Ctrl+C no gravador (ou `sessao fechar <conta>`; fecha sozinho em 15 min). A renovação
   seguinte já usa o login; teste com `$LR probe --navegador "<página>" --conta <conta>`.

Use o login da própria plataforma (e-mail e senha da Conta Globo). **"Entrar com Google" não funciona**:
o Google recusa navegador controlado remotamente ("This browser or app may not be secure"). Conta
criada pelo Google não tem senha da Globo: crie uma em "Esqueci minha senha" e atualize na Lupa.

Enquanto a sessão está aberta, as renovações dessa conta esperam e o canal segue com o link atual.
A depuração só escuta em 127.0.0.1: sem o túnel SSH, nada fica exposto. O perfil
(`/var/lib/lupa-recorder/sessoes/<conta>/`) guarda o login: nunca copie nem mande em diagnóstico.

**Assistir ao vivo no VLC** (link de 24 h; rode na pasta do código):

```bash
echo "http://$(tailscale ip -4):8383$(sudo python3 packaging/sign-url.py live <canal>)"
```

Ao ligar, o programa também escreve no log os links de cada canal:
`sudo journalctl -u lupa-recorder | grep 'ao vivo  ('`

**Testar a rota só de áudio** (na pasta do código; `<hhmmss>` é o início de um bloco do dia, como aparece no `status`):

```bash
C=<canal>; D=$(date +%F)
curl -s -o /tmp/bloco.mka -w '%{http_code} %{size_download} bytes\n' \
  "http://127.0.0.1:8383/v1/audio/$C/$D/<hhmmss>.mka?$(sudo python3 packaging/sign-url.py scope $C $D)"
rm /tmp/bloco.mka
```

**Certo:** `200` e poucos MB (um bloco de TV inteiro tem ~40 MB). `404 rota desconhecida` = versão anterior à 0.3.30.
Na `transcricao-02`, `sudo journalctl -u lupa-aovivo --since "-1 h" | grep -E "rota|áudio do gravador"` sem nada
quer dizer que todos os gravadores estão mandando só o áudio.

### O que o `doctor` confere

| Checagem | Vira ❌ quando |
|---|---|
| ffmpeg e ffprobe | não estão instalados |
| yt-dlp e deno | faltam e há canal do YouTube (yt-dlp com mais de 60 dias: ⚠️) |
| Navegador (0.3.34) | há canal `navegador` e o Chromium não abre (sem canal, só ⚠️) |
| Relógio | está mais de 2 s errado |
| Configuração | há erro nos arquivos |
| Discos | não existem, não aceitam escrita ou têm menos de 1 GB livre |
| Placas HDMI | desconectadas, ou dois canais na mesma placa |
| Porta, DNS e Tailscale | só avisam (⚠️) |

## 10. Espaço em disco e limpeza

A cada 5 min, a limpeza faz duas coisas.

**1. Apaga o que venceu**, mesmo com disco sobrando:

| `tier` | Guarda | Se faltar espaço |
|---|---|---|
| `critical` | 7 dias | é o último a ser apagado |
| `standard` | 5 dias | o segundo |
| `background` | 2 dias | o primeiro |

Blocos incompletos (`partial`) seguem o mesmo prazo. Canal que saiu da configuração guarda 7 dias.

**2. Se o disco da gravação passar de 85%**, apaga até voltar a 70%, do mais antigo para o mais novo.
Os canais removidos saem primeiro.

**3. Limpa o resto** (desde a 0.3.7):

| O quê | Quando sai |
|---|---|
| Miniaturas | Junto com o último bloco do dia |
| Quarentena vazia | Na hora |
| Quarentena com conteúdo | Com 7 dias |
| Eventos do catálogo | Com 30 dias |

`.part` e `.remux` com mais de 1 dia não são apagados: o `doctor` avisa.

Blocos usados por um clipe em corte ficam protegidos. **Não apague blocos à mão.**

| Canal | GB por dia | 5 dias |
|---|---|---|
| Rádio | 1,4 | 7 GB |
| TV 480p/576p | cerca de 16 | 80 GB |
| TV 720p | cerca de 32 | 160 GB |
| Placa HDMI (`x264-720p`) | cerca de 24 | 120 GB |

## 11. Corte de clipes

1. Pega o pedido na Lupa e acha os blocos do trecho.
2. Se o fim ainda está sendo gravado, espera o bloco fechar (até 6 min).
3. Corta **sem recomprimir**: TV em MP4 com capa; rádio em M4A ou MP3.
4. Envia para o disco da VM1 ou para o R2, conforme a Lupa.
5. Avisa a Lupa. Se falhar, o motivo aparece no Estúdio.

- **Precisão:** o som começa no ponto marcado. A imagem começa no quadro-chave seguinte (até 2 s na placa).
- **Buraco na gravação** de mais de 10 s: o pedido é recusado.

## 12. Capacidade

Medido no servidor de casa (i9-11900F, 16 GB). **Em outra máquina, meça com `bench`.**

| Medida | Resultado |
|---|---|
| 7 canais de internet juntos | carga de 0,46 (quase nada) |
| 1 placa HDMI em 720p | cerca de 1,45 núcleo |
| 10 placas HDMI | cerca de 15 núcleos: exige placa de vídeo que recomprima (GRV-09) |
| HD da gravação | 150 MB/s, muito acima do necessário |

Todos os números: [`bench.md`](bench.md).

## 13. Quando algo dá errado

| Sintoma | Causa provável | O que fazer |
|---|---|---|
| Não liga: `relógio fora de sincronia` | relógio errado | `chronyc tracking`; esperar acertar |
| Não liga: `nenhuma fonte cadastrada` | `channels.yaml` vazio | cadastrar um canal |
| Não liga: `data_root ... não existe` | HD não montado | `sudo mount -a`; conferir o `/etc/fstab` |
| Canal reinicia sem parar | link caiu ou mudou | `probe`; trocar o link |
| Conferir se o link renovou (0.3.33) | — | `journalctl -u lupa-recorder | grep -E 'link novo testado|renovacao'` |
| Evento `renovacao_falhou` no journal (0.3.32) | o link novo do YouTube ou do `http_refresh` não respondeu; o canal **segue gravando com o link atual** | Se repetir, `probe` no link do canal; o heartbeat mostra as falhas seguidas e o último erro |
| Canal `navegador`: `sessão expirada` (0.3.34) | o site pediu login de novo | refazer o login da conta no gravador (login remoto, E5 do plano) |
| Canal `navegador`: `nenhum m3u8 apareceu` | o player não tocou sem um clique, ou o link tem outra cara | `probe --navegador` com `--clique` ou `--padrao` |
| `doctor`: navegador ❌ | o Chromium não abre (biblioteca faltando, travas do serviço) | ver `/tmp/lupa-recorder-chromium.log` da instalação; reinstalar a release |
| Evento `plano_b_trocou` (0.3.35) | a rádio mudou de servidor e o gravador achou o link novo na página | ouvir o canal; se for o áudio errado, **Voltar ao link anterior** na tela do canal |
| Evento `plano_b_falhou` | a página não deu um link que sirva (anúncio, mesmo link, página fora) | o gravador tenta o link antigo e procura de novo em 1 h; trocar o link à mão |
| Evento `plano_b_esgotado` | já houve 3 trocas em 24 h | conferir a rádio e a página; algo está errado |
| TV do YouTube parou | live trocou de endereço, ou yt-dlp velho | usar `/@canal/live`; atualizar |
| YouTube: "live event will begin" | a live não começou | esperado |
| YouTube: "Sign in to confirm you're not a bot" (24/12) | o YouTube barrou o endereço da máquina (visto no IPv6; o IPv4 passou) | preferir IPv4 na máquina: `echo 'precedence ::ffff:0:0/96  100' \| sudo tee -a /etc/gai.conf` e reiniciar o serviço (o `bootstrap.sh` já faz nas novas). Só no yt-dlp não serve: o link fica preso ao endereço, e o ffmpeg por IPv6 leva 403 |
| `placa ... não existe` | solta ou em outra porta USB | recolocar; conferir `ls /dev/v4l/by-path/` |
| Placa ocupada | outro programa usando | a placa só abre para um por vez |
| "Sem contato" na Lupa | sem internet, desligada ou chave errada | `doctor`; conferir `[lupa]` |
| "Lupa · erro" | configuração recusada | ler a mensagem e corrigir o canal |
| Tela preta no Estúdio | rota `/rec/` ausente, ou Tailscale caída | `tailscale status`; conferir a rota na VM1 |
| Erro 403 no vídeo | segredo diferente ou relógio errado | comparar o segredo com o da Lupa |
| Erro 409 no vídeo | não há gravação naquele dia | esperado |
| Clipe "Falhou" | buraco, ou bloco já apagado | o motivo está no Estúdio |
| Disco enchendo | canais demais para o HD | baixar o `tier`, tirar canal ou trocar o HD |
| `Permission denied (publickey)` | `git` com `sudo`, ou chave apagada | rodar sem `sudo`; conferir a deploy key |

Ver só os problemas de hoje: `sudo journalctl -u lupa-recorder --since today -p warning`

Essa lista traz só o que o systemd marcou como aviso. Se vier vazia, procure no log inteiro:
`sudo journalctl -u lupa-recorder --since today | grep -E "WARNING|ERROR"`

## 14. Segurança

| Chave | Para quê | Onde fica |
|---|---|---|
| `hmac_secret` | assinar os endereços de vídeo | `agent.toml` e Lupa |
| `recorder_key` | falar com a Lupa | `agent.toml` |
| `lupa_recorder` | baixar o código | `~/.ssh/` |

- Nunca coloque chave em commit, chat ou print. O `agent.toml` fica com permissão 600.
- O vídeo só escuta em `127.0.0.1` e na Tailscale, nunca na internet aberta.
- Quase toda rota exige endereço assinado, com validade (as exceções estão na seção 15).
- **Trocar a chave da Lupa:** Gravadores → **Nova chave**, colar no `agent.toml` e reiniciar.
- **Trocar o segredo do vídeo:** mudar no `agent.toml` e na Lupa, e reiniciar. Os links antigos param.

## 15. API

### Da máquina para a Lupa

Base: `[lupa].url` + `/api/recorders/me`. Cabeçalho: `X-Recorder-Key`.

| Rota | Uso |
|---|---|
| `POST /heartbeat` | versões, discos, relógio e situação de cada canal; desde a 0.3.8, também processador, memória, espaço, resultado do `doctor` e problemas de cada canal (sem nenhum link); desde a 0.3.9, o último aviso do ffmpeg e os defeitos no conteúdo (mudo, preto, parado) |
| `GET /config?desde=<n>` | configuração nova, ou 204 |
| `GET /clip-jobs/next` | próximo corte, ou 204 |
| `POST /clip-jobs/...` | endereços de envio, resultado ou falha |
| `POST /clip-jobs/<id>/renovar` | a cada minuto durante o corte: "ainda estou nele" (0.3.14) |

### Servidor de vídeo (`:8383`)

| Rota | O que entrega | Assinatura |
|---|---|---|
| `GET /v1/health` | saúde | não |
| `GET /v1/player` | página de player (o vídeo dentro dela exige) | não |
| `GET /v1/status` | discos e blocos | caminho |
| `GET /v1/play/<canal>/<dia>.m3u8` | o dia, em pedaços de cerca de 6 s | canal e dia |
| `GET /v1/seg/<canal>/<dia>/<hhmmss>.ts` | um bloco | canal e dia |
| `GET /v1/audio/<canal>/<dia>/<hhmmss>.mka` | só o áudio do bloco, sem recodificar, em MPEG-TS (transcrição ao vivo; 0.3.30, formato 0.3.39) | canal e dia |
| `GET /v1/day/<canal>/<dia>.json` | trechos gravados e buracos | canal e dia |
| `GET /v1/thumbs/<canal>/...` | miniaturas | canal e dia |
| `GET /v1/live/<canal>/index.m3u8` | ao vivo (6 a 10 s de atraso) | canal |
| `POST /v1/probe` | testa um link | caminho |

## 16. O código

| Pasta ou arquivo (`src/lupa_recorder/`) | O que faz |
|---|---|
| `cli.py` | os comandos |
| `config.py` | regras do `agent.toml` e do `channels.yaml` |
| `capture/supervisor.py` | vigia **um** canal |
| `capture/gerente.py` | liga, desliga e troca um canal sem mexer nos outros |
| `capture/strategies/` | comando do ffmpeg de cada origem |
| `capture/fatias.py` | pedaços de 6 s |
| `catalog/` | catálogo e recuperação |
| `retention/gc.py` | limpeza |
| `thumbs/` | miniaturas |
| `http/` | servidor de vídeo e assinatura |
| `resolve/` | como obter o link |
| `sync/` | conversa com a Lupa e corte |
| `health/`, `probe.py`, `bench.py`, `ferramentas.py` | checagens e medições |

`src/lupa_leitor/` é o leitor. `packaging/` tem os instaladores e serviços.

Cuidados ao mexer:

- Mudou regra de canal em `config.py`? **Mude também na Lupa** (`apps/recorders/forms.py`).
- Mudou `catalog/`, `http/` ou `sync/`? O leitor usa o mesmo código: rode `tests/leitor`.
- No corte, o começo vai no `inpoint`, **nunca** em `-ss`: com `-ss` o clipe leva o bloco inteiro.
- A placa HDMI precisa de `format=yuv420p`: sem isso, o navegador não toca.

Mais detalhes em [`CLAUDE.md`](CLAUDE.md).

## 17. Desenvolver

Tudo pelo [uv](https://docs.astral.sh/uv/), com versão exata do Python (3.11.18) e das bibliotecas:

```bash
uv sync
uv run ruff check .
uv run pytest
uv run lupa-recorder doctor --sem-rede
```

Os testes usam um ffmpeg falso. **Captura de verdade precisa ser testada numa máquina gravadora.**

- **Trocar uma biblioteca:** `uv add 'pacote==X.Y'`, rodar os testes e commitar o `pyproject.toml` com
  o `uv.lock`.
- **yt-dlp** envelhece rápido, porque o YouTube muda. O `doctor` avisa aos 60 dias.
- **Lançar versão:** mudar o número em `pyproject.toml` e em `src/lupa_recorder/__init__.py`, rodar
  `uv lock`, abrir PR e esperar o CI (Linux e, para o leitor, Windows). Depois, a seção 6.

## 18. Limites conhecidos

- `POST /v1/clip`, `POST /v1/scan` e os comandos de DVB existem, mas não funcionam. O corte usado é o
  da seção 11.

## 19. Histórico

| Versão | O que trouxe | PR |
|---|---|---|
| 0.3.48 | **Falso "imagem parada"** e **"rodando desde"**. A análise de imagem decodifica só os quadros-chave; com um a cada 10 s (Band pelo site), o `freezedetect` de 10 s via todo intervalo como congelado e o canal ficava "com defeito" o tempo todo. A janela agora é 2,5 vezes o intervalo entre quadros-chave do bloco (contado nos pacotes, sem decodificar), no mínimo 10 s. No heartbeat, cada canal manda desde quando grava sem cair (`problemas.rodando_desde`; o reinício planejado não zera), para a Lupa separar "caiu agora" de "caiu de manhã e voltou" |
| 0.3.47 | **Canal que parava para sempre depois de 17 h falhando**: na tentativa 1025 a conta da espera (`2**1024`) estourava o float, o `OverflowError` saía fora do try do ciclo e a tarefa do canal morria sem log; só reiniciar o serviço trazia o canal de volta. O expoente agora tem teto, e o laço do canal (`run_forever`) transforma qualquer erro fora do ciclo em `erro_inesperado` e volta em 60 s. Achado em 24/12: SBT DF e Record News parados desde 03:49, com o YouTube barrando o IPv6 do gravador desde 23/12 02:00. `bootstrap.sh` passa a preferir IPv4 (`/etc/gai.conf`) |
| 0.3.46 | **Anúncio antes do ao vivo (Globo)**: no resolvedor `navegador`, se o player pediu vídeo ou áudio (o anúncio `.mp4`) e o m3u8 não veio nos 45 s, espera mais 60 s, uma vez só (`ESPERA_ANUNCIO_S`). Canal parado cuja página não deu o link tenta de novo em 15 s na 1ª falha, depois segue a escada 60/120/300/600 s (`ESPERA_CURTA_NAVEGADOR_S`); sessão expirada continua começando em 60 s. Medido em 22/12: a Globo DF perdia 1–3 min a cada queda |
| 0.3.45 | **Qualidade do canal HLS**: com `quality_profile` (ex.: `720p`), o gravador lê a playlist principal e grava a maior variante até essa altura (`-map 0:p:N:v:0`; o ffmpeg só baixa essa). Sem o campo, a primeira variante, como antes. A Globo DF lista a de 360p primeiro e gravava em 360p | — |
| 0.3.44 | Renovação de canal **com conta** no mesmo navegador do login remoto (Chromium completo, sem marcas de automação, pt-BR): com a Globo logada, o *headless shell* não via nenhum m3u8. Canal sem conta segue no shell. O erro "nenhum m3u8" diz o que o player pediu (extensão e servidor, ex.: `.mpd`), nunca o link | — |
| 0.3.43 | Login remoto com o **Chromium completo** (sem tela, modo novo) em vez do *headless shell*, sem as marcas de automação (`navigator.webdriver`), em português e no fuso de Brasília: o reCAPTCHA da Conta Globo pedia o desafio sem parar e não chegava à senha. A release passa a instalar o Chromium completo também (~360 MB). Estado da sessão gravado antes de o navegador abrir | — |
| 0.3.42 | Login remoto (E5): `sessao abrir|fechar|estado <conta>` abre o perfil da conta num Chromium sem tela com depuração remota só em 127.0.0.1; pelo túnel SSH e o `chrome://inspect` do PC, a pessoa faz o login à mão. Fecha sozinho em 15 min. Enquanto está aberto, as renovações da conta esperam (trava `flock` por conta, erro `sessao_aberta`) e o canal segue gravando com o link atual | — |
| 0.3.41 | Troca planejada do link (YouTube a cada 3 h, renovação): o 2º pedido de parada ao ffmpeg antigo sai em 1 s, não em 5 s. O buraco medido no campo era de 3 a 12 s por troca, 5 s deles esperando esse pedido. A parada comum (serviço, watchdog) continua com 5 s | — |
| 0.3.40 | Resolvedor `navegador`: o Chromium sem tela se apresenta como um Chrome comum (`User-Agent` sem `HeadlessChrome`). O Cloudflare da Band barrava o `HeadlessChrome` com a página "Just a moment...", e nenhum m3u8 aparecia | — |
| 0.3.39 | Rota `/v1/audio`: o som sai em MPEG-TS, não mais em Matroska, que recusava o AAC do `.ts` ("Error parsing AAC extradata") — falhava em toda TV e rádio em AAC desde a 0.3.30, e a transcrição ao vivo baixava o bloco inteiro (~40 MB). O nome `.mka` da rota ficou. Teste com o ffmpeg de verdade, e ffmpeg no CI | — |
| 0.3.38 | YouTube: vídeo e áudio de **uma** chamada ao yt-dlp e da mesma versão da live. O YouTube serve cada live em duas versões de lista, com o mesmo conteúdo e números de pedaço 7–8 abaixo numa delas, e cada chamada pega uma ao acaso; com vídeo e áudio de chamadas separadas, o `-copyts` da 0.3.37 alinhava marcas de versões diferentes e o som gravava ~35 s fora. O resolvedor confere que as duas listas terminam no mesmo pedaço e pede de novo se não (até 4 vezes; depois, erro e nova tentativa mais tarde) | — |
| 0.3.37 | YouTube (e Dailymotion) com som e imagem sincronizados: `-copyts` nas duas entradas, `-max_interleave_delta 0` e fila de 4096 pacotes no áudio. O vídeo e o áudio vêm em listas HLS separadas, cada uma com a sua ponta ao vivo (no SBT, até 35 s de diferença), e o ffmpeg zerava o relógio de cada uma: o som saía adiantado. O primeiro bloco depois de cada partida guarda as marcas de tempo da emissora (os seguintes começam em ~1,4 s), e o áudio dele começa quando a lista de áudio começou | — |
| 0.3.36 | Cliques por seletor CSS (`css:#play`) e dentro de quadros (iframe): o player de muita rádio vem num quadro da empresa de streaming, com o botão só de ícone e sem tocar sozinho (Monte Roraima). `cliques` e `padrao_link` valem também no plano B da rádio de link fixo | — |
| 0.3.35 | Plano B da rádio que muda de servidor: canal de link fixo com `pagina_url`, 3 erros de endereço seguidos fazem o gravador achar o link novo na página (navegador), conferir que é a rádio ao vivo, gravar com ele e avisar a Lupa (`POST /api/recorders/me/fontes/<slug>/link`), que guarda o link anterior. Sem reinício a mais quando a config nova chega. Eventos `plano_b_*`. E4b do plano de renovação de link | — |
| 0.3.34 | Resolvedor `navegador`: abre a página do player num Chromium sem tela e pega o link no tráfego de rede, com os cabeçalhos do pedido; perfil por conta (`sessoes/<conta>/`), um navegador por vez, cliques opcionais, `sessão expirada` quando a página pede senha. Validade lida do link (`exp`, `Expires`, `hdnts`, JWT) renova 30 min antes de vencer (vale também para `http_refresh`). Falha ao abrir a página espera 1, 2, 5 e 10 min. `probe --navegador`; checagem no `doctor`; Chromium instalado pela release. E4 do plano de renovação de link | — |
| 0.3.33 | A troca de link que deu certo também vai para o journal (`link novo testado; trocando o ffmpeg`, evento `link_renovado`); antes só a falha aparecia | — |
| 0.3.32 | Troca segura do link renovável (YouTube, `http_refresh`): no reinício planejado, o link novo é buscado e **testado com o ffmpeg antigo ainda gravando**; só se responder o ffmpeg troca. Se falhar, o antigo segue e a busca volta em 1, 2, 5 e depois a cada 10 min (evento `renovacao_falhou`). Cabeçalhos do link (`User-Agent`, `Referer`, outros) chegam ao ffmpeg nas origens `hls` e `http`. Situação do link no heartbeat (`link`: renovado em, próxima, falhas, último erro, sem o link). E3 do plano de renovação de link | — |
| 0.3.31 | YouTube só ao vivo: o resolvedor pede o `live_status` junto com o link e recusa vídeo gravado, live agendada ou encerrada, com o motivo no erro (antes gravava o vídeo em laço, sem erro). E1 do plano de renovação de link | — |
| 0.3.30 | Rota `/v1/audio/...mka`: só o áudio do bloco, copiado sem recodificar (a transcrição ao vivo baixava o vídeo inteiro, ~40 MB por bloco de TV). Leitor 0.1.16 no mesmo PR | #53 |
| 0.3.29 | Relógio "não sincronizado" é falha no `doctor` e "—" no heartbeat (antes, o chrony sem servidor mostrava offset 0 e passava como sincronizado) | #51 |
| 0.3.28 | `doctor` avisa se o ffmpeg sair da linha 5.1 (Debian 12); `bootstrap.sh` instala o Tailscale 1.104.7 fixo, do repositório oficial | #50 |
| 0.3.27 | Link renovável (`http_refresh`) é buscado de novo a cada `refresh_interval_seconds`, com reinício planejado como o do YouTube (antes, só quando o canal caía) | #48 |
| 0.3.26 | Nome de canal só sem acento (a-z, 0-9, hífen), a mesma regra das rotas do servidor local e da tela Gravadores | #47 |
| 0.3.25 | Todo ffmpeg/ffprobe é achado pelo `localizar()` (captura, miniaturas, teste de fonte, saúde), como o corte e o doctor | #46 |
| 0.3.24 | Registros de blocos já apagados saem do catálogo depois de 30 dias (antes, ficavam para sempre) | #45 |
| 0.3.23 | A opção "Miniaturas" desligada passa a valer (antes, toda TV gerava); TV criada com o gravador ligado não é mais indexada como rádio | #44 |
| 0.3.22 | Miniaturas: a hora só vira sprite 10 min depois de acabar (antes saía sem os últimos minutos), e a hora 23 de ontem também fecha | #43 |
| 0.3.21 | Clipe com quadro de som estragado na gravação não falha mais: o corte é refeito recodificando só o som. Erro de clipe no Estúdio em frase simples (o que houve e o que fazer); a saída do ffmpeg fica só no log | #40 |
| 0.3.20 | Links fora do log: o `run` não imprime mais link assinado por canal (use `packaging/sign-url.py`), e a instalação mostra só o estado do serviço; servidor local fecha conexão parada há 60 s | #38 |
| 0.3.19 | Página de teste do player: `hls.js` em versão exata com conferência do arquivo; só toca a playlist da própria máquina | #37 |
| 0.3.18 | Pastas de corte que sobraram de uma queda são apagadas na partida | #34 |
| 0.3.17 | Corte com acento ou apóstrofo no caminho (`D'Ávila`) não quebra mais, inclusive no Windows | #33 |
| 0.3.16 | Avisos à Lupa no fim do corte ("pronto" ou "falhou") não travam mais os outros pedidos; Lupa fora do ar nesse momento não quebra o corte | #32 |
| 0.3.15 | Fila de cortes: um pedido esperando o bloco fechar não segura os outros (até 6 juntos); rádio do Leitor espera até 24 min | #31 |
| 0.3.14 | Corte longo não volta para a fila: o gravador renova o prazo a cada minuto | #29 |
| 0.3.13 | Limite do disco do sistema passa a valer: apaga as miniaturas mais antigas | #28 |
| 0.3.12 | Configuração nunca trava o gravador: liga sem canais, canal errado não derruba os outros, `channels.yaml` sempre presente | #27 |
| 0.3.11 | Canal de HLS não é mais forçado a parar: um 2º pedido de parada antes de forçar | #26 |
| 0.3.10 | O gravador para em ~2 s (levava de 11 a 40 s; o serviço só espera 30 s) | #25 |
| 0.3.9 | Defeitos no conteúdo (sem som, imagem preta ou parada) e avisos do ffmpeg na Lupa | #24 |
| 0.3.8 | Heartbeat leva a saúde do gravador para a tela Gravadores da Lupa | #23 |
| 0.3.7 | Limpeza de `partial`, miniaturas, quarentena, eventos e canais removidos; `doctor` avisa sobras | #22 |
| 0.3.6 | Reinício não perde mais o fim do bloco (`KillMode=mixed` + gravação imediata). **Exige copiar o arquivo do serviço** | #21 |
| 0.3.5 | `consertar-catalogo`: mede de novo os blocos com registro errado | #20 |
| 0.3.4 | Clipe de TV: som e imagem começam juntos, sem recomprimir | #19 |
| 0.3.3 | O bloco ainda aberto não entra mais no catálogo antes da hora | #18 |
| 0.3.2 | Placa HDMI: som e imagem no mesmo relógio (o som saía adiantado) | #17 |
| 0.3.1 | Recuperação nunca apaga gravação (o que falha fica guardado, em `.quarentena` se o ffmpeg recusar) e não trava os outros canais; ffmpeg sempre encerrado | #16 |
| 0.3.0 | Configuração dos canais pela Lupa, trocando só o canal alterado | #7 |
| 0.2.5 | Clipe no tamanho certo | #6 |
| 0.2.4 | Corte e envio de clipes | #5 |
| 0.2.3 | Dia em pedaços de 6 s: o Estúdio toca mais rápido | #4 |
| 0.2.2 | Heartbeat para a Lupa | #3 |
| 0.2.1 | Placa HDMI, ao vivo e resumo do dia | #2 |
| 0.2.0 | YouTube com deno, versões exatas e log que sobrevive ao reinício | #1 |

O primeiro teste longo durou 44 dias (31/08 a 14/10/2026), com 99,8% de disponibilidade.
Histórico do leitor: [`docs/leitor.md`](docs/leitor.md).

---

Software proprietário da Lupa. Todos os direitos reservados.
