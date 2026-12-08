"""Приёмка S8 (17.10): локальный HF под ценой transmit против eth_call пула на живой книге.

Книга (снимок) → голова; опорные цены на блоке книги; для каждого фида — сдвиги ответа ±1 / 5 / 20% и все фиды сразу
−10%: HF всех позиций книги локально (`Detector._local`) и тем же eth_call, что у S3 (`predict`). Печать: max |Δ| / HF,
расхождения «HF < 1» (лок ≠ пул), время локального расчёта. Только чтение.

    python -m triggers.chainlink_ocr.local_check --snap /tmp/lc_book.json.gz
"""
from __future__ import annotations

import argparse
import time
from pathlib import Path

from adapters.aave_v3 import hf as H
from adapters.aave_v3.book import Book
from core import config
from triggers.chainlink_ocr.decode import Transmit
from triggers.chainlink_ocr.detect import Detection, Detector

SHOCKS = (-0.20, -0.05, -0.01, 0.01, 0.05, 0.20)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--network", default="gnosis")
    ap.add_argument("--snap", default="")
    a = ap.parse_args()
    net = config.load(a.network)
    book = Book(net, snap_path=Path(a.snap) if a.snap else None, log=lambda m: None)
    book.sync()
    det = Detector(net, book, log=print, timeout=30)
    blk = book.block
    ref = det.refresh_ref(blk)
    ts = int(book.read.get_block(blk).unwrap()["timestamp"], 16) + int(net.block_s)
    pos = sorted(book.positions.values(), key=lambda p: p.hf)
    users = [p.user for p in pos]
    print(f"книга @ {blk:,}: позиций {len(pos)}, кандидатов {len(book.candidates())}; ref: {len(ref.prices)} цен, "
          f"{len(ref.answers)} фидов, {len(ref.caps)} cap")
    cases = [(f"{net.feeds.get(g, g[:10])} {s:+.0%}", [Transmit("chk", g, int(ans * (1 + s)), 0, "chk", 0, 0)])
             for g, ans in sorted(ref.answers.items()) for s in SHOCKS]
    cases.append(("все −10%", [Transmit("chk", g, int(ans * 0.9), 0, "chk", i, 0)
                               for i, (g, ans) in enumerate(sorted(ref.answers.items()))]))
    worst, bad, ms_all = 0.0, 0, []
    for name, trs in cases:
        d = Detection(blk + 1, ts, trs)
        t0 = time.perf_counter()
        assert det._local(d, pos, trs), "локальный путь не включился"
        ms_all.append((time.perf_counter() - t0) * 1000)
        pred = det.predict(users, trs, blk, ts, blk + 1)
        err, mism, h_l, h_p = 0.0, [], 0, 0
        for u, (_, b, h) in pred.items():
            hl = d.hf_local[u]
            if 0 < h < H.MAX_U256 and hl < H.MAX_U256:
                err = max(err, abs(hl - h) / h)
            lo, po = bool(b) and hl < H.WAD, bool(b) and h < H.WAD
            h_l += lo
            h_p += po
            if lo != po:
                mism.append(f"{u[:10]} лок {hl / H.WAD:.8f} пул {h / H.WAD:.8f}")
        worst, bad = max(worst, err), bad + len(mism)
        print(f"  {name:<14} HF<1 лок {h_l:>3} пул {h_p:>3}  max|Δ|/HF {err:.2e}  лок {ms_all[-1]:.1f} мс"
              + (f"  ✗ {'; '.join(mism[:3])}" if mism else ""))
    ms_all.sort()
    print(f"ИТОГ: сценариев {len(cases)}, max |Δ|/HF {worst:.2e}, расхождений «HF < 1» {bad}, "
          f"локально p50 {ms_all[len(ms_all) // 2]:.1f} мс / max {ms_all[-1]:.1f} мс на {len(pos)} позиций → "
          f"{'PASS' if bad == 0 and worst < 1e-6 else 'FAIL'}")


if __name__ == "__main__":
    main()
