#!/bin/bash
# install-release.sh — instala uma versão do lupa-recorder num layout versionado e
# troca o symlink `current` que o systemd aponta (sub-etapa 1.8).
#
#   /opt/lupa-recorder/releases/0.1.0/     <- venv com o pacote instalado
#   /opt/lupa-recorder/current -> releases/0.1.0
#
# Layout versionado desde já, mesmo sem auto-update — é o que evita retrofit doloroso
# na Fase 2.9. O auto-update da Fase 2.9 vai ser este script + um `pull` assinado.
#
# Instalação via uv (regra do projeto, 01/12/2026): `uv sync --frozen` instala exatamente o
# `uv.lock` — dependências transitivas, yt-dlp e deno inclusive — com o Python fixado em
# `.python-version`, baixado pelo uv pra $OPT/python (o Python do Debian não entra).
# `--frozen` recusa instalar se o lock não bater com o pyproject.toml.
#
# Uso:
#   sudo ./install-release.sh <versão> <diretório-do-repo> [--restart]
#
#   <diretório-do-repo>  checkout do lupa-recorder com pyproject.toml + uv.lock + .python-version
#                        ("." pra usar o cwd).
set -euo pipefail

OPT="/opt/lupa-recorder"
UV="${UV:-/usr/local/bin/uv}"

if [ "$(id -u)" -ne 0 ]; then
  echo "Precisa rodar como root (sudo)." >&2
  exit 1
fi
if [ "$#" -lt 2 ]; then
  echo "Uso: sudo $0 <versão> <diretório-do-repo> [--restart]" >&2
  exit 2
fi

VERSAO="$1"
REPO="$(cd "$2" && pwd)"
RESTART="${3:-}"
DESTINO="$OPT/releases/$VERSAO"

if [ ! -x "$UV" ]; then
  echo "uv não encontrado em $UV — rode o bootstrap.sh primeiro." >&2
  exit 1
fi
for f in pyproject.toml uv.lock .python-version; do
  if [ ! -f "$REPO/$f" ]; then
    echo "$REPO/$f não existe — passe o diretório do repo lupa-recorder." >&2
    exit 1
  fi
done

# O próprio script (22/12/2026). O bootstrap copia este arquivo para /usr/local/sbin uma vez, e o
# `git pull` não atualiza a cópia: a 0.3.35 instalou com o script velho, sem o Chromium. Se o do
# repo for outro, ele substitui a cópia instalada e roda no lugar deste, com os mesmos argumentos.
# LUPA_INSTALL_SCRIPT_ATUAL evita voltar aqui de novo (um laço, se a cópia não puder ser trocada).
SCRIPT_REPO="$REPO/packaging/install-release.sh"
SCRIPT_ESTE="$(readlink -f "$0")"
if [ -z "${LUPA_INSTALL_SCRIPT_ATUAL:-}" ] && [ -f "$SCRIPT_REPO" ] \
    && [ "$(readlink -f "$SCRIPT_REPO")" != "$SCRIPT_ESTE" ] && ! cmp -s "$SCRIPT_REPO" "$SCRIPT_ESTE"; then
  echo "== Este script mudou no repo: usando a versão nova =="
  if [ "$SCRIPT_ESTE" = "/usr/local/sbin/lupa-recorder-install-release" ]; then
    install -m 0755 "$SCRIPT_REPO" "$SCRIPT_ESTE"
    echo "  $SCRIPT_ESTE atualizado"
  fi
  LUPA_INSTALL_SCRIPT_ATUAL=1 exec bash "$SCRIPT_REPO" "$VERSAO" "$REPO" ${RESTART:+"$RESTART"}
fi

# Python gerenciado pelo uv, num lugar legível pelo usuário do serviço (não em /root).
# A versão em uso nunca é apagada (06/12/2026). Antes, reinstalar o número que estava rodando
# apagava a pasta debaixo do serviço: o gravador perdia os próprios arquivos até reiniciar, e se
# a instalação falhasse no meio, o `current` ficava apontando para uma pasta vazia. Agora a
# reinstalação vai para uma pasta nova (`<versão>-<data>`); a antiga fica, e o `current` só
# troca quando a nova está pronta e conferida. Um venv não pode ser movido depois de criado
# (os caminhos ficam gravados dentro dele), por isso a pasta nova já nasce com o nome final.
# "Em uso" = a pasta do `current` E a pasta em que o serviço está rodando de fato (depois de uma
# instalação sem --restart, o processo ainda roda na anterior). O 1º argumento do processo é o
# python da release: /opt/lupa-recorder/releases/<pasta>/bin/python.
EM_USO="$(readlink -f "$OPT/current" 2>/dev/null || true)"
PID="$(systemctl show -p MainPID --value lupa-recorder 2>/dev/null || echo 0)"
RODANDO=""
if [ -n "$PID" ] && [ "$PID" != 0 ] && [ -r "/proc/$PID/cmdline" ]; then
  RODANDO="$(dirname "$(dirname "$(tr '\0' '\n' < "/proc/$PID/cmdline" | head -1)")")"
fi
ALVO="$(readlink -f "$DESTINO" 2>/dev/null || true)"
if [ -d "$DESTINO" ] && { [ "$ALVO" = "$EM_USO" ] || [ "$ALVO" = "$RODANDO" ]; }; then
  DESTINO="$OPT/releases/$VERSAO-$(date +%Y%m%d-%H%M%S)"
  echo "  a release $VERSAO está em uso — instalo ao lado, em $DESTINO, sem apagar a atual."
fi

export UV_PYTHON_INSTALL_DIR="$OPT/python"
export UV_PYTHON_PREFERENCE=only-managed
export UV_PROJECT_ENVIRONMENT="$DESTINO"
export UV_CACHE_DIR="/var/cache/lupa-recorder-uv"

echo "== Instalando lupa-recorder $VERSAO em $DESTINO =="
mkdir -p "$OPT/releases"

if [ -d "$DESTINO" ]; then
  echo "  release $VERSAO já existe (não está em uso) — recriando o venv."
  rm -rf "$DESTINO"
fi

(cd "$REPO" && "$UV" python install && "$UV" sync --frozen --no-dev --no-editable)

# 0.3.34 (E4): Chromium do `url_resolver=navegador`, na versão que o Playwright do uv.lock pede, e as
# bibliotecas do sistema que ele usa (apt). Fica em $OPT/navegador, fora da release: as versões
# convivem em pastas próprias. Falhar aqui não impede a instalação: só os canais navegador param
# (o `doctor` acusa).
# 0.3.43: o Chromium completo também (não só o `--only-shell`): o login remoto (`sessao abrir`) usa o
# completo, que o reCAPTCHA da Globo não trata como robô a cada clique. O resolvedor segue no shell.
echo "== Chromium (canais url_resolver=navegador) =="
mkdir -p "$OPT/navegador"
if PLAYWRIGHT_BROWSERS_PATH="$OPT/navegador" "$DESTINO/bin/playwright" install --with-deps chromium \
    > /tmp/lupa-recorder-chromium.log 2>&1; then
  echo "  ok ($(du -sh "$OPT/navegador" | cut -f1) em $OPT/navegador)"
else
  echo "⚠️  o Chromium não instalou (veja /tmp/lupa-recorder-chromium.log). Canais url_resolver=navegador não vão funcionar." >&2
fi
chmod -R a+rX "$OPT/navegador"
LUPA_USER_ID="$(stat -c %U /var/lib/lupa-recorder 2>/dev/null || echo lupa)"
install -d -m 0700 -o "$LUPA_USER_ID" -g "$LUPA_USER_ID" /var/lib/lupa-recorder/sessoes 2>/dev/null || true

INSTALADA="$("$DESTINO/bin/lupa-recorder" --version | awk '{print $2}')"
echo "  versão instalada: $INSTALADA"
if [ "$INSTALADA" != "$VERSAO" ]; then
  echo "⚠️  a versão instalada ($INSTALADA) não bate com o argumento ($VERSAO)." >&2
  echo "    Symlink NÃO trocado. Confira o pacote." >&2
  exit 1
fi

# troca atômica do symlink (ln -sfn não deixa janela sem alvo)
ln -sfn "releases/$(basename "$DESTINO")" "$OPT/current"
echo "  $OPT/current -> releases/$(basename "$DESTINO")"

# Unidades do systemd e travas (22/12/2026): o bootstrap as copiou uma vez, e versões novas mudam
# o que elas precisam (0.3.34: PLAYWRIGHT_BROWSERS_PATH nas travas). A que existe e é diferente da
# do repo é trocada; a antiga fica ao lado, em `<arquivo>.anterior`.
# A que não existe não é criada: travas tiradas de propósito continuam fora.
atualizar_unidade() {
  local novo="$1" instalado="$2"
  if [ ! -f "$instalado" ]; then
    echo "  $instalado não existe: deixo como está"
  elif ! cmp -s "$novo" "$instalado"; then
    cp -p "$instalado" "$instalado.anterior"
    install -m 0644 "$novo" "$instalado"
    echo "  $instalado atualizado (o anterior ficou em $instalado.anterior)"
  fi
}
echo "== Unidades do systemd =="
for unit in lupa-recorder.service lupa-recorder-doctor.service lupa-recorder-doctor.timer; do
  atualizar_unidade "$REPO/packaging/$unit" "/etc/systemd/system/$unit"
done
atualizar_unidade "$REPO/packaging/lupa-recorder-travas.conf" /etc/systemd/system/lupa-recorder.service.d/travas.conf

systemctl daemon-reload || true

if [ "$RESTART" = "--restart" ]; then
  if systemctl is-active --quiet lupa-recorder; then
    echo "== Reiniciando o serviço =="
    systemctl restart lupa-recorder
    sleep 2
    # 0.3.20: só o estado. O `systemctl status` listava a linha de comando de cada ffmpeg, com o
    # link do canal (inclusive links assinados), e essa saída costuma ser copiada e colada.
    echo "  serviço: $(systemctl is-active lupa-recorder) desde $(systemctl show -p ActiveEnterTimestamp --value lupa-recorder)"
  else
    echo "  serviço não está ativo — nada a reiniciar (use: systemctl enable --now lupa-recorder)."
  fi
else
  echo "  serviço NÃO reiniciado (passe --restart pra reiniciar agora)."
fi

echo "== OK =="
