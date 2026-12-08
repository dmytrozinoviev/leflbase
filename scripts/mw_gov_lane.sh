#!/usr/bin/env bash
# Moonwell governance (путь 8): временная полоса KEY_4 под выстрел MW_GOV_FIRE.
# Процедура и причины — .claude/MW_GOV_LANE.md
#
#   scripts/mw_gov_lane.sh status   — что сейчас стоит на проде, баланс/nonce KEY_4, очередь MW_GOV
#   scripts/mw_gov_lane.sh on       — KEY_4 → пул (V6_BATCH_ENABLED=0), COST_PCT 0.8, restart, ждёт «armed»
#   scripts/mw_gov_lane.sh off      — вернуть V6_BATCH_ENABLED=1, убрать COST_PCT (дефолт 0.5), restart
#
# Меняет только две строки .env; остальной .env не трогает (бэкап целиком перед каждым изменением).
set -euo pipefail

SSH="ssh -i $HOME/.ssh/id_ed25519_le_base_lightsail ubuntu@100.60.101.139"
COST_PCT="${MW_GOV_COST_PCT:-0.8}"   # >0.9 опасно: _pack выкидывает мелкие выстрелы и может опустошить пачку
cmd="${1:-status}"

case "$cmd" in
  status|on|off) ;;
  *) echo "usage: $0 status|on|off"; exit 2 ;;
esac

$SSH "CMD=$cmd COST_PCT=$COST_PCT bash -s" <<'REMOTE'
set -euo pipefail
cd /opt/le-base
KEY4=0x1cD78507094eD8F16221d82F3C039641f3BB9E9E
V2=0x6e5dd9BE34921039F088C24ee617E29a12eBf47a
rpc() { curl -s -X POST https://mainnet.base.org -H "content-type: application/json" -d "$1" \
        | python3 -c "import sys,json;print(int(json.load(sys.stdin)['result'],16))"; }
bal()   { rpc "{\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\"eth_getBalance\",\"params\":[\"$KEY4\",\"latest\"]}"; }
nonce() { rpc "{\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\"eth_getTransactionCount\",\"params\":[\"$KEY4\",\"$1\"]}"; }
isop()  { rpc "{\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\"eth_call\",\"params\":[{\"to\":\"$V2\",\"data\":\"0x13e7c9d8000000000000000000000000${KEY4:2}\"},\"latest\"]}"; }

show() {
  date -u
  echo "--- .env"
  grep -E "^(V6_BATCH_ENABLED|V6_LANE|MOONWELL_GOV_FIRE|MOONWELL_GOV_FIRE_COST_PCT|OP_POOL_EXCLUDE|MW_VT_LANE)=" .env || true
  local nl np
  nl=$(nonce latest); np=$(nonce pending)
  python3 -c "print(f'--- KEY_4 {\"$KEY4\"[:8]}: bal={$(bal)/1e18:.5f} ETH nonce latest={$nl} pending={$np} operatorV2={$(isop)}')"
  echo "--- service: $(systemctl is-active le-base) $(systemctl show le-base -p NRestarts)"
  sudo journalctl -u le-base --since "-26h" --no-pager | grep -E "\[MW_GOV(_FIRE|_SHADOW)?\]" | tail -6 | cut -c1-260
}

wait_armed() {
  local since="$1"
  for i in $(seq 1 30); do
    l=$(sudo journalctl -u le-base --since "$since" --no-pager | grep -E "MW_GOV\] pending loaded|MW_GOV_FIRE\] (armed|skip)" || true)
    echo "$l" | grep -q "pending loaded" && break
    sleep 5
  done
  sleep 3
  sudo journalctl -u le-base --since "$since" --no-pager | grep -E "MW_GOV|Traceback" | cut -c1-260 || true
  echo "Traceback: $(sudo journalctl -u le-base --since "$since" --no-pager | grep -c Traceback || true)"
}

case "$CMD" in
  status) show ;;
  on)
    nl=$(nonce latest); np=$(nonce pending)
    if [ "$nl" != "$np" ]; then
      echo "❌ у KEY_4 стоящая tx (nonce latest=$nl pending=$np) — V6 держит полосу, не переключаю"; exit 1
    fi
    ts=$(date -u +%Y%m%d_%H%M%S)
    cp .env ".env.bak.${ts}_GOVLANE_pre"
    sed -i "s/^V6_BATCH_ENABLED=.*/V6_BATCH_ENABLED=0/" .env
    if grep -q "^MOONWELL_GOV_FIRE_COST_PCT=" .env; then
      sed -i "s/^MOONWELL_GOV_FIRE_COST_PCT=.*/MOONWELL_GOV_FIRE_COST_PCT=$COST_PCT/" .env
    else
      echo "MOONWELL_GOV_FIRE_COST_PCT=$COST_PCT" >> .env
    fi
    echo "бэкап .env.bak.${ts}_GOVLANE_pre; дифф:"; diff ".env.bak.${ts}_GOVLANE_pre" .env || true
    since=$(date -u "+%Y-%m-%d %H:%M:%S UTC")
    sudo systemctl restart le-base
    echo "restart $since — жду MW_GOV (~65 с)…"
    wait_armed "$since"
    show
    ;;
  off)
    ts=$(date -u +%Y%m%d_%H%M%S)
    cp .env ".env.bak.${ts}_GOVLANE_off"
    sed -i "s/^V6_BATCH_ENABLED=.*/V6_BATCH_ENABLED=1/" .env
    sed -i "/^MOONWELL_GOV_FIRE_COST_PCT=/d" .env
    echo "бэкап .env.bak.${ts}_GOVLANE_off; дифф:"; diff ".env.bak.${ts}_GOVLANE_off" .env || true
    since=$(date -u "+%Y-%m-%d %H:%M:%S UTC")
    sudo systemctl restart le-base
    echo "restart $since — жду V6 и MW_GOV…"
    wait_armed "$since"
    sleep 20
    echo "--- V6 после старта:"
    sudo journalctl -u le-base --since "$since" --no-pager | grep -E "\[V6\]" | head -5 | cut -c1-260 || true
    show
    ;;
esac
REMOTE
