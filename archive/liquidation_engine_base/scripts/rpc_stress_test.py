#!/usr/bin/env python3
"""
RPC Stress Test — le-base (Base)

Проверяет все HTTP и WSS эндпоинты из .env:
  1. Latency        — eth_blockNumber × 5 (avg/p50/max/errors)
  2. getLogs range  — ищет макс. диапазон блоков до ошибки
  3. Multicall3     — aggregate3 batch 5/20/50/100 (реальный getUserAccountData)
  4. Concurrency    — 10 параллельных запросов (rate limit detection)
  5. WSS connect    — подключение + N concurrent connections (1/2/3/5)
  6. WSS subscribe  — eth_subscribe("logs") Chainlink feed → ждёт событие 20s

Usage:
  cd liquidation_engine_base
  python scripts/rpc_stress_test.py             # полный тест
  python scripts/rpc_stress_test.py --quick     # без бинарного поиска getLogs и WSS subscribe
  python scripts/rpc_stress_test.py --http-only
  python scripts/rpc_stress_test.py --wss-only
"""

import argparse
import asyncio
import json
import os
import re
import sys
import time
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path

# ── Load .env ──────────────────────────────────────────────────────────────────
_env_path = Path(__file__).parent.parent / ".env"
if _env_path.exists():
    try:
        from dotenv import load_dotenv
        load_dotenv(_env_path)
    except ImportError:
        pass

import requests
from eth_abi import encode as _abi_encode

# ── On-chain addresses (Base) ──────────────────────────────────────────────────
# FIX 2026-08-11: this file was forked from the Arbitrum version with its addresses
# untouched — AAVE_DATA_PROV pointed at Arbitrum's DataProvider (no code on Base,
# every multicall probe would have silently tested against a dead target) and
# WETH_FEED_PROXY was the EACAggregatorProxy address, which never emits
# AnswerUpdated (see services/chainlink_aggregators.py — the event comes from the
# resolved aggregator). WETH_FEED_AGGREGATOR below is resolved dynamically at
# startup (see _resolve_weth_aggregator()); the literal here is just the fallback
# if resolution fails before the first provider answers.
MULTICALL3         = "0xcA11bde05977b3631167028862bE2a173976CA11"
AAVE_DATA_PROV     = "0x0F43731EB8d45A581f4a36DD74F5f358bc90C73A"  # config.AAVE_DATA_PROVIDER (Base)
WETH_FEED_PROXY    = "0x9dA00D23465282005DB222a441a663eE7B9dfCc8"  # config.CHAINLINK_FEEDS["WETH"] proxy
WETH_FEED_AGGREGATOR = WETH_FEED_PROXY  # overwritten by _resolve_weth_aggregator() if it succeeds
ANSWER_UPDATED     = "0x0559884fd3a460db3073b7fc896cc77986f16e378210ded43186175bf646fc5f"
TEST_ADDR          = "0x5c5bED53d78b7Cb9206684a6d396938508a5ffc0"

_AGGREGATOR_ABI_SELECTOR = "0x245a7bfc"  # aggregator() — EACAggregatorProxy


def _resolve_weth_aggregator(candidate_urls: list[str]) -> str:
    """Resolve WETH_FEED_PROXY.aggregator() so getLogs tests filter on the address
    that actually emits AnswerUpdated, not the proxy (see module header)."""
    for url in candidate_urls:
        try:
            r = _post(url, "eth_call", [{"to": WETH_FEED_PROXY, "data": _AGGREGATOR_ABI_SELECTOR}, "latest"], 6.0)
            result = r.get("result")
            if result and int(result, 16) != 0:
                return "0x" + result[-40:]
        except Exception:
            continue
    return WETH_FEED_PROXY

# getUserAccountData(address) calldata
_CALLDATA = bytes.fromhex("bf92857c") + bytes(12) + bytes.fromhex(TEST_ADDR[2:])

# ── Tee: stdout → terminal (color) + file (plain) ─────────────────────────────
_ANSI_RE = re.compile(r"\033\[[0-9;]*m")

class _Tee:
    def __init__(self, file):
        self._terminal = sys.__stdout__
        self._file     = file

    def write(self, data):
        self._terminal.write(data)
        self._file.write(_ANSI_RE.sub("", data))

    def flush(self):
        self._terminal.flush()
        self._file.flush()

    def fileno(self):
        return self._terminal.fileno()

# ── Terminal colors ────────────────────────────────────────────────────────────
def _c(text, code): return f"\033[{code}m{text}\033[0m"
OK   = lambda s: _c(s, "32")
WARN = lambda s: _c(s, "33")
FAIL = lambda s: _c(s, "31")
BOLD = lambda s: _c(s, "1")
DIM  = lambda s: _c(s, "2")

# ── Low-level RPC ──────────────────────────────────────────────────────────────

def _extra_headers(url: str) -> dict:
    """Автоматически добавляет нужные заголовки для провайдеров с header-based auth."""
    h = {}
    # Tatum передаёт API ключ в x-api-key заголовке
    if "tatum.io" in url:
        key = os.getenv("TATUM_API_KEY", "")
        if key:
            h["x-api-key"] = key
    return h


def _post(url: str, method: str, params: list, timeout: float = 6.0) -> dict:
    body = json.dumps({"jsonrpc": "2.0", "method": method, "params": params, "id": 1})
    headers = {"Content-Type": "application/json", **_extra_headers(url)}
    r = requests.post(url, data=body, headers=headers, timeout=timeout)
    return r.json()


def _block_number(url: str) -> int | None:
    try:
        r = _post(url, "eth_blockNumber", [], 5.0)
        v = r.get("result")
        return int(v, 16) if v else None
    except Exception:
        return None

# ── Test 1: Latency ────────────────────────────────────────────────────────────

def test_latency(url: str, n: int = 5) -> dict:
    times, errors = [], 0
    for _ in range(n):
        t0 = time.perf_counter()
        try:
            r = _post(url, "eth_blockNumber", [], 5.0)
            ms = (time.perf_counter() - t0) * 1000
            if "result" in r:
                times.append(ms)
            elif "error" in r:
                code = r["error"].get("code", "?")
                msg  = r["error"].get("message", "")[:50]
                times.append(ms)   # RTT valido anche con errore
                errors += 1
        except requests.Timeout:
            errors += 1
        except Exception:
            errors += 1
    if not times:
        return {"ok": False, "errors": errors}
    times.sort()
    return {
        "ok": True,
        "avg": sum(times) / len(times),
        "p50": times[len(times) // 2],
        "min": times[0],
        "max": times[-1],
        "errors": errors,
    }

# ── Test 2: getLogs range (binary search) ─────────────────────────────────────

def test_getlogs(url: str, current_block: int, quick: bool = False) -> dict:
    candidates = [100, 1_000, 5_000, 10_000, 50_000, 100_000, 500_000] if not quick \
                 else [100, 1_000, 10_000, 50_000]
    last_ok, first_fail, fail_msg = 0, None, ""

    for r in candidates:
        from_block = max(1, current_block - r)
        try:
            resp = _post(url, "eth_getLogs", [{
                "fromBlock": hex(from_block),
                "toBlock":   hex(current_block),
                "address":   WETH_FEED_AGGREGATOR,
                "topics":    [ANSWER_UPDATED],
            }], timeout=12.0)
            if "error" in resp:
                code = resp["error"].get("code", "")
                msg  = resp["error"].get("message", str(resp["error"]))[:80]
                first_fail, fail_msg = r, f"[{code}] {msg}"
                break
            last_ok = r
        except requests.Timeout:
            first_fail, fail_msg = r, "timeout"
            break
        except Exception as e:
            first_fail, fail_msg = r, str(e)[:60]
            break

    return {"last_ok": last_ok, "first_fail": first_fail, "fail_msg": fail_msg}

# ── Test 3: Multicall3 aggregate3 ─────────────────────────────────────────────

def _build_aggregate3(n: int) -> str:
    """Encode aggregate3(Call3[] calls) для n копий getUserAccountData."""
    calls = [(AAVE_DATA_PROV, True, _CALLDATA)] * n
    encoded = _abi_encode(["(address,bool,bytes)[]"], [calls])
    return "0x82ad56cb" + encoded.hex()


def test_multicall(url: str, batch_sizes: list, block: int) -> dict:
    results = {}
    for n in batch_sizes:
        data = _build_aggregate3(n)
        try:
            r = _post(url, "eth_call", [{"to": MULTICALL3, "data": data}, hex(block)], 12.0)
            if "error" in r:
                code = r["error"].get("code", "?")
                msg  = r["error"].get("message", "")[:50]
                results[n] = {"ok": False, "err": f"[{code}] {msg}"}
            elif r.get("result") and len(r["result"]) > 10:
                results[n] = {"ok": True}
            else:
                results[n] = {"ok": False, "err": "empty/null result"}
        except Exception as e:
            results[n] = {"ok": False, "err": str(e)[:50]}
    return results

# ── Test 4: Concurrency ────────────────────────────────────────────────────────

def test_concurrent(url: str, n: int = 10) -> dict:
    def _call():
        t0 = time.perf_counter()
        try:
            r = _post(url, "eth_blockNumber", [], 5.0)
            ok  = "result" in r
            err = r.get("error", {}).get("message", "")[:40] if not ok else ""
            return ok, (time.perf_counter() - t0) * 1000, err
        except Exception as e:
            return False, (time.perf_counter() - t0) * 1000, str(e)[:40]

    with ThreadPoolExecutor(max_workers=n) as ex:
        res = list(as_completed([ex.submit(_call) for _ in range(n)]))
    res = [r.result() for r in res]

    ok_times = sorted(r[1] for r in res if r[0])
    errors   = list(set(r[2] for r in res if not r[0]))
    return {
        "ok": len(ok_times),
        "fail": n - len(ok_times),
        "p50": ok_times[len(ok_times) // 2] if ok_times else None,
        "max": ok_times[-1] if ok_times else None,
        "errors": errors[:3],
    }

# ── Test 5+6: WSS ─────────────────────────────────────────────────────────────

async def _wss_call(url: str, timeout: float = 6.0) -> tuple[bool, float, str]:
    """Одно подключение: connect → eth_blockNumber → close."""
    import websockets
    t0 = time.perf_counter()
    try:
        async with websockets.connect(url, open_timeout=timeout, close_timeout=2.0) as ws:
            await ws.send(json.dumps(
                {"jsonrpc": "2.0", "method": "eth_blockNumber", "params": [], "id": 1}
            ))
            msg = json.loads(await asyncio.wait_for(ws.recv(), timeout))
            ms = (time.perf_counter() - t0) * 1000
            if "result" in msg:
                return True, ms, ""
            return False, ms, str(msg.get("error", msg))[:60]
    except Exception as e:
        return False, (time.perf_counter() - t0) * 1000, str(e)[:60]


async def _wss_concurrent(url: str, n: int) -> dict:
    """Открываем n соединений одновременно."""
    results = await asyncio.gather(
        *[_wss_call(url, 8.0) for _ in range(n)],
        return_exceptions=True
    )
    ok = 0
    errs = []
    for r in results:
        if isinstance(r, Exception):
            errs.append(str(r)[:50])
        elif r[0]:
            ok += 1
        else:
            errs.append(r[2])
    return {"ok": ok, "fail": n - ok, "errors": list(set(errs))[:2]}


async def _wss_subscribe(url: str, timeout: float = 20.0) -> dict:
    """eth_subscribe("logs") → ждём реальное Chainlink событие."""
    import websockets
    try:
        async with websockets.connect(url, open_timeout=6.0, close_timeout=2.0) as ws:
            await ws.send(json.dumps({
                "jsonrpc": "2.0", "id": 1, "method": "eth_subscribe",
                "params": ["logs", {"address": WETH_FEED_AGGREGATOR, "topics": [ANSWER_UPDATED]}],
            }))
            first = json.loads(await asyncio.wait_for(ws.recv(), 6.0))
            if "error" in first:
                return {"ok": False, "err": str(first["error"])[:80]}
            sub_id = first.get("result", "?")
            t0 = time.time()
            while time.time() - t0 < timeout:
                try:
                    raw = await asyncio.wait_for(ws.recv(), min(5.0, timeout))
                    msg = json.loads(raw)
                    if msg.get("method") == "eth_subscription":
                        return {"ok": True, "event": True, "wait_s": round(time.time() - t0, 1), "sub_id": sub_id}
                except asyncio.TimeoutError:
                    continue
            return {"ok": True, "event": False, "wait_s": timeout, "note": "no oracle update in window", "sub_id": sub_id}
    except Exception as e:
        return {"ok": False, "err": str(e)[:80]}


def run_wss(url: str, quick: bool) -> dict:
    loop = asyncio.new_event_loop()
    try:
        conn = {}
        for n in ([1, 2, 3, 5] if not quick else [1, 2, 5]):
            r = loop.run_until_complete(_wss_concurrent(url, n))
            conn[n] = r
            if r["fail"] > 0:
                break
        sub = loop.run_until_complete(_wss_subscribe(url, 20.0)) if not quick else {}
        return {"conn": conn, "sub": sub}
    finally:
        loop.close()

# ── Providers list ─────────────────────────────────────────────────────────────

_ALCHEMY_BASE_KEY = os.getenv("ALCHEMY_BASE_KEY", "CacAagIP3yoKzh8d2Px-Y")  # le-base/research/census/rpc_pool.py — pending .env confirmation


def http_providers() -> list[tuple[str, str, bool]]:
    """(name, url, is_sequencer)"""
    # le-base Phase 6.5 (2026-08-11 session): full re-pass. Candidate list widened
    # beyond the original précheck set (Lava/Tenderly/AllThatNode/etc. were never
    # actually verified reachable on Base — this run is what verifies or kills them)
    # and beyond public-only (Alchemy paid key added under its intended roles:
    # RPC_RECEIPT / WS_ORACLE / RPC_FLASHBLOCKS_PRECONF, per user decision 2026-08-11).
    raw = [
        # ── Execution / broadcast ─────────────────────────────────────────────
        ("base-CDN",        os.getenv("RPC_NATIVE",        "https://mainnet.base.org"), False),
        ("base-sequencer",  os.getenv("RPC_EXEC_PRIMARY",  ""), True),
        ("warm(llamarpc)",  os.getenv("RPC_WARM",          "https://base.llamarpc.com"), False),
        ("Alchemy-RECEIPT", os.getenv("RPC_RECEIPT", f"https://base-mainnet.g.alchemy.com/v2/{_ALCHEMY_BASE_KEY}"), False),
        # ── Бесплатные без ключа (пулы) ──────────────────────────────────────
        ("Lava",            os.getenv("RPC_LAVA",          "https://base.lava.build"), False),
        ("Tenderly",        os.getenv("RPC_TENDERLY",      "https://base.gateway.tenderly.co"), False),
        ("publicnode",      os.getenv("RPC_PUBLICNODE",    "https://base-rpc.publicnode.com"), False),
        ("blastapi",        os.getenv("RPC_BLASTAPI",      "https://base-mainnet.public.blastapi.io"), False),
        ("nodies",          os.getenv("RPC_NODIES",        ""), False),  # no known public Base URL
        ("Pocket",          os.getenv("RPC_POCKET",        ""), False),  # no known public Base URL
        ("dRPC-pub",        os.getenv("RPC_DRPC",          "https://base.drpc.org"), False),
        ("1rpc",            os.getenv("RPC_1RPC",          "https://1rpc.io/base"), False),
        ("Ankr",            os.getenv("RPC_ANKR",          "https://rpc.ankr.com/base"), False),
        ("meowrpc",         os.getenv("RPC_MEOWRPC",       "https://base.meowrpc.com"), False),
        ("BlockPI",         os.getenv("RPC_BLOCKPI",       "https://base.blockpi.network/v1/rpc/public"), False),
        ("Omniatech",       os.getenv("RPC_OMNIA",         "https://endpoints.omniatech.io/v1/base/mainnet/public"), False),
        ("Thirdweb",        os.getenv("RPC_THIRDWEB",      "https://base.rpc.thirdweb.com"), False),
        ("Thirdweb-key",    os.getenv("RPC_THIRDWEB_KEYED", ""), False),  # FIX 2026-08-12: missing entirely — provisioned in fourth wave (config.py) but never added here, so no run (dev, direct-EC2, or proxy) ever tested it
        ("TheRPC",          os.getenv("RPC_THERPC",        ""), False),  # no known public Base URL
        ("BlockReq",        os.getenv("RPC_BLOCKREQ",      ""), False),  # no known public Base URL
        ("Zan",             os.getenv("RPC_ZAN",           "https://api.zan.top/base-mainnet"), False),
        # ── Бесплатные с ключом (постоянный план — только если реально задан) ─
        ("AllThatNode",     os.getenv("RPC_ALLTHATNODE",   ""), False),
        ("GetBlock",        os.getenv("RPC_GETBLOCK",      ""), False),
        ("Infura",          os.getenv("RPC_INFURA",        ""), False),
        ("Nodereal",        os.getenv("RPC_NODEREAL",      ""), False),
        ("QuickNode",       os.getenv("RPC_QUICKNODE",     ""), False),
        ("Dwellir",         os.getenv("RPC_DWELLIR",       ""), False),
        ("Chainstack",      os.getenv("RPC_CHAINSTACK",    ""), False),
        ("dRPC-key",        os.getenv("RPC_DRPC_KEY",      ""), False),
        # ── UNUSABLE on Arbitrum, re-tested for Base rather than assumed ──────
        ("Tatum",           os.getenv("RPC_TATUM",         ""), False),
    ]
    return [(n, u, s) for n, u, s in raw if u]


def wss_providers() -> list[tuple[str, str]]:
    raw = [
        # ── WS oracle (Alchemy = intended primary, per 2026-08-11 decision) ───
        ("WS_ORACLE (Alchemy)",     os.getenv("WS_ORACLE", f"wss://base-mainnet.g.alchemy.com/v2/{_ALCHEMY_BASE_KEY}")),
        ("WS_ORACLE_FALLBACK",      os.getenv("WS_ORACLE_FALLBACK", "")),
        # ── Broadcast WSS ──────────────────────────────────────────────────────
        ("WSS_EXEC (Chainstack)",   os.getenv("WSS_EXEC",           "")),
        ("WSS_EXEC_ALT (QN)",       os.getenv("WSS_QUICKNODE",      "")),
        # ── Дополнительные бесплатные WSS кандидаты ────────────────────────────
        ("publicnode-WSS",          "wss://base-rpc.publicnode.com"),
        ("dRPC-pub-WSS",            "wss://base.drpc.org"),
        ("Dwellir-WSS",             os.getenv("WSS_DWELLIR",        "")),
        ("Chainstack-WSS",          os.getenv("WSS_CHAINSTACK",     "")),
        ("dRPC-key-WSS",            os.getenv("WSS_DRPC_KEY",       "")),
    ]
    return [(n, u) for n, u in raw if u]

# ── Print helpers ──────────────────────────────────────────────────────────────

def _sep():
    print(BOLD("─" * 70))

def _header(title: str):
    print(f"\n{BOLD('═' * 70)}")
    print(BOLD(f"  {title}"))
    print(BOLD('═' * 70))


def _fmt_lat(d: dict) -> str:
    if not d.get("ok"):
        return FAIL("UNREACHABLE")
    s = f"avg={d['avg']:.0f}ms  p50={d['p50']:.0f}ms  max={d['max']:.0f}ms"
    if d["errors"]:
        s += WARN(f"  [{d['errors']} err/5]")
    return s


def _fmt_logs(d: dict) -> str:
    if not d:
        return DIM("skipped")
    if d["last_ok"] == 0:
        return FAIL(f"broken — {d['fail_msg']}")
    s = OK(f"max {d['last_ok']:,} blk")
    if d["first_fail"]:
        s += FAIL(f"  ✗ {d['first_fail']:,}: {d['fail_msg'][:60]}")
    return s


def _fmt_mc(d: dict) -> str:
    if not d:
        return DIM("skipped")
    parts = []
    for n, r in sorted(d.items()):
        if r["ok"]:
            parts.append(OK(f"×{n}✓"))
        else:
            parts.append(FAIL(f"×{n}✗") + DIM(f"({r['err'][:25]})"))
    return "  ".join(parts)


def _fmt_conc(d: dict) -> str:
    if not d:
        return DIM("skipped")
    ok, fail = d["ok"], d["fail"]
    total = ok + fail
    s = (OK if ok == total else WARN)(f"{ok}/{total}")
    if d["p50"]:
        s += f"  p50={d['p50']:.0f}ms  max={d['max']:.0f}ms"
    if d["errors"]:
        s += FAIL(f"  {d['errors'][0][:40]}")
    return s

# ── Main ──────────────────────────────────────────────────────────────────────

def main():
    ap = argparse.ArgumentParser(description="RPC Stress Test V3")
    ap.add_argument("--quick",     action="store_true", help="Skip binary search getLogs + WSS subscribe")
    ap.add_argument("--http-only", action="store_true")
    ap.add_argument("--wss-only",  action="store_true")
    args = ap.parse_args()

    # ── Output file setup ─────────────────────────────────────────────────────
    _results_dir = Path(__file__).parent / "results_rpc_stress_test"
    _results_dir.mkdir(exist_ok=True)
    _ts       = datetime.now().strftime("%Y-%m-%d_%H-%M")
    _mode_tag = "quick" if args.quick else "full"
    _out_path = _results_dir / f"{_ts}_{_mode_tag}.txt"
    _out_file = open(_out_path, "w", encoding="utf-8")
    sys.stdout = _Tee(_out_file)

    hproviders = http_providers()
    wproviders = wss_providers()
    mode_str   = "quick" if args.quick else "full"

    print(BOLD(f"\n{'═'*70}"))
    print(BOLD(f"  RPC Stress Test — Liquidation Engine V3  [{mode_str}]"))
    print(BOLD(f"  {len(hproviders)} HTTP  {len(wproviders)} WSS"))
    print(BOLD(f"{'═'*70}"))

    # Determine current block
    current_block = None
    for _, url, _ in hproviders:
        current_block = _block_number(url)
        if current_block:
            break
    if not current_block:
        print(FAIL("ERROR: не удалось получить номер блока ни от одного провайдера"))
        sys.exit(1)
    print(f"\n  Current block: {current_block:,}\n")

    global WETH_FEED_AGGREGATOR
    WETH_FEED_AGGREGATOR = _resolve_weth_aggregator([u for _, u, is_seq in hproviders if not is_seq])
    if WETH_FEED_AGGREGATOR.lower() == WETH_FEED_PROXY.lower():
        print(WARN(f"  WARNING: WETH aggregator() resolution failed — getLogs test "
                    f"falls back to the PROXY address, which emits no AnswerUpdated "
                    f"(see services/chainlink_aggregators.py). getLogs results below "
                    f"are range-limit-only, not a real event-presence check.\n"))
    else:
        print(DIM(f"  WETH aggregator resolved: {WETH_FEED_AGGREGATOR}\n"))

    BATCH_SIZES = [5, 20, 50, 100] if not args.quick else [5, 20, 50]

    # ── HTTP ─────────────────────────────────────────────────────────────────
    if not args.wss_only:
        _header("HTTP Providers")

        # Column widths
        W_NAME = max(len(n) for n, _, _ in hproviders) + 2

        for name, url, is_seq in hproviders:
            print(f"\n{BOLD(name.ljust(W_NAME))}  {DIM(url[:55])}")

            lat  = test_latency(url)
            logs = ({} if is_seq else test_getlogs(url, current_block, quick=args.quick))
            mc   = ({} if is_seq else test_multicall(url, BATCH_SIZES, current_block))
            conc = test_concurrent(url)

            tag = DIM("[sequencer — TX only]") if is_seq else ""

            print(f"  {'Latency':12s} {_fmt_lat(lat)}  {tag}")
            if not is_seq:
                print(f"  {'getLogs':12s} {_fmt_logs(logs)}")
                print(f"  {'Multicall3':12s} {_fmt_mc(mc)}")
            print(f"  {'Concurrent':12s} {_fmt_conc(conc)}")

    # ── WSS ──────────────────────────────────────────────────────────────────
    if not args.http_only:
        _header("WSS Providers")

        for name, url in wproviders:
            print(f"\n{BOLD(name)}  {DIM(url[:55])}")
            r = run_wss(url, quick=args.quick)

            # Concurrent connections
            conn = r["conn"]
            max_ok_n = 0
            for n in sorted(conn):
                cr = conn[n]
                if cr["ok"] == n:
                    max_ok_n = n
                    status = OK(f"{n}/{n} ok")
                elif cr["ok"] > 0:
                    status = WARN(f"{cr['ok']}/{n} ok")
                else:
                    status = FAIL(f"0/{n}")
                errs = f"  [{', '.join(cr['errors'][:2])}]" if cr["errors"] else ""
                print(f"  {n} concurrent:  {status}{errs}")

            # Subscribe
            sub = r.get("sub", {})
            if sub:
                if not sub.get("ok"):
                    print(f"  eth_subscribe: {FAIL('FAILED')}  {sub.get('err','')}")
                elif sub.get("event"):
                    print(f"  eth_subscribe: {OK('✓ event received')}  wait={sub['wait_s']}s  sub_id={sub['sub_id'][:14]}…")
                else:
                    note = sub.get("note", "")
                    print(f"  eth_subscribe: {WARN('subscribed, no event')}  ({note})")
            else:
                print(f"  eth_subscribe: {DIM('skipped (--quick)')}")

    # ── Итоги ─────────────────────────────────────────────────────────────────
    _header("Что важно для V3")
    lines = [
        ("getLogs ≥50k блоков",   "oracle_logs_loop + oracle_tx_worker: тест getLogs range"),
        ("Multicall3 ×50",        "attack_window_refresh_worker: 15-batch aggregate3"),
        ("Concurrent 10",         "cold pool 3 req/s: пиковая параллельность breakdown"),
        ("WSS 5 concurrent",      "price_feed_loop + price_worker + borrow/burn/uniswap"),
        ("eth_subscribe + event", "price_feed_loop: inline _scan_watchlist → fire"),
    ]
    for what, why in lines:
        print(f"  {BOLD(what):30s}  {DIM(why)}")
    print()

    # ── Save results ──────────────────────────────────────────────────────────
    sys.stdout = sys.__stdout__
    _out_file.close()
    print(f"\n  Results saved → {_out_path}")


if __name__ == "__main__":
    main()
