#!/usr/bin/env python3
"""Сторож burst-кредитов Lightsail le-base-44 → пуши в Telegram.

Зачем (28.10): le-base-44 — `large_3_0`, burstable. С 26.10 ~12:00 до 27.10 ~18:00 UTC кредиты были 0: CPU
срезан до ~30%, steal 13–42%, hot loop max/мин p50 664 мс против 172 с кредитами, кадр transmit p90 452 против
133 мс — бот в ~4 раза медленнее, т.е. проигрывает гонки. Понять это можно было только задним числом.

Два источника (каждый запуск, cron раз в 5 мин):
  1. API Lightsail — BurstCapacityPercentage (нужен ключ: ~/.aws/credentials или LS_AWS_* в окружении; только
     lightsail:GetInstanceMetricData). Ранний сигнал: пороги 15% / 5% / 0% — пуш при пересечении вниз,
     «✅ восстановились» — при подъёме выше 20%. Прогноз: при скольких %/ч падает и через сколько часов 0.
  2. /proc/stat — steal за интервал между запусками (без ключа). Признак уже наступившего троттлинга:
     steal ≥ 10% два замера подряд → 🔴, < 3% → ✅.
Сбой API 3 раза подряд — пуш «сторож слеп». Только stdlib; токен TG — из /opt/le-base/.env.

    */5 * * * * python3 ~/probes/bin/lightsail_credit_watch.py >> ~/probes/lightsail_credit/cron.log 2>&1
    python3 lightsail_credit_watch.py --status        # печать, без пушей
"""
from __future__ import annotations

import configparser
import datetime as dt
import hashlib
import hmac
import json
import os
import re
import sys
import urllib.parse
import urllib.request

ENV = os.environ.get("LS_ENV", "/opt/le-base/.env")
STATE = os.path.expanduser(os.environ.get("LS_STATE", "~/probes/lightsail_credit/state.json"))
INSTANCE = os.environ.get("LS_INSTANCE", "le-base-44")
REGION = os.environ.get("LS_REGION", "us-east-1")
LEVELS = (15.0, 5.0, 0.0)          # пуш при пересечении вниз
RECOVER = 20.0
STEAL_BAD, STEAL_OK = 10.0, 3.0
WHAT_TO_DO = ("Что делать: 1) проверить, кто ест CPU (`top -H`, `[LOOP_LAG] 60s cpu=`); 2) снять лишнее — "
              "пробники/стенды на этой машине, тяжёлые фоновые сканы; 3) если CPU бота стабильно > 30% — "
              "сменить бандл (snapshot → новый инстанс). Справка: память reference-le-base-lightsail-burst-credits.")


def _env(key: str) -> str:
    try:
        for line in open(ENV):
            if line.startswith(key + "="):
                v = line.split("=", 1)[1].strip()
                return re.sub(r"\s+#.*$", "", v).strip("\"'")
    except OSError:
        pass
    return ""


QUIET = "--status" in sys.argv


def tg(text: str) -> bool:
    print(f"{dt.datetime.now(dt.timezone.utc):%Y-%m-%d %H:%M:%S} TG: {text[:300]}")
    tok, chat = _env("TELEGRAM_BOT_TOKEN"), _env("TELEGRAM_CHAT_ID")
    if QUIET or not tok or not chat:
        return False
    data = urllib.parse.urlencode({"chat_id": chat, "text": text[:3900], "disable_web_page_preview": "true"}).encode()
    try:
        urllib.request.urlopen(f"https://api.telegram.org/bot{tok}/sendMessage", data, timeout=20)
        return True
    except Exception as e:                              # noqa: BLE001 — без пуша, но с журналом
        print(f"TG error: {type(e).__name__}")
        return False


def load() -> dict:
    try:
        return json.load(open(STATE))
    except (OSError, ValueError):
        return {}


def save(st: dict) -> None:
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    tmp = STATE + ".tmp"
    json.dump(st, open(tmp, "w"), ensure_ascii=False, indent=1)
    os.replace(tmp, STATE)


# ── API Lightsail (SigV4 на stdlib) ───────────────────────────────────────────────────────────────

def _creds() -> tuple[str, str] | None:
    k, s = os.environ.get("LS_AWS_ACCESS_KEY_ID"), os.environ.get("LS_AWS_SECRET_ACCESS_KEY")
    if k and s:
        return k, s
    cp = configparser.ConfigParser()
    cp.read(os.path.expanduser(os.environ.get("LS_AWS_CREDENTIALS", "~/.aws/credentials")))
    prof = os.environ.get("LS_AWS_PROFILE", "default")
    if cp.has_option(prof, "aws_access_key_id"):
        return cp.get(prof, "aws_access_key_id"), cp.get(prof, "aws_secret_access_key")
    return None


def _sign(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode(), hashlib.sha256).digest()


def lightsail(action: str, payload: dict, creds: tuple[str, str]) -> dict:
    host = f"lightsail.{REGION}.amazonaws.com"
    body = json.dumps(payload).encode()
    now = dt.datetime.now(dt.timezone.utc)
    amz, day = now.strftime("%Y%m%dT%H%M%SZ"), now.strftime("%Y%m%d")
    target = f"Lightsail_20161128.{action}"
    headers = {"content-type": "application/x-amz-json-1.1", "host": host, "x-amz-date": amz, "x-amz-target": target}
    signed = ";".join(sorted(headers))
    canon = "\n".join(["POST", "/", "", "".join(f"{k}:{headers[k]}\n" for k in sorted(headers)), signed,
                       hashlib.sha256(body).hexdigest()])
    scope = f"{day}/{REGION}/lightsail/aws4_request"
    sts = "\n".join(["AWS4-HMAC-SHA256", amz, scope, hashlib.sha256(canon.encode()).hexdigest()])
    k = _sign(_sign(_sign(_sign(("AWS4" + creds[1]).encode(), day), REGION), "lightsail"), "aws4_request")
    sig = hmac.new(k, sts.encode(), hashlib.sha256).hexdigest()
    headers["authorization"] = (f"AWS4-HMAC-SHA256 Credential={creds[0]}/{scope}, SignedHeaders={signed}, "
                                f"Signature={sig}")
    req = urllib.request.Request(f"https://{host}/", body, headers)
    return json.loads(urllib.request.urlopen(req, timeout=20).read())


def burst_series(creds: tuple[str, str], hours: int = 6) -> list[tuple[float, float]]:
    """[(unix, %)] за последние часы, 5-мин точки (минимум за точку)."""
    end = dt.datetime.now(dt.timezone.utc)
    r = lightsail("GetInstanceMetricData", {
        "instanceName": INSTANCE, "metricName": "BurstCapacityPercentage", "period": 300,
        "startTime": int((end - dt.timedelta(hours=hours)).timestamp()), "endTime": int(end.timestamp()),
        "unit": "Percent", "statistics": ["Minimum"]}, creds)
    pts = sorted((float(p["timestamp"]), float(p["minimum"])) for p in r.get("metricData", []))
    return pts


def trend(pts: list[tuple[float, float]]) -> float | None:
    """%/ч по последним 2 ч (МНК); None — мало точек."""
    tail = [p for p in pts if p[0] >= pts[-1][0] - 7200] if pts else []
    if len(tail) < 6:
        return None
    n = len(tail)
    mx = sum(t for t, _ in tail) / n
    my = sum(v for _, v in tail) / n
    den = sum((t - mx) ** 2 for t, _ in tail)
    return (sum((t - mx) * (v - my) for t, v in tail) / den * 3600.0) if den else None


def check_credits(st: dict) -> None:
    creds = _creds()
    if not creds:
        st["api"] = "no-creds"
        return
    try:
        pts = burst_series(creds)
    except Exception as e:                              # noqa: BLE001
        st["api_fail"] = st.get("api_fail", 0) + 1
        print(f"api error: {type(e).__name__}: {str(e)[:160]}")
        if st["api_fail"] == 3:
            tg(f"⚠️ Сторож кредитов {INSTANCE}: API Lightsail не отвечает 3 раза подряд ({type(e).__name__}) — "
               f"слежу только за steal")
        return
    if st.get("api_fail", 0) >= 3:
        tg(f"✅ Сторож кредитов {INSTANCE}: API Lightsail снова отвечает")
    st["api_fail"] = 0
    if not pts:
        print("api: нет точек")
        return
    cur = pts[-1][1]
    slope = trend(pts)
    eta = (f", до нуля ≈{cur / -slope:.1f} ч" if slope is not None and slope < -0.05 and cur > 0 else "")
    tr = f"{slope:+.1f}%/ч" if slope is not None else "?"
    st["credits"], st["credits_trend"] = cur, slope
    print(f"credits={cur:.0f}% trend={tr}{eta}")
    prev_lvl = st.get("level")                      # последний пробитый порог (None — выше всех)
    lvl = next((l for l in reversed(LEVELS) if cur <= l), None)
    if lvl is not None and (prev_lvl is None or lvl < prev_lvl):
        icon = "🔴" if lvl == 0.0 else ("🟠" if lvl <= 5.0 else "🟡")
        head = ("кредиты 0 — CPU срезан до ~30%, бот в ~4 раза медленнее" if lvl == 0.0
                else f"burst-кредиты {cur:.0f}% (порог {lvl:.0f}%)")
        tg(f"{icon} {INSTANCE}: {head}; тренд {tr}{eta}.\n{WHAT_TO_DO}")
        st["level"] = lvl
    elif prev_lvl is not None and cur >= RECOVER:
        tg(f"✅ {INSTANCE}: burst-кредиты восстановились до {cur:.0f}% (тренд {tr})")
        st["level"] = None


# ── steal из /proc/stat (без ключа) ───────────────────────────────────────────────────────────────

def _stat() -> tuple[int, int, int] | None:
    try:
        with open("/proc/stat") as f:
            v = [int(x) for x in f.readline().split()[1:9]]
    except (OSError, ValueError):
        return None
    idle = v[3] + v[4]
    return v[7], sum(v), sum(v) - idle - v[7]          # steal, всего, занято (без steal)


def check_steal(st: dict) -> None:
    cur = _stat()
    if cur is None:
        return
    prev = st.get("stat")
    st["stat"] = list(cur)
    if not prev or cur[1] <= prev[1]:
        return
    tot = cur[1] - prev[1]
    steal = (cur[0] - prev[0]) * 100.0 / tot
    busy = (cur[2] - prev[2]) * 100.0 / tot
    st["steal_hist"] = (st.get("steal_hist", []) + [round(steal, 1)])[-3:]
    print(f"steal={steal:.1f}% busy={busy:.1f}%")
    bad = len(st["steal_hist"]) >= 2 and all(s >= STEAL_BAD for s in st["steal_hist"][-2:])
    if bad and not st.get("steal_alarm"):
        cr = st.get("credits")
        tg(f"🔴 {INSTANCE}: steal {steal:.0f}% два замера подряд (CPU занят {busy:.0f}%) — машину троттлит"
           f"{f'; кредиты {cr:.0f}%' if cr is not None else ''}.\n{WHAT_TO_DO}")
        st["steal_alarm"] = True
    elif st.get("steal_alarm") and steal < STEAL_OK:
        tg(f"✅ {INSTANCE}: steal упал до {steal:.1f}% — троттлинг снят")
        st["steal_alarm"] = False


def main() -> None:
    st = load()
    check_credits(st)
    check_steal(st)
    if not QUIET:
        save(st)


if __name__ == "__main__":
    main()
