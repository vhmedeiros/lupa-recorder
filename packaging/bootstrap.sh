#!/bin/bash
# bootstrap.sh — prepara uma máquina Debian 12 pra rodar o lupa-recorder.
#
# Idempotente: rodar de novo numa máquina já preparada não deve quebrar nada.
#
# Deliberadamente NÃO particiona/formata disco nenhum. Formatar o disco errado numa
# máquina de terceiros é destrutivo e irreversível — isso fica um passo manual, documentado
# em docs/gravacao-tv-radio/requisitos-hardware.md (monorepo Lupa). Este script só confere
# se a montagem já existe e avisa se não existir.
#
# NÃO cobre DVB (driver DKMS, v4l-utils, apt-mark hold do kernel) — adiado com GRV-01.
#
# Uso:
#   sudo ./packaging/bootstrap.sh
#   sudo ACERVO_MOUNT=/mnt/acervo DATA_SUBDIR=lupa-recorder ./packaging/bootstrap.sh
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ACERVO_MOUNT="${ACERVO_MOUNT:-/mnt/acervo}"
DATA_SUBDIR="${DATA_SUBDIR:-lupa-recorder}"
DATA_ROOT="$ACERVO_MOUNT/$DATA_SUBDIR"
SYSTEM_ROOT="/var/lib/lupa-recorder"
OPT="/opt/lupa-recorder"
LUPA_USER="${LUPA_USER:-lupa}"
# Versão exata do uv (regra do projeto, 01/12/2026). Trocar = bump aqui + testar numa máquina.
UV_VERSION="0.13.10"
# Versão exata do Tailscale nas máquinas novas (06/12/2026; a do casa-01). O pacote NÃO é travado
# (apt-mark hold): as máquinas instaladas continuam recebendo correções de segurança com o apt.
TAILSCALE_VERSION="1.104.7"

if [ "$(id -u)" -ne 0 ]; then
  echo "Precisa rodar como root (sudo)." >&2
  exit 1
fi

echo "== Pacotes =="
# ffmpeg vem do apt: o Debian 12 mantém a 5.1.x fixa durante a vida da release (só correção
# de segurança). O `doctor` mostra a versão em uso.
apt-get update
# v4l-utils/alsa-utils: diagnóstico da placa de captura HDMI (v4l2-ctl, arecord).
apt-get install -y ffmpeg curl chrony v4l-utils alsa-utils

echo "== uv $UV_VERSION (instala Python, yt-dlp e deno com versão fixa, via uv.lock) =="
if [ "$(/usr/local/bin/uv --version 2>/dev/null | awk '{print $2}')" != "$UV_VERSION" ]; then
  curl -LsSf "https://astral.sh/uv/$UV_VERSION/install.sh" \
    | env UV_INSTALL_DIR=/usr/local/bin UV_NO_MODIFY_PATH=1 sh
else
  echo "uv $UV_VERSION já instalado, pulando."
fi
/usr/local/bin/uv --version

# yt-dlp e deno agora vêm do uv.lock, dentro da release. O yt-dlp baixado como `latest` pelo
# bootstrap antigo ficava parado na data da instalação (achado de campo 01/12/2026) — remove
# pra não haver dois yt-dlp na máquina.
if [ -f /usr/local/bin/yt-dlp ]; then
  rm -f /usr/local/bin/yt-dlp
  echo "removido /usr/local/bin/yt-dlp antigo (o da release fica em $OPT/current/bin/)."
fi

echo "== chrony (relógio — obrigatório, plano §1.8 / gap 2) =="
systemctl enable --now chrony
chronyc tracking || true

echo "== Preferir IPv4 (YouTube) =="
# 24/12/2026: o YouTube passou a barrar o IPv6 da casa-01 ("Sign in to confirm you're not a bot"), e o IPv4
# da mesma máquina passa. O link do vídeo fica preso ao endereço que pediu (`/ip/...`): se o yt-dlp pede
# por IPv4 e o ffmpeg busca por IPv6, dá 403. Por isso a máquina inteira prefere IPv4 (getaddrinfo,
# /etc/gai.conf), e não só o yt-dlp. IPv6 continua funcionando onde só há IPv6.
GAI_LINHA="precedence ::ffff:0:0/96  100"
if ! grep -qxF "$GAI_LINHA" /etc/gai.conf 2>/dev/null; then
  echo "$GAI_LINHA" >> /etc/gai.conf
  echo "  /etc/gai.conf: IPv4 primeiro"
fi

echo "== Tailscale =="
if ! command -v tailscale >/dev/null 2>&1; then
  # repositório oficial do Tailscale para o Debian 12 (bookworm), versão fixa. Antes era o
  # install.sh, que instala sempre a mais nova: cada máquina saía com uma versão.
  curl -fsSL https://pkgs.tailscale.com/stable/debian/bookworm.noarmor.gpg \
    -o /usr/share/keyrings/tailscale-archive-keyring.gpg
  curl -fsSL https://pkgs.tailscale.com/stable/debian/bookworm.tailscale-keyring.list \
    -o /etc/apt/sources.list.d/tailscale.list
  apt-get update -qq
  apt-get install -y "tailscale=$TAILSCALE_VERSION"
else
  echo "tailscale já instalado, pulando."
fi
if ! tailscale status >/dev/null 2>&1; then
  echo "⚠️  Tailscale instalado mas não autenticado nesta máquina."
  echo "    Rode manualmente: tailscale up"
fi

echo "== Usuário $LUPA_USER =="
if ! id "$LUPA_USER" >/dev/null 2>&1; then
  useradd --system --create-home --shell /usr/sbin/nologin "$LUPA_USER"
  echo "Usuário $LUPA_USER criado."
else
  echo "Usuário $LUPA_USER já existe, pulando."
fi
# placa de captura HDMI (protocol=v4l2): /dev/video* (grupo video) e o áudio ALSA (grupo audio).
usermod -aG video,audio "$LUPA_USER"

echo "== Partição de acervo =="
if mountpoint -q "$ACERVO_MOUNT"; then
  echo "✅ $ACERVO_MOUNT já está montado."
else
  cat >&2 <<EOF
⚠️  $ACERVO_MOUNT não está montado.

Este script NÃO particiona nem formata disco — é passo manual, feito uma vez por
máquina (ver docs/gravacao-tv-radio/requisitos-hardware.md no monorepo Lupa). Resumo:

  1. lsblk                                   # identificar o disco certo — confira duas vezes
  2. sudo mkfs.ext4 -L acervo /dev/sdX1
  3. sudo mkdir -p $ACERVO_MOUNT
  4. sudo mount -o noatime /dev/sdX1 $ACERVO_MOUNT
  5. adicionar em /etc/fstab pra sobreviver a reboot

Rode este script de novo depois de montar.
EOF
  exit 1
fi

echo "== Diretórios =="
# data_root no HD (acervo), system_root no SSD (sistema), layout de release em /opt.
mkdir -p "$DATA_ROOT" "$SYSTEM_ROOT" "$OPT/releases"
chown -R "$LUPA_USER":"$LUPA_USER" "$DATA_ROOT" "$SYSTEM_ROOT"
echo "  data_root   = $DATA_ROOT"
echo "  system_root = $SYSTEM_ROOT"

echo "== journald (log persistente + limite) =="
install -d /etc/systemd/journald.conf.d
install -m 0644 "$SCRIPT_DIR/journald-lupa-recorder.conf" /etc/systemd/journald.conf.d/lupa-recorder.conf
systemctl restart systemd-journald

echo "== Unidades systemd =="
for unit in lupa-recorder.service lupa-recorder-doctor.service lupa-recorder-doctor.timer; do
  install -m 0644 "$SCRIPT_DIR/$unit" "/etc/systemd/system/$unit"
done
# travas do serviço (06/12/2026): arquivo à parte, para poder desligar sem mexer no serviço
install -d /etc/systemd/system/lupa-recorder.service.d
install -m 0644 "$SCRIPT_DIR/lupa-recorder-travas.conf" /etc/systemd/system/lupa-recorder.service.d/travas.conf
install -m 0755 "$SCRIPT_DIR/install-release.sh" /usr/local/sbin/lupa-recorder-install-release
systemctl daemon-reload
systemctl enable --now lupa-recorder-doctor.timer

echo
echo "== Base pronta. Próximos passos (manuais, uma vez por máquina): =="
cat <<EOF

  1. Config:
       sudo cp $SCRIPT_DIR/../agent.toml.example    $SYSTEM_ROOT/agent.toml
       sudo cp $SCRIPT_DIR/../channels.yaml.example  $SYSTEM_ROOT/channels.yaml
       sudo -e $SYSTEM_ROOT/agent.toml     # gere um hmac_secret de verdade; data_root = $DATA_ROOT
       sudo -e $SYSTEM_ROOT/channels.yaml  # cadastre as fontes desta máquina
       sudo chown $LUPA_USER:$LUPA_USER $SYSTEM_ROOT/agent.toml $SYSTEM_ROOT/channels.yaml
       sudo chmod 600 $SYSTEM_ROOT/agent.toml    # tem segredo dentro

  2. Instalar o release e apontar o symlink 'current' (diretório do repo, com uv.lock):
       sudo lupa-recorder-install-release 0.2.0 /caminho/pro/repo/lupa-recorder

  3. Conferir e ligar:
       sudo -u $LUPA_USER /opt/lupa-recorder/current/bin/lupa-recorder doctor
       sudo systemctl enable --now lupa-recorder
       journalctl -u lupa-recorder -f

  4. BIOS (manual, não scriptável): "Restore on AC Power Loss" = Power On
     (o PC volta sozinho depois de queda de energia). Ver requisitos-hardware.md.
EOF
