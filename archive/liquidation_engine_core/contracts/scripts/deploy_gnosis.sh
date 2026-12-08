#!/usr/bin/env bash
# S5: AaveLiquidatorV5 → Gnosis (chain 100). СУХОЙ по умолчанию — печатает план и состояние цепи; `--go` шлёт.
# Запуск с Mac (ключ владельца на сервер не попадает), из корня ядра или откуда угодно:
#
#   bash contracts/scripts/deploy_gnosis.sh --operator 0xОП --ledger                     # сухой: G0, код, адрес, газ
#   bash contracts/scripts/deploy_gnosis.sh --operator 0xОП --ledger --go                # деплой + настройка + Blockscout
#   bash contracts/scripts/deploy_gnosis.sh --operator 0xОП --ledger --configure 0xV5    # сухой: чего не хватает
#   bash contracts/scripts/deploy_gnosis.sh --operator 0xОП --ledger --configure 0xV5 --go   # дослать только недостающее
#
# Подпись: `--ledger` (cast/forge --ledger) или ключ из переменной OWNER_KEY (репетиция на anvil: ключ №0 anvil).
# Owner контракта = деплоер, immutable — этим адресом идёт прибыль, сменить нельзя (план §6). Деплоер сам оператор
# (конструктор); `--operator` — ключ оператора на Hetzner (только адрес, ключ сюда не нужен).
# `--rpc URL` — один узел и для отправки, и для чтения (anvil); иначе отправка gnosischain, чтение — пул ядра.
#
# Код деплоя = `contracts/artifacts/AaveLiquidatorV5.json` (то, что ядро исполняет в симуляции виртуальным контрактом),
# а не свежая сборка: перед деплоем forge build обязан дать ТОТ ЖЕ байткод (иначе стоп — export_artifact.py и тесты S4).
# После деплоя код в сети сверяется с артефактом побайтно (preflight code).
#
# 🔴 Nonce явные (урок le-base 28.09: балансировщик узлов → `nonce too low` на 3 из 8 tx настройки): старт = max по
# узлам (latest и pending), дальше локальный счётчик, по одной tx, статус квитанции. Любой сбой — стоп с командой
# продолжения: `--configure` перечитывает цепь и шлёт только недостающее (идемпотентно, повтор = 0 tx).
set -euo pipefail
CORE="$(cd "$(dirname "$0")/../.." && pwd)"
cd "$CORE"
PY="$CORE/venv/bin/python"; [ -x "$PY" ] || PY=python3

GO=0; V5=""; OP=""; RPC_ONE=""; LEDGER=0
while [ $# -gt 0 ]; do
  case "$1" in
    --go) GO=1 ;;
    --configure) V5=${2:?--configure нужен адрес}; shift ;;
    --operator) OP=${2:?--operator нужен адрес}; shift ;;
    --rpc) RPC_ONE=${2:?--rpc нужен URL}; shift ;;
    --ledger) LEDGER=1 ;;
    *) echo "неизвестный аргумент: $1"; exit 1 ;;
  esac
  shift
done
[ -n "$OP" ] || { echo "--operator 0x… обязателен (адрес оператора с Hetzner)"; exit 1; }

POOL=0xb50201558B00496A145fE76f7424749556E326D8
BALANCER=0xBA12222222228d8Ba445958a75a0704d566BF2C8
if [ -n "$RPC_ONE" ]; then
  RPC=$RPC_ONE; READ=$RPC_ONE; NONCE_RPCS=("$RPC_ONE"); PFLAG=(--rpc "$RPC_ONE")
else
  RPC=${DEPLOY_RPC:-https://rpc.gnosischain.com}
  READ=${DEPLOY_READ_RPC:-https://gnosis-rpc.publicnode.com}
  NONCE_RPCS=(https://rpc.gnosischain.com https://rpc.gnosis.gateway.fm https://gnosis-rpc.publicnode.com https://gnosis.drpc.org)
  PFLAG=()
fi
# Цена газа явно: cast сам взял бы 2·база + подсказку узла ≈ десятки wei (база Gnosis 16.10 ≈ 10 wei) — такие tx
# Nethermind-валидаторы могут не брать часами. 1 gwei приоритета ≈ рынок вне краха; деплой + настройка ≈ 3.9M газа.
PRIO_GWEI=${DEPLOY_PRIO_GWEI:-1}; MAXFEE_GWEI=${DEPLOY_MAXFEE_GWEI:-2}

if [ $LEDGER -eq 1 ]; then
  SIGN=(--ledger); OWNER=$(cast wallet address --ledger)
else
  [ -n "${OWNER_KEY:-}" ] || { echo "нужен --ledger или OWNER_KEY в окружении"; exit 1; }
  SIGN=(--private-key "$OWNER_KEY"); OWNER=$(cast wallet address --private-key "$OWNER_KEY")
fi

chain_nonce() {          # max по узлам (latest и pending): отстающий узел может только занизить
  local best=-1 n u tag
  for u in "${NONCE_RPCS[@]}"; do
    for tag in latest pending; do
      n=$(cast nonce "$OWNER" --block $tag --rpc-url "$u" 2>/dev/null) || continue
      [ "$n" -gt "$best" ] && best=$n
    done
  done
  [ "$best" -ge 0 ] || { echo "ни один узел не ответил на eth_getTransactionCount" >&2; return 1; }
  echo "$best"
}

resume() { echo "стоп. продолжить: bash contracts/scripts/deploy_gnosis.sh --operator $OP ${RPC_ONE:+--rpc $RPC_ONE }$([ $LEDGER -eq 1 ] && echo '--ledger ')--configure ${V5:-<адрес из квитанции>} --go"; exit 1; }

# одна tx, явный nonce, квитанция, status 1; выход: хеш tx в TX, квитанция в OUT
send_tx() {
  local desc=$1; shift
  local st err
  err=$(mktemp)
  if ! OUT=$(cast send --nonce "$NONCE" --rpc-url "$RPC" "${SIGN[@]}" --priority-gas-price "${PRIO_GWEI}gwei" --gas-price "${MAXFEE_GWEI}gwei" --json --timeout 180 "$@" </dev/null 2>"$err"); then
    echo "✗ $desc (nonce $NONCE): $(cat "$err") $OUT"; rm -f "$err"; resume
  fi
  rm -f "$err"
  st=$(echo "$OUT" | python3 -c 'import json,sys;print(json.load(sys.stdin).get("status"))' 2>/dev/null || echo "?")
  TX=$(echo "$OUT" | python3 -c 'import json,sys;print(json.load(sys.stdin).get("transactionHash"))' 2>/dev/null || echo "?")
  GASU=$(echo "$OUT" | python3 -c 'import json,sys;print(int(json.load(sys.stdin).get("gasUsed"),16))' 2>/dev/null || echo "?")
  if [ "$st" != "0x1" ] && [ "$st" != "1" ]; then echo "✗ $desc (nonce $NONCE): status=$st tx $TX"; resume; fi
  echo "✓ $desc  nonce $NONCE  газ $GASU  tx $TX"
  NONCE=$((NONCE + 1)); NSENT=$((NSENT + 1))
}

todo() { "$PY" -m adapters.aave_v3.preflight setup ${PFLAG[@]+"${PFLAG[@]}"} --contract "$V5" --operator "$OP" | sed -n 's/^TODO //p'; }

echo "chain id      : $(cast chain-id --rpc-url "$RPC")   (ждём 100)"
[ "$(cast chain-id --rpc-url "$RPC")" = "100" ] || { echo "не Gnosis"; exit 1; }
echo "owner (деплоер): $OWNER   баланс $(cast balance "$OWNER" --ether --rpc-url "$READ") xDAI   nonce(max по ${#NONCE_RPCS[@]} узлам) $(chain_nonce)"
echo "operator      : $OP   баланс $(cast balance "$OP" --ether --rpc-url "$READ") xDAI"
echo "POOL / BALANCER / MORPHO: $POOL / $BALANCER / 0"
NSENT=0

if [ -z "$V5" ]; then
  echo "── G0 (OEV/SVR, ревизия, фиды, пулы) ──"
  "$PY" -m adapters.aave_v3.preflight g0 ${PFLAG[@]+"${PFLAG[@]}"} | tail -1
  "$PY" -m adapters.aave_v3.preflight g0 ${PFLAG[@]+"${PFLAG[@]}"} >/dev/null || { echo "G0 FAIL — не деплоим (запустить preflight g0 и разобрать)"; exit 1; }
  echo "── сборка = артефакт ядра ──"
  (cd contracts && forge build --silent)
  "$PY" - <<'EOF' || exit 1
import json, hashlib, pathlib, sys
c = pathlib.Path("contracts")
art = json.loads((c / "artifacts/AaveLiquidatorV5.json").read_text())
out = json.loads((c / "out_forge/AaveLiquidatorV5.sol/AaveLiquidatorV5.json").read_text())
sha = hashlib.sha256((c / "src/AaveLiquidatorV5.sol").read_bytes()).hexdigest()
ok = out["bytecode"]["object"] == art["bytecode"] and out["deployedBytecode"]["object"] == art["deployed"] and sha == art["source_sha256"]
print(f"артефакт     : {'= forge build' if ok else '≠ forge build — пересобрать артефакт (export_artifact.py) и прогнать тесты S4'}; "
      f"рантайм {len(art['deployed']) // 2 - 1} Б, исходник sha {sha[:12]}")
sys.exit(0 if ok else 1)
EOF
  CODE=$("$PY" -c "from adapters.aave_v3 import liquidator as L; print('0x' + L.creation_code('$POOL', '', '$BALANCER').hex())")
  N0=$(chain_nonce)
  echo "адрес будет   : $(cast compute-address "$OWNER" --nonce "$N0" | awk '{print $NF}')   (nonce $N0)"
  echo "газ деплоя    : $(cast estimate --from "$OWNER" --rpc-url "$READ" --create "$CODE") (оценка)   узел $(cast gas-price --rpc-url "$READ" | LC_ALL=C awk '{printf "%.3f gwei", $1/1e9}'), шлём prio $PRIO_GWEI / max $MAXFEE_GWEI gwei"
  echo "настройка     : setOperator $OP, setSwapTarget × $("$PY" -c "from core import config; from adapters.aave_v3.shot import swap_targets; print(len(swap_targets(config.load('gnosis'))))"), approveSpender × 9 резервов → POOL"
  [ $GO -eq 1 ] || { echo "СУХОЙ: ничего не отправлено. Повторить с --go."; exit 0; }
  NONCE=$N0
  send_tx "deploy AaveLiquidatorV5" --create "$CODE"
  V5=$(echo "$OUT" | python3 -c 'import json,sys;print(json.load(sys.stdin)["contractAddress"])')
  V5=$(cast to-check-sum-address "$V5")
  echo "✓ контракт    : $V5"
  # узел чтения может отставать от узла, принявшего tx: ждём код
  for _ in $(seq 1 30); do [ "$(cast code "$V5" --rpc-url "$READ")" != "0x" ] && break; sleep 2; done
else
  [ "$(cast code "$V5" --rpc-url "$READ")" != "0x" ] || { echo "нет кода по $V5"; exit 1; }
  [ "$(cast call "$V5" 'owner()(address)' --rpc-url "$READ")" = "$OWNER" ] || { echo "owner() у $V5 не $OWNER — не тот ключ"; exit 1; }
  NONCE=$(chain_nonce)
fi

"$PY" -m adapters.aave_v3.preflight code ${PFLAG[@]+"${PFLAG[@]}"} --contract "$V5" || { echo "код в сети ≠ артефакт — ядро симулирует другой контракт; не настраиваем"; exit 1; }

TODO=$(todo)
if [ -z "$TODO" ]; then
  echo "настройка     : полная (оператор, цели, allowance) — tx не нужны"
elif [ $GO -eq 0 ]; then
  echo "не хватает    :"; echo "$TODO" | sed 's/^/  /'
  echo "СУХОЙ: ничего не отправлено. Повторить с --go (старт nonce $NONCE)."; exit 0
else
  while read -r what arg; do
    case "$what" in
      setOperator)    send_tx "setOperator $arg"    "$V5" "setOperator(address,bool)"    "$arg" true ;;
      setSwapTarget)  send_tx "setSwapTarget $arg"  "$V5" "setSwapTarget(address,bool)"  "$arg" true ;;
      approveSpender) send_tx "approveSpender $arg" "$V5" "approveSpender(address,address,bool)" "$arg" "$POOL" true ;;
      *) echo "неизвестная строка TODO: $what $arg"; exit 1 ;;
    esac
  done <<< "$TODO"
  TODO=$(todo)
  [ -z "$TODO" ] || { echo "после отправки всё ещё не хватает (узел чтения отстал?):"; echo "$TODO"; resume; }
  echo "настройка     : полная"
fi
echo "отправлено tx : $NSENT"

if [ $GO -eq 1 ] && [ -z "$RPC_ONE" ]; then
  echo "── верификация Blockscout ──"
  (cd contracts && forge verify-contract "$V5" src/AaveLiquidatorV5.sol:AaveLiquidatorV5 --chain 100 \
     --verifier blockscout --verifier-url 'https://gnosis.blockscout.com/api' \
     --constructor-args "$(cast abi-encode 'constructor(address,address,address)' $POOL 0x0000000000000000000000000000000000000000 $BALANCER)" \
     --watch) || echo "⚠ верификация не прошла — контракт рабочий, повторить командой выше вручную"
fi
echo "V5 = $V5  → networks/gnosis/network.toml [contract] liquidator; канарейка: python -m adapters.aave_v3.canary"
