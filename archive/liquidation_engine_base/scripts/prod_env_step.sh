#!/usr/bin/env bash
# Раннер шагов .env на проде le-base (BR0 §6.3a, 05.10): рестарт по регламенту без человека у терминала.
#
#   prod_env_step.sh <шаг.step> [<шаг.step> …]
#
# Шаги идут по очереди. Для каждого (на сервере, в фоне):
#   1. ждёт предусловий (§6.3a п. 0): ≥ MIN_GAP_SEC с прошлого рестарта движка, рынок тихий (две последние
#      строки `[SVR_SHOT] stats` с тем же candidates и `[MORPHO_GATE]` за 10 мин ≤ QUIET_GATE_MAX), нет раннеров пробников;
#      не дождался за WAIT_MAX_H → TG и выход (дальнейшие шаги не идут);
#   2. бэкап `.env` → `.env.bak.<UTC>_pre_window1_<шаг>`, дописывает строки `ENV` (ключ уже есть в .env → стоп);
#   3. `systemctl restart le-base`; через 120 с: сервис active, Traceback 0, каждая `MUST` есть → иначе откат;
#   4. через ACCEPT_MIN мин: Traceback 0, `FAIL` нет ни одной, каждая `ACCEPT` есть → ✅, иначе откат;
#   5. TG на старте, после 2 мин и после приёмки (последние строки `SHOW`). Откат = вернуть бэкап `.env` + рестарт.
#
# Формат шага (строка = ключ + остаток, `#` — только целая строка):
#   ENV KEY=VALUE            дописать в .env (без хвостовых комментариев)
#   SET KEY=VALUE            заменить: строки `KEY=` в .env комментируются (`# <шаг> было: …`), новая дописывается;
#                            ключа нет → стоп (замена «не по плану»). Откат — тот же бэкап .env (R8b: shadow → on)
#   MUST <regex>             grep -E по логу с рестарта — обязана быть к 120 с
#   ACCEPT <regex>           обязана быть к приёмке
#   FAIL <regex>             не должно быть ни одной с рестарта (Traceback проверяется всегда)
#   SHOW <regex>             последняя строка — в TG приёмки
#   ACCEPT_MIN <мин>         приёмка через N мин после рестарта (по умолчанию 65)
#
# Только .env и рестарт; код не трогает (код — сухим rsync по VIRGINIA.md). Ключи и URL в TG не уходят:
# строки лога проходят через маску `://…`.
#
# Запуск с локальной машины (сразу возвращается; запись на прод — не из auto mode, правило 11):
#   K=~/.ssh/id_ed25519_le_base_lightsail; H=ubuntu@100.60.101.139
#   scp -i $K scripts/prod_env_step.sh scripts/env_steps/*.step $H:probes/bin/
#   ssh -i $K $H 'nohup bash probes/bin/prod_env_step.sh probes/bin/R2.step probes/bin/R8a.step </dev/null >/dev/null 2>&1 &'
# Состояние: ssh … 'ls -t ~/probes | grep steps_ | head -1 | xargs -I{} cat ~/probes/{}/runner.log'
# Остановить очередь: ssh … 'touch ~/probes/STEPS_STOP' (проверяется в ожидании и перед рестартом; откат уже
# начатого шага — вручную по бэкапу .env).
# 🔴 Не `pkill -f prod_env_step.sh`: (1) совпадает и с собственной `ssh … bash -c` — та убивает себя; (2) дочерний
# `sleep 300` наследует fd 9 и держит flock — новый раннер молча выходит «уже идёт» (06.10 05:39). Убивать группу:
# `pkill -g $(ps -o pgid= -p <pid раннера>)`, или STEPS_STOP и ждать.
set -u
MIN_GAP_SEC="${MIN_GAP_SEC:-7200}"; WAIT_MAX_H="${WAIT_MAX_H:-8}"; QUIET_GATE_MAX="${QUIET_GATE_MAX:-30}"
APP=/opt/le-base; SVC=le-base
DIR="$HOME/probes/steps_$(date -u +%Y%m%d_%H%M)"; mkdir -p "$DIR"; RLOG="$DIR/runner.log"
exec 9>"$HOME/probes/.steps.lock"
flock -n 9 || { echo "другой раннер шагов уже идёт" >&2; exit 1; }
STEPS=(); for f in "$@"; do STEPS+=("$(readlink -f "$f")"); done
cd "$APP" || exit 1

log() { echo "$(date -u '+%F %T') $*" >> "$RLOG"; }
mask() { sed -E 's#://[^ ]*#://…#g' | cut -c1-400; }
tg_val() { grep -E "^$1=" .env | head -1 | cut -d= -f2- | sed -E 's/[[:space:]]+#.*$//; s/^["'\'']//; s/["'\'']$//'; }
TOKEN="$(tg_val TELEGRAM_BOT_TOKEN)"; CHAT="$(tg_val TELEGRAM_CHAT_ID)"
tg() { log "TG: $(echo "$1" | head -1)"
  [ -n "$TOKEN" ] && [ -n "$CHAT" ] && curl -s -m 20 "https://api.telegram.org/bot${TOKEN}/sendMessage" \
    --data-urlencode "chat_id=${CHAT}" --data-urlencode "text=$1" > /dev/null; }
# 06.10: файл лога назван датой СТАРТА движка и пишется через полночь (engine_2026-10-05.log в 06.10 05:38) —
# «файл сегодняшней даты» его не находит. Берём самый свежий engine_*.log по mtime.
today_log() { ls -t "$APP"/logs/engine_*.log 2>/dev/null | head -1; }
started_epoch() { date -d "$(systemctl show $SVC -p ExecMainStartTimestamp --value)" +%s; }
# лог с момента рестарта: хвост файла дня рестарта с запомненного смещения + файл нового дня, если сутки сменились
since() { tail -c +$((OFF + 1)) "$L0" 2>/dev/null; [ "$(today_log)" != "$L0" ] && cat "$(today_log)" 2>/dev/null; }
step_vals() { grep -E "^$2[[:space:]]" "$1" | sed -E "s/^$2[[:space:]]+//"; }

quiet_reason() {   # пусто = можно
  local L now gap cand gates
  L="$(today_log)"; now=$(date +%s); gap=$(( now - $(started_epoch) ))
  [ "$gap" -lt "$MIN_GAP_SEC" ] && { echo "с рестарта ${gap}s < ${MIN_GAP_SEC}s"; return; }
  pgrep -f prod_probe_run.sh >/dev/null && { echo "идёт раннер пробника"; return; }
  # 06.10: candidates — накопительный счётчик с рестарта (1 → «никогда не тихо»); тишина = не вырос между двумя
  # последними строками stats (печать раз в 300 с).
  cand=$(grep "\[SVR_SHOT\] stats" "$L" | tail -2 | grep -oE "'candidates': [0-9]+" | grep -oE '[0-9]+$' | tr '\n' ' ')
  set -- $cand
  [ $# -lt 2 ] && { echo "SVR_SHOT stats: строк ${#}/2"; return; }
  [ "$2" != "$1" ] && { echo "SVR_SHOT candidates +$(( $2 - $1 )) за 5 мин"; return; }
  gates=$(awk -v t="$(date -u -d '-10 min' '+%F %T')" 'substr($0,1,19) >= t' "$L" | grep -c "\[MORPHO_GATE\]")
  [ "$gates" -gt "$QUIET_GATE_MAX" ] && { echo "MORPHO_GATE за 10 мин: $gates"; return; }
}

rollback() {   # $1 шаг, $2 причина
  log "ROLLBACK $1: $2"; cp -p "$BAK" .env; chmod 600 .env
  sudo systemctl restart $SVC; sleep 120
  tg "🔴 [le-base] шаг $1 ОТКАЧЕН: $2"$'\n'"вернул ${BAK##*/}, рестарт $(date -u +%T); сервис: $(systemctl is-active $SVC)"$'\n'"очередь шагов остановлена; журнал: $RLOG"
  exit 2
}

tg "🔧 [le-base] раннер шагов .env запущен: $(for s in "${STEPS[@]}"; do basename "$s" .step; done | tr '\n' ' ')"$'\n'"зазор ${MIN_GAP_SEC}s, ожидание ≤ ${WAIT_MAX_H} ч; журнал $RLOG"

for S in "${STEPS[@]}"; do
  N="$(basename "$S" .step)"; ACCEPT_MIN="$(step_vals "$S" ACCEPT_MIN | head -1)"; ACCEPT_MIN="${ACCEPT_MIN:-65}"
  # 1) предусловия
  deadline=$(( $(date +%s) + WAIT_MAX_H * 3600 ))
  while :; do
    [ -e "$HOME/probes/STEPS_STOP" ] && { tg "⏸ [le-base] очередь шагов остановлена STEPS_STOP перед $N"; exit 0; }
    r="$(quiet_reason)"; [ -z "$r" ] && break
    [ "$(date +%s)" -ge "$deadline" ] && { tg "⏸ [le-base] шаг $N не начат: за ${WAIT_MAX_H} ч не было окна ($r)"; exit 3; }
    log "$N ждёт: $r"; sleep 300
  done
  # 2) .env
  while IFS= read -r kv; do
    k="${kv%%=*}"
    grep -qE "^${k}=" .env && { tg "🔴 [le-base] шаг $N не начат: ${k} уже есть в .env — состояние не по плану"; exit 4; }
  done < <(step_vals "$S" ENV)
  while IFS= read -r kv; do
    k="${kv%%=*}"
    grep -qE "^${k}=" .env || { tg "🔴 [le-base] шаг $N не начат: SET ${k} — ключа нет в .env, состояние не по плану"; exit 4; }
  done < <(step_vals "$S" SET)
  BAK=".env.bak.$(date -u +%Y%m%d_%H%M%S)_pre_window1_${N}"; cp -p .env "$BAK"
  while IFS= read -r kv; do
    sed -i -E "s|^(${kv%%=*}=.*)$|# ${N} было: \\1|" .env
  done < <(step_vals "$S" SET)
  { printf '\n# %s %s UTC (prod_env_step.sh)\n' "$N" "$(date -u '+%F %H:%M')"; step_vals "$S" SET; step_vals "$S" ENV; } >> .env
  chmod 600 .env; log "$N: бэкап $BAK, заменено: $(step_vals "$S" SET | tr '\n' ' ')дописано: $(step_vals "$S" ENV | tr '\n' ' ')"
  # 3) рестарт и 2 минуты
  L0="$(today_log)"; OFF=$(stat -c %s "$L0" 2>/dev/null || echo 0)
  sudo systemctl restart $SVC; T0=$(date +%s); log "$N: рестарт"
  sleep 120
  [ "$(systemctl is-active $SVC)" = active ] || rollback "$N" "сервис не active через 120 с"
  tb=$(since | grep -c Traceback); [ "$tb" -gt 0 ] && rollback "$N" "Traceback: $tb за 120 с"
  while IFS= read -r re; do
    since | grep -qE "$re" || rollback "$N" "нет строки MUST «$re» за 120 с"
  done < <(step_vals "$S" MUST)
  tg "🟡 [le-base] шаг $N: рестарт $(date -u -d @$T0 +%T) UTC, 2 мин чисто (Traceback 0, MUST есть)"$'\n'"$(step_vals "$S" ENV)"$'\n'"приёмка через ${ACCEPT_MIN} мин; бэкап ${BAK##*/}"
  # 4) приёмка
  while [ $(( $(date +%s) - T0 )) -lt $(( ACCEPT_MIN * 60 )) ]; do
    sleep 60
    tb=$(since | grep -c Traceback); [ "$tb" -gt 0 ] && rollback "$N" "Traceback: $tb"
    while IFS= read -r re; do
      c=$(since | grep -cE "$re"); [ "$c" -gt 0 ] && rollback "$N" "FAIL «$re»: $c строк — $(since | grep -E "$re" | tail -1 | mask)"
    done < <(step_vals "$S" FAIL)
    [ "$(systemctl is-active $SVC)" = active ] || rollback "$N" "сервис не active"
  done
  while IFS= read -r re; do
    since | grep -qE "$re" || rollback "$N" "нет строки ACCEPT «$re» за ${ACCEPT_MIN} мин"
  done < <(step_vals "$S" ACCEPT)
  show="$(while IFS= read -r re; do since | grep -E "$re" | tail -1 | mask; done < <(step_vals "$S" SHOW))"
  tg "✅ [le-base] шаг $N принят (${ACCEPT_MIN} мин, Traceback 0, FAIL 0, ACCEPT есть)"$'\n'"$show"
  log "$N: принят"
done
tg "🏁 [le-base] очередь шагов пройдена: $(for s in "${STEPS[@]}"; do basename "$s" .step; done | tr '\n' ' ')"
echo "done" > "$DIR/DONE"
