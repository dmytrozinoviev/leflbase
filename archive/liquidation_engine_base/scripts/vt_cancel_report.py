"""Разбор vt_cancel_probe.py: строка вердикта на каждый прогон."""
import json
import sys

for line in open(sys.argv[1]):
    r = json.loads(line)
    print(f"{r.get('verdict')}: nonce {r.get('nonce')} → {r.get('nonce_after')}; отмена tx={r.get('cancel_sent')} "
          f"блок {r.get('cancel_block')} (условие исходной ≥ {r.get('lo')}), через {r.get('cancel_after_s')} с; "
          f"исходная легла: {r.get('orig_landed')}")
