"""С4a: разбор итога denim_smoke.py для раннера prod_probe_run.sh (системный python3, без движка)."""
import json
import sys

d = json.load(open(sys.argv[1]))
st, lag = d["stats"], d.get("head_lag_ms") or {}
print(f"C4a смоук Sepolia: {d['wall_s'] / 60:.1f} мин, CPU {d['cpu_pct']}% ({d['cpu_s']} с)")
print(f"переключение по метке: {d['switch_after_s']} с (план {d['switch_planned_s']:.0f})")
print(f"заголовок − timestampMs, мс: p10 {lag.get('p10')} p50 {lag.get('p50')} p90 {lag.get('p90')} "
      f"p99 {lag.get('p99')} max {lag.get('max')} (n={lag.get('n')})")
print(f"heads={st['heads']} logs={st['logs']} dark={st['logs_dark']} reconn={st['reconnects']} gaps={st['gaps']} "
      f"rechecks={st.get('rechecks')} catchup_logs={st['catchup_logs']} err={st['errors']}")
print(f"полнота {d['got_logs']}/{d['ref_logs']} (пропуск {d['missing']}, лишних {d['extra']}), "
      f"порядок нарушен {d['order_bad']}; дочитки {d['catchups']}")
if d.get("missing_blocks"):
    print("пропуски по блокам:", d["missing_blocks"])
