#!/usr/bin/env bash
# provision_host.sh — подготовка чистой Ubuntu (22.04/24.04) под le-base до состояния
# «можно заливать код». Сценарий — docs/2026-09-26_VIRGINIA_COST_PLAN.md §4, V8 (инвентаризация).
#
# Что делает (идемпотентно, повторный запуск безопасен):
#   пакеты · пользователь ubuntu · swap · лимит journald · ufw (22 только из allowlist) ·
#   Postgres: роль radar_base + пустая БД · /opt/le-base + venv по requirements.lock.txt ·
#   чистка logs/ старше 30 дней · юнит le-base.service (ВЫКЛЮЧЕН).
# Чего НЕ делает: не кладёт .env и ключи, не заливает код, не накатывает схему/данные,
#   не запускает движок. Всё это — шаги 3–7 сценария V8.
#
# Запуск (от root):
#   scp requirements.lock.txt provision_host.sh root@HOST:/root/
#   ssh root@HOST 'ALLOW_SSH="1.2.3.4/32 5.6.7.8/32" DB_PASSWORD=... bash /root/provision_host.sh'
#
# Переменные:
#   ALLOW_SSH     обязательна — CIDR через пробел; IP текущей SSH-сессии добавляется сам
#   DB_PASSWORD   пароль роли radar_base (пусто → сгенерировать и напечатать один раз)
#   SWAP_MB       размер swapfile, если swap нет (по умолчанию 2048)
#   JOURNAL_MAX   лимит journald (по умолчанию 500M; на Virginia лимита не было → 1.3 ГБ)
#   RESTART       политика Restart= юнита (по умолчанию on-failure — как на Virginia)
#   LOCK_FILE     путь к requirements.lock.txt (по умолчанию рядом со скриптом)
set -euo pipefail

APP_DIR=/opt/le-base
APP_USER=ubuntu
DB_NAME=liquidation_engine_base
DB_ROLE=radar_base
SWAP_MB=${SWAP_MB:-2048}
JOURNAL_MAX=${JOURNAL_MAX:-500M}
RESTART=${RESTART:-on-failure}
LOCK_FILE=${LOCK_FILE:-$(dirname "$(readlink -f "$0")")/requirements.lock.txt}

say() { printf '\n== %s\n' "$*"; }
die() { printf 'ОШИБКА: %s\n' "$*" >&2; exit 1; }

[ "$(id -u)" -eq 0 ] || die "запускать от root"
[ -n "${ALLOW_SSH:-}" ] || die "ALLOW_SSH не задан — без него ufw отрежет доступ"
[ -f "$LOCK_FILE" ] || die "нет $LOCK_FILE"

# IP текущей сессии — всегда в allowlist, чтобы не отрезать себя
ME=${SSH_CLIENT%% *}
[ -n "$ME" ] && ALLOW_SSH="$ALLOW_SSH $ME/32"

say "пакеты"
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq postgresql postgresql-contrib python3-venv python3-pip rsync ufw >/dev/null
PY=$(command -v python3)
PYV=$($PY -c 'import sys; print("%d.%d" % sys.version_info[:2])')
$PY -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' \
  || die "python3 $PYV < 3.11 — на 22.04 поставить python3.11 (deadsnakes) и задать PY"
echo "python3 $PYV ($PY)"

say "пользователь $APP_USER"
if ! id "$APP_USER" >/dev/null 2>&1; then
  adduser --disabled-password --gecos "" "$APP_USER" >/dev/null
  echo "$APP_USER ALL=(ALL) NOPASSWD:ALL" > /etc/sudoers.d/90-$APP_USER
  chmod 440 /etc/sudoers.d/90-$APP_USER
fi
if [ -f /root/.ssh/authorized_keys ] && [ ! -s /home/$APP_USER/.ssh/authorized_keys ]; then
  install -d -m 700 -o $APP_USER -g $APP_USER /home/$APP_USER/.ssh
  install -m 600 -o $APP_USER -g $APP_USER /root/.ssh/authorized_keys /home/$APP_USER/.ssh/authorized_keys
fi
echo "ok"

say "swap"
if [ -z "$(swapon --noheadings)" ]; then
  fallocate -l ${SWAP_MB}M /swapfile && chmod 600 /swapfile && mkswap /swapfile >/dev/null && swapon /swapfile
  grep -q '^/swapfile' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
fi
swapon --show

say "journald ≤ $JOURNAL_MAX"
install -d /etc/systemd/journald.conf.d
printf '[Journal]\nSystemMaxUse=%s\n' "$JOURNAL_MAX" > /etc/systemd/journald.conf.d/50-le-base.conf
systemctl restart systemd-journald

say "ufw: 22 только из allowlist"
ufw --force reset >/dev/null
ufw default deny incoming >/dev/null
ufw default allow outgoing >/dev/null
for cidr in $ALLOW_SSH; do ufw allow from "$cidr" to any port 22 proto tcp >/dev/null; done
ufw --force enable >/dev/null
ufw status numbered

say "Postgres: роль $DB_ROLE, БД $DB_NAME"
systemctl enable --now postgresql >/dev/null
if [ -z "${DB_PASSWORD:-}" ]; then
  DB_PASSWORD=$(openssl rand -hex 16)
  echo "сгенерирован пароль $DB_ROLE (сохранить в DATABASE_URL): $DB_PASSWORD"
fi
cd /tmp
if sudo -u postgres psql -tAc "select 1 from pg_roles where rolname='$DB_ROLE'" | grep -q 1; then
  sudo -u postgres psql -qc "alter role $DB_ROLE with login password '$DB_PASSWORD'"
else
  sudo -u postgres psql -qc "create role $DB_ROLE with login password '$DB_PASSWORD'"
fi
sudo -u postgres psql -tAc "select 1 from pg_database where datname='$DB_NAME'" | grep -q 1 \
  || sudo -u postgres createdb -O "$DB_ROLE" "$DB_NAME"
sudo -u postgres psql -tAc "select version()" | cut -c1-40
ss -ltn | grep -q '127.0.0.1:5432' && echo "слушает только localhost" || echo "⚠ проверить listen_addresses"

say "$APP_DIR + venv по $(basename "$LOCK_FILE")"
install -d -o $APP_USER -g $APP_USER "$APP_DIR" "$APP_DIR/logs"
if [ ! -x "$APP_DIR/venv/bin/python" ]; then
  sudo -u $APP_USER "$PY" -m venv "$APP_DIR/venv"
fi
# pip идёт от $APP_USER, а скрипт обычно лежит в /root — копия lock-файла туда, где её прочтут
install -m 644 -o $APP_USER -g $APP_USER "$LOCK_FILE" "$APP_DIR/requirements.lock.txt"
sudo -u $APP_USER "$APP_DIR/venv/bin/pip" install -q --upgrade pip
sudo -u $APP_USER "$APP_DIR/venv/bin/pip" install -q -r "$APP_DIR/requirements.lock.txt"
"$APP_DIR/venv/bin/python" --version
"$APP_DIR/venv/bin/pip" freeze | grep -E '^(web3|eth-account|eth_abi|psycopg2-binary|aiohttp)=='

say "чистка logs/ старше 30 дней (на Virginia ротации не было)"
echo "e $APP_DIR/logs - - - 30d" > /etc/tmpfiles.d/le-base.conf
echo "ok"

say "юнит le-base.service (не включаем)"
cat > /etc/systemd/system/le-base.service <<UNIT
[Unit]
Description=Liquidation Engine Base (Base chain)
After=network-online.target postgresql.service
Wants=network-online.target

[Service]
Type=simple
User=$APP_USER
WorkingDirectory=$APP_DIR
Environment=PATH=$APP_DIR/venv/bin:/usr/bin:/bin
Environment=PYTHONUNBUFFERED=1
ExecStart=$APP_DIR/venv/bin/python3 main.py
Restart=$RESTART
RestartSec=5
StandardOutput=journal
StandardError=journal
LimitNOFILE=65536

[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
echo "enabled: $(systemctl is-enabled le-base 2>/dev/null || true) · active: $(systemctl is-active le-base 2>/dev/null || true)"

say "готово — дальше сценарий V8 с шага 3 (код rsync, .env pipe, SNIPER_DRY_RUN=true)"
