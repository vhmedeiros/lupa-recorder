# lupa-recorder

Gravador autônomo de TV/rádio da plataforma **Lupa**. Roda em máquinas espalhadas pelo Brasil,
grava canais de TV/rádio 24h/dia a partir de fontes de rede (HLS, HTTP progressivo, RTSP, YouTube —
DVB entra depois), gerencia os próprios discos, gera miniaturas e serve o acervo por HTTP local.
**Sem nenhuma dependência da Lupa (Django) em runtime** — grava dias a fio com a plataforma
offline; ela é só observadora/coordenadora.

Python 3.11+, sem Django, sem Postgres — repo deliberadamente separado da Lupa (roda em dezenas de
máquinas com ciclo de release próprio, precisa ser leve).

> ### 📚 Plano e roadmap completos vivem no monorepo da Lupa
>
> Este repo nasce a partir do planejamento em
> [`Lupa/docs/gravacao-tv-radio/`](https://github.com/vhmedeiros/Lupa/tree/main/docs/gravacao-tv-radio)
> — `PLANO-GRAVACAO-TV-RADIO.md` (o plano completo), `roadmap.md` (status por fase),
> `fase1-gravador-autonomo.md` (o checklist desta fase, sub-etapa por sub-etapa), `issues.md`
> (decisões e riscos em aberto) e `comandos.md` (cheatsheet de campo da Fase 0). Este README trata
> só de instalação e operação deste repo — não duplica o plano.

> ### 🗺️ Como tudo funciona hoje (gravador + Estúdio + tela Gravadores)
>
> [`Lupa/docs/gravacao-tv-radio/sistema-hoje.md`](https://github.com/vhmedeiros/Lupa/blob/main/docs/gravacao-tv-radio/sistema-hoje.md)
> — arquitetura, fluxo ponta a ponta, roteiros de operação, diagnóstico e histórico de versões.
> O mapa dos módulos deste repo está no [`CLAUDE.md`](CLAUDE.md).
>
> ### 🪟 Lupa Leitor (`lupa-leitor`) — produto próprio neste repo
>
> Para os gravadores **Windows** do sistema legado SMI: **só lê** o que o legado grava e entrega à
> Lupa (Estúdio, clipes, heartbeat), sem alterar nada dele. **Em produção na BOV06 e na SPO08
> (0.1.4).** Ver [`docs/leitor.md`](docs/leitor.md).

## Status

🟡 Fase 1 em fechamento — **código de todas as sub-etapas de rede pronto** (0, 1.1, 1.2, 1.4, 1.5,
1.6, 1.7, 1.8). O servidor de casa gravou 44 dias seguidos (31/08 → 14/10/2026) com 99,8% de
disponibilidade — 72h (C12) e virada de meia-noite (C8) aprovados. A 0.2.0 corrige os achados
dessa rodada (YouTube com deno, uv + versões fixas, journal persistente, duração medida na
captura) e já roda no servidor de casa. A 0.2.1 (MVP de 20/12) traz a **placa de captura HDMI**
(`protocol=v4l2`, encode x264), o **ao vivo** por canal (`/v1/live/<fonte>/index.m3u8`, ~6–10 s de
atraso, abre no VLC), o resumo do dia (`/v1/day`) e URLs relativas (para o repasse da Lupa).
A 0.2.2 manda **heartbeat** à Lupa (seção `[lupa]` no `agent.toml`). A 0.2.3 entrega a
playlist do dia em **pedaços de ~6 s** (`#EXT-X-BYTERANGE` sobre o mesmo `.ts`, cortes em
quadro-chave indexados por `ffprobe`): o Estúdio começa a tocar e navega baixando ~1,5 MB por
vez, não o segmento de 4 min inteiro. A 0.2.4 **corta os clipes pedidos no Estúdio**: pega o
pedido na Lupa, corta com `-c copy` (MP4 na TV, M4A/MP3 no rádio), tira a capa e sobe direto
no R2 por URL pré-assinada (`sync/clipes.py`). A 0.2.5 corrige o **tamanho do clipe**: o
começo vai no `inpoint` da lista do concat (somado ao relógio do `.ts`), não em `-ss` — antes o
MP4 levava tudo desde o começo do segmento de 4 min (2min43s de TV pesava 104 MB, agora ~43 MB).
A **0.3.0** recebe a **configuração da Lupa** (tela Gravadores → "Gerenciar pela Lupa"):
`sync/config_remota.py` baixa `/api/recorders/me/config` a cada 30 s, valida com as mesmas
regras do `channels.yaml`, regrava o arquivo (o anterior vira `channels.yaml.anterior`) e o
`capture/gerente.py` aplica **só a diferença** — trocar o link de uma rádio reinicia só ela, os
outros canais seguem gravando. Config inválida não é aplicada (o erro aparece na Lupa). Sem a
gerência ligada, nada muda: o YAML local manda. DVB (1.3) adiado sem previsão (GRV-01). 318 testes.
Ver
[`fase1-gravador-autonomo.md`](https://github.com/vhmedeiros/Lupa/blob/main/docs/gravacao-tv-radio/fase1-gravador-autonomo.md)
pro checklist completo.

- `lupa-recorder run` — grava as fontes do `channels.yaml` **e** sobe o HTTP local
  (`http://127.0.0.1:8383/v1/` + IP da tailnet: playlist sintética, segmentos com Range,
  miniaturas). Recusa iniciar se o relógio estiver > 2s fora (`--ignorar-relogio` de escape).
- Ao vivo de um canal no VLC: `echo "http://<ip-tailnet>:8383$(sudo python3 packaging/sign-url.py live <fonte>)"`
  (o `run` também imprime o link de cada fonte no boot: `journalctl -u lupa-recorder | grep 'ao vivo'`).
- `lupa-recorder doctor` — checa as pré-condições da máquina (`--json`, `--sem-rede`); grava o
  resultado no catálogo (o timer systemd roda de 15 em 15 min).
- `lupa-recorder bench` — mede a capacidade da máquina → `{system_root}/bench.json`.
- `packaging/` — `bootstrap.sh` (prepara o Debian), `install-release.sh` (layout versionado +
  symlink `current`), unidades systemd. Ver
  [`requisitos-hardware.md`](https://github.com/vhmedeiros/Lupa/blob/main/docs/gravacao-tv-radio/requisitos-hardware.md).

## Setup de desenvolvimento

Tudo pelo [uv](https://docs.astral.sh/uv/) — sem `pip`/`venv` à mão. O Python (`.python-version`),
as dependências diretas (`==` no `pyproject.toml`) e as transitivas (`uv.lock`) têm versão exata.

```bash
uv sync                      # cria .venv com Python 3.11.18 + deps de dev, idêntico ao lock
uv run pytest
uv run ruff check .
uv run lupa-recorder doctor --sem-rede
```

Trocar a versão de algo é deliberado: `uv add 'pacote==X.Y'` (ou editar o pin e `uv lock`), rodar
a suíte, commitar `pyproject.toml` + `uv.lock` juntos. O **yt-dlp** envelhece rápido (o YouTube
muda e quebra versões antigas) — o `doctor` avisa quando passa de 60 dias; atualizar o pin, testar
numa máquina e publicar uma release. Na máquina de campo, `install-release.sh` instala com
`uv sync --frozen` (recusa lock desatualizado).

## `bench.md`

Números reais medidos em campo (hardware, rede, comportamento de cada tipo de fonte) — migrado da
Fase 0. Ver [`bench.md`](bench.md).
