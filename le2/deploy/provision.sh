#!/usr/bin/env bash
# provision.sh — чистая Ubuntu 24.04 → «можно выкатывать le2» (по образцу v1 scripts/provision_host.sh, без Postgres).
# Идемпотентно. НЕ кладёт .env и ключи, НЕ заливает код, НЕ запускает движок (это deploy.sh).
#
#   scp deploy/provision.sh le2:/tmp/ && ssh le2 'sudo ALLOW_SSH="1.2.3.4/32" bash /tmp/provision.sh'
#
# ALLOW_SSH  обязательна: CIDR через пробел, СВОЙ IP — обязательно (sudo сбрасывает SSH_CLIENT, сам он не добавится;
#            ufw reset без своего IP отрежет доступ). Lightsail-firewall — второй слой.
set -euo pipefail
APP_DIR=/opt/le2
APP_USER=ubuntu
SWAP_MB=${SWAP_MB:-2048}
JOURNAL_MAX=${JOURNAL_MAX:-500M}

say() { printf '\n== %s\n' "$*"; }
die() { printf 'ОШИБКА: %s\n' "$*" >&2; exit 1; }
[ "$(id -u)" -eq 0 ] || die "запускать от root (sudo)"
[ -n "${ALLOW_SSH:-}" ] || die "ALLOW_SSH не задан — без него ufw отрежет доступ"

say "пакеты"
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq python3.12-venv python3-pip rsync ufw build-essential >/dev/null
python3.12 --version

say "needrestart и unattended-upgrades не рестартуют сервисы le2 (урок 27)"
if [ -d /etc/needrestart/conf.d ]; then
  printf '$nrconf{restart} = "l";\npush @{$nrconf{override_rc}}, [qr(^le2-), 0];\n' > /etc/needrestart/conf.d/50-le2.conf
fi
install -d /etc/apt/apt.conf.d
printf 'Unattended-Upgrade::Automatic-Reboot "false";\n' > /etc/apt/apt.conf.d/51-le2-noreboot

say "swap"
if [ -z "$(swapon --noheadings)" ]; then
  fallocate -l "${SWAP_MB}M" /swapfile && chmod 600 /swapfile && mkswap /swapfile >/dev/null && swapon /swapfile
  grep -q '^/swapfile' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
fi
swapon --show

say "journald ≤ $JOURNAL_MAX"
install -d /etc/systemd/journald.conf.d
printf '[Journal]\nSystemMaxUse=%s\n' "$JOURNAL_MAX" > /etc/systemd/journald.conf.d/50-le2.conf
systemctl restart systemd-journald

say "ufw: 22 только из allowlist"
ufw --force reset >/dev/null
ufw default deny incoming >/dev/null
ufw default allow outgoing >/dev/null
for cidr in $ALLOW_SSH; do ufw allow from "$cidr" to any port 22 proto tcp >/dev/null; done
ufw --force enable >/dev/null
ufw status numbered

say "$APP_DIR"
install -d -o "$APP_USER" -g "$APP_USER" -m 750 "$APP_DIR" "$APP_DIR/data"
timedatectl set-timezone UTC
echo "готово: дальше .env (chmod 600) и deploy/deploy.sh"
