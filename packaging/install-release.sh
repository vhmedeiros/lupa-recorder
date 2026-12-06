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

# Python gerenciado pelo uv, num lugar legível pelo usuário do serviço (não em /root).
export UV_PYTHON_INSTALL_DIR="$OPT/python"
export UV_PYTHON_PREFERENCE=only-managed
export UV_PROJECT_ENVIRONMENT="$DESTINO"
export UV_CACHE_DIR="/var/cache/lupa-recorder-uv"

echo "== Instalando lupa-recorder $VERSAO em $DESTINO =="
mkdir -p "$OPT/releases"

if [ -d "$DESTINO" ]; then
  echo "  release $VERSAO já existe — recriando o venv."
  rm -rf "$DESTINO"
fi

(cd "$REPO" && "$UV" python install && "$UV" sync --frozen --no-dev --no-editable)

INSTALADA="$("$DESTINO/bin/lupa-recorder" --version | awk '{print $2}')"
echo "  versão instalada: $INSTALADA"
if [ "$INSTALADA" != "$VERSAO" ]; then
  echo "⚠️  a versão instalada ($INSTALADA) não bate com o argumento ($VERSAO)." >&2
  echo "    Symlink NÃO trocado. Confira o pacote." >&2
  exit 1
fi

# troca atômica do symlink (ln -sfn não deixa janela sem alvo)
ln -sfn "releases/$VERSAO" "$OPT/current"
echo "  $OPT/current -> releases/$VERSAO"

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
