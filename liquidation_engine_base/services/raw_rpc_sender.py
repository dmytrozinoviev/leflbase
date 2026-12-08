"""
Raw JSON-RPC sender — Stage 17 latency optimization.

Replaces web3.py's send_raw_transaction() with a direct HTTP POST, bypassing:
  - web3 middleware stack
  - ABI/type encoding overhead
  - response object wrapping

Saves ~15-20 ms per send call.

Key design decisions:
  - One persistent requests.Session per RPC URL (Connection: keep-alive, TCP reuse)
  - JSON payload pre-serialized to bytes (avoids json.dumps per call in session.post)
  - Timeout ≤ 300 ms (aggressive — fail fast on slow RPC rather than hold the hot path)
  - No retries — latency is critical; a failed send falls back gracefully
"""

import json
import time
import threading
from typing import Optional

import requests
from requests.adapters import HTTPAdapter
from hexbytes import HexBytes
from cache import rpc_usage_tracker as _rpc_track

# ── Constants ──────────────────────────────────────────────────────────────────

# 800ms: sequencer under load during price-drop events returns hash in 300-600ms.
# With 300ms (old) we timed out before getting the hash → all_endpoints_no_hash,
# even though the TX was already queued at the sequencer. Ohio→sequencer RTT = ~2ms,
# so 800ms gives ~798ms of buffer for sequencer response without blocking the hot path.
DEFAULT_TIMEOUT_SEC: float = 0.8
_HEADERS: dict = {"Content-Type": "application/json"}

# ── Session pool ───────────────────────────────────────────────────────────────

_sessions: dict[str, requests.Session] = {}
_sessions_lock: threading.Lock = threading.Lock()

# ── Last ping RTT per URL (updated by keepalive loop) ─────────────────────────
# Used to estimate "our send contribution" vs "sequencer processing contribution".
# last_ping_rtt_ms[url] ≈ 2 × one-way latency to that endpoint (Ohio→seq ≈ 4ms).
# If to_headers_ms >> last_ping_rtt_ms → sequencer is slow, not our connection.
_ping_rtt: dict[str, float] = {}  # url → last ping round-trip ms
_ping_lock: threading.Lock = threading.Lock()

# BUG-58-3 fix: track seq_est alerts to rate-limit TG notifications (max 1/60s per host).
_seq_est_alerts: dict[str, float] = {}  # host → last alert timestamp
_SEQ_EST_ALERT_MS: float = 100.0        # threshold: seq_est > 100ms = sequencer congested


def _get_session(url: str) -> requests.Session:
    with _sessions_lock:
        if url not in _sessions:
            s = requests.Session()
            # FIX-PROLIV-DIAG-5 (2026-05-23): pool_maxsize 4 → 16. В проливе наблюдали
            # conn_rtt 86-1682ms при норме 2-13ms (TLS handshake 477ms). С max 4
            # connections и параллельным fire 4+ TX одновременно — пятый+ запрос
            # форсирует новое TCP+TLS, отсюда conn_rtt thrashing. 16 даёт буфер на
            # multi-borrower burst (Phase 1 + Phase 2 + main loop + execution_worker)
            # без вытеснения warm-соединений.
            # pool_connections=2 — на случай если урл резолвится в две IP (анти-DNS race).
            s.mount("https://", HTTPAdapter(
                pool_connections=2,
                pool_maxsize=16,
                max_retries=0,      # no retries — latency is critical
            ))
            s.mount("http://", HTTPAdapter(
                pool_connections=2,
                pool_maxsize=16,
                max_retries=0,
            ))
            _sessions[url] = s
        return _sessions[url]


# ── Public API ─────────────────────────────────────────────────────────────────

def send_raw_transaction(
    url: str,
    raw_tx: bytes,
    timeout: float = DEFAULT_TIMEOUT_SEC,
) -> HexBytes:
    """
    Send a signed raw transaction via direct JSON-RPC POST.

    Returns tx hash as bytes (compatible with web3's wait_for_transaction_receipt).
    Raises ValueError on RPC error, requests.RequestException on network error.

    ~15-20 ms faster than web3.eth.send_raw_transaction because:
      - persistent session (no TCP handshake)
      - pre-serialized JSON payload (no per-call json.dumps in requests internals)
      - no web3 middleware traversal
      - no response object wrapping
    """
    hex_tx  = "0x" + raw_tx.hex()
    payload = json.dumps({
        "jsonrpc": "2.0",
        "method":  "eth_sendRawTransaction",
        "params":  [hex_tx],
        "id":      1,
    }).encode()

    session = _get_session(url)

    # ── Split-timing: measure when server STARTS responding vs when body arrives.
    # to_headers_ms ≈ our_send_time + sequencer_processing + first_byte_back.
    # For Ohio (2ms RTT warm): to_headers_ms ~4ms = sequencer instant.
    # If to_headers_ms ~300ms = sequencer is slow/congested, not our connection.
    # body_ms is near-zero (tx hash is ~70 bytes).
    t0 = time.perf_counter()
    resp = session.post(url, data=payload, headers=_HEADERS, timeout=timeout, stream=True)
    t_headers = time.perf_counter()

    try:
        resp.raise_for_status()
        data = resp.json()   # reads tiny body (~70 bytes) — near-zero time
    except requests.HTTPError:
        # BUG-62-3 fix: consume body on HTTP error so urllib3 returns connection to pool.
        # With stream=True, unconsumed body = TCP socket closed (not returned to pool) →
        # next request pays full TCP reconnect cost (~5-15ms). Rare but hits during congestion.
        try:
            _ = resp.content
        except Exception:
            pass
        raise
    finally:
        resp.close()         # release connection back to pool (required with stream=True)

    t_body = time.perf_counter()
    to_headers_ms = (t_headers - t0) * 1000
    total_ms      = (t_body - t0) * 1000

    if total_ms > 30:
        # Split breakdown: to_headers = our_send + sequencer_processing + their_response_start.
        # conn_rtt = last keepalive ping RTT to this URL (≈ our round-trip latency, no processing).
        # seq_est  = to_headers - conn_rtt ≈ how long sequencer spent in its queue/processing.
        # Example: to_headers=380ms, conn_rtt=4ms → seq_est=376ms (sequencer was slow, not us).
        # Example: to_headers=6ms,   conn_rtt=4ms → seq_est=2ms   (everything fast).
        # BROADCAST P2 #9 (2026-05-31): only derive seq_est when we actually have a conn_rtt
        # for this URL. The sequencer intake endpoint may reject read pings (eth_blockNumber),
        # so _ping_rtt[sequencer] is never set → the old `.get(url, 0.0)` made conn_rtt=0 →
        # seq_est=to_headers, falsely blaming the sequencer for congestion. .get(url) returns
        # None when never successfully pinged → we print seq_est=n/a instead of a bogus number.
        with _ping_lock:
            conn_rtt = _ping_rtt.get(url)
        host = url.split("/")[2][:30] if "/" in url else url[:30]
        if conn_rtt is None:
            conn_str, seq_str = "conn_rtt=n/a", "seq_est=n/a(no_conn_rtt)"
        else:
            seq_est = max(0.0, to_headers_ms - conn_rtt)
            conn_str, seq_str = f"conn_rtt={conn_rtt:.0f}ms", f"seq_est={seq_est:.0f}ms"
        print(
            f"[SEND_TIMING] {host} "
            f"to_headers={to_headers_ms:.0f}ms "
            f"{conn_str} {seq_str} "
            f"body={(total_ms - to_headers_ms):.0f}ms",
            flush=True,
        )
        # BUG-58-3 fix: alert when sequencer is congested (high MEV competition on this target).
        # seq_est >> conn_rtt means sequencer queue is flooded by competing bots.
        # Rate-limited: max 1 alert per 60s per host to avoid spam.
        # TG alert disabled for now — uncomment to re-enable:
        # if seq_est > _SEQ_EST_ALERT_MS:
        #     _now_alert = time.time()
        #     with _ping_lock:
        #         _last_seq_alert = _seq_est_alerts.get(host, 0.0)
        #         if _now_alert - _last_seq_alert > 60:
        #             _seq_est_alerts[host] = _now_alert
        #             try:
        #                 from tg import notifier as _tg_notifier
        #                 _tg_notifier.notify_engine_error(
        #                     "sequencer",
        #                     f"⚡ Congestion: seq_est={seq_est:.0f}ms "
        #                     f"(conn_rtt={conn_rtt:.0f}ms, norm ~2ms) — "
        #                     f"high MEV competition, likely lost race."
        #                 )
        #             except Exception:
        #                 pass

    if "error" in data:
        err = data["error"]
        msg = err.get("message", str(err)) if isinstance(err, dict) else str(err)
        raise ValueError(f"RPC error: {msg}")

    # BUG-62-2 fix: check "result" key before access — malformed responses (no "error", no "result")
    # raised KeyError which callers don't catch, causing unexpected crash in execution pipeline.
    result = data.get("result")
    if not result:
        raise ValueError(f"RPC error: malformed response (no result): {str(data)[:120]}")

    # Return as HexBytes (same type as web3.eth.send_raw_transaction) so all
    # existing .hex() calls and wait_for_transaction_receipt() calls work unchanged.
    _rpc_track.record("sendRaw", "execution")
    return HexBytes(result)


def warmup(urls: list[str]) -> None:
    """
    Pre-create HTTP sessions for all RPC URLs.
    Call at startup to ensure connections are warm before first execution.
    """
    for url in urls:
        if url:
            _get_session(url)


def ping(url: str, timeout: float = 0.5) -> bool:
    """
    Keep the raw sender session alive by sending a cheap eth_blockNumber call.
    Also records round-trip latency so send_raw_transaction() can show how much
    of the total send time is sequencer processing vs our network latency.

    The keepalive loop in execution_worker calls this every 20s for each
    execution RPC URL.  Without it, the persistent sessions created by warmup()
    go cold (TCP connection closed by the provider's idle-timeout, typically
    30-90 s), forcing a full TCP+TLS handshake on the next real send — which
    adds 200-600 ms to send latency (observed: 618 ms vs ~30 ms when warm).
    """
    payload = json.dumps({
        "jsonrpc": "2.0",
        "method":  "eth_blockNumber",
        "params":  [],
        "id":      1,
    }).encode()
    try:
        session = _get_session(url)
        t0   = time.perf_counter()
        resp = session.post(url, data=payload, headers=_HEADERS, timeout=timeout)
        rtt_ms = (time.perf_counter() - t0) * 1000
        # Store RTT: this is our true round-trip to that endpoint right now.
        with _ping_lock:
            _ping_rtt[url] = rtt_ms
        _rpc_track.record("ping", "execution")
        return resp.status_code == 200
    except Exception:
        return False


def session_count() -> int:
    with _sessions_lock:
        return len(_sessions)


# ── WebSocket RPC sender ────────────────────────────────────────────────────────
#
# WssRpcSender maintains a single persistent WebSocket connection to a sequencer
# endpoint (e.g. wss://arb1.arbitrum.io/ws). For eth_sendRawTransaction this cuts
# ~200-350ms of Alchemy middleware overhead down to ~5-15ms RTT to sequencer.
#
# Design:
#   - One connection per instance, created at construction time.
#   - Lock serializes send/recv within one connection (JSON-RPC req/resp are 1:1).
#   - Automatic reconnect on any error (broken pipe, idle timeout, etc.).
#   - Thread-safe: used from execution_worker's parallel send threads.
#
# Typical latency profile:
#   HTTP via Alchemy: 380-500ms (TCP + TLS + Alchemy proxy + sequencer)
#   WSS direct:       50-120ms  (persistent TCP + sequencer only)

try:
    import websocket as _websocket_client
    _WSS_AVAILABLE = True
except ImportError:
    _WSS_AVAILABLE = False


class WssRpcSender:
    """Persistent WebSocket connection for low-latency TX sending."""

    def __init__(self, wss_url: str, connect_timeout: float = 5.0):
        if not _WSS_AVAILABLE:
            raise ImportError("websocket-client not installed — pip install websocket-client")
        self._url      = wss_url
        self._timeout  = connect_timeout
        self._lock     = threading.Lock()      # TX send path — never blocked by ping
        self._ping_lock = threading.Lock()     # CI-1: separate lock for dedicated ping connection
        self._ws       = None
        self._ping_ws  = None                  # CI-1: dedicated ping WebSocket — never blocks TX
        self._id       = 0
        self._ping_id  = 0
        self._connect()
        self._connect_ping()  # best-effort; failure is safe

    def _connect(self) -> None:
        try:
            if self._ws:
                try:
                    self._ws.close()
                except Exception:
                    pass
            ws = _websocket_client.WebSocket()
            ws.settimeout(self._timeout)
            ws.connect(self._url)
            self._ws = ws
        except Exception as e:
            self._ws = None
            raise ConnectionError(f"WssRpcSender: connect failed: {e}") from e

    def _reconnect(self) -> None:
        try:
            self._connect()
        except Exception:
            self._ws = None

    def _connect_ping(self) -> None:
        """CI-1: Create dedicated WebSocket for keepalive pings.

        Separate from the TX connection so ping's ws.recv(timeout=1s) never
        blocks send_raw_transaction(). On failure, _ping_ws stays None and
        ping() returns False gracefully — keepalive just skips that cycle.
        """
        try:
            ws = _websocket_client.WebSocket()
            ws.settimeout(self._timeout)
            ws.connect(self._url)
            self._ping_ws = ws
        except Exception:
            self._ping_ws = None  # non-critical — TX path is unaffected

    def _reconnect_ping(self) -> None:
        try:
            if self._ping_ws:
                try:
                    self._ping_ws.close()
                except Exception:
                    pass
            self._connect_ping()
        except Exception:
            self._ping_ws = None

    def send_raw_transaction(self, raw_tx: bytes, timeout: float = 2.0) -> HexBytes:
        """
        Send a signed raw transaction via persistent WebSocket JSON-RPC.

        Returns tx hash as HexBytes (same type as web3's send_raw_transaction).
        Raises ValueError on RPC error, ConnectionError on network error.

        On disconnect, attempts one reconnect and retries the send.
        """
        hex_tx = "0x" + raw_tx.hex()
        with self._lock:
            self._id += 1
            payload = json.dumps({
                "jsonrpc": "2.0",
                "id":      self._id,
                "method":  "eth_sendRawTransaction",
                "params":  [hex_tx],
            })
            for attempt in range(2):
                try:
                    if self._ws is None:
                        self._connect()
                    self._ws.settimeout(timeout)
                    self._ws.send(payload)
                    raw = self._ws.recv()
                    data = json.loads(raw)
                    if "error" in data:
                        err = data["error"]
                        msg = err.get("message", str(err)) if isinstance(err, dict) else str(err)
                        raise ValueError(f"RPC error: {msg}")
                    # BUG-62-2 fix: check "result" key before access
                    result = data.get("result")
                    if not result:
                        raise ValueError(f"RPC error: malformed response (no result): {str(data)[:120]}")
                    _rpc_track.record("sendRaw", "execution_wss")
                    return HexBytes(result)
                except ValueError:
                    raise
                except Exception as e:
                    if attempt == 0:
                        self._reconnect()
                        continue
                    raise ConnectionError(f"WssRpcSender: send failed: {e}") from e
            raise ConnectionError("WssRpcSender: all attempts failed")

    def ping(self) -> bool:
        """CI-1: Keep connection alive using dedicated _ping_ws — no lock contention with TX path.

        The old implementation used self._lock, meaning a concurrent ping (blocking on
        ws.recv(timeout=1s)) would stall send_raw_transaction() for up to 1s.
        Now ping uses a completely separate WebSocket connection and lock, so the TX
        path is never blocked regardless of ping timing.
        """
        with self._ping_lock:
            try:
                if self._ping_ws is None:
                    self._connect_ping()
                if self._ping_ws is None:
                    return False  # ping WS unavailable — safe to skip
                self._ping_id += 1
                payload = json.dumps({
                    "jsonrpc": "2.0",
                    "id":      self._ping_id,
                    "method":  "eth_blockNumber",
                    "params":  [],
                })
                self._ping_ws.settimeout(1.0)
                self._ping_ws.send(payload)
                self._ping_ws.recv()
                return True
            except Exception:
                self._reconnect_ping()
                return False

    def ping_tx_ws(self) -> bool:
        """Keep the TX WebSocket (_ws) alive.

        CI-1 created a dedicated _ping_ws so pings don't block TX sends.
        Side-effect: _ws (the actual TX connection) got no keepalive and goes
        idle-closed by Alchemy after ~30-60 min, causing reconnect latency
        (100-300ms) on the next real TX — defeating the WSS speed advantage.

        Uses non-blocking lock acquisition: if a TX is in flight, skip ping
        gracefully (connection is clearly live). If lock is free, send a cheap
        eth_blockNumber to keep _ws alive.
        """
        if not self._lock.acquire(blocking=False):
            return True  # TX in progress — connection is live, skip ping
        try:
            try:
                if self._ws is None:
                    self._connect()  # raises ConnectionError on failure → caught below
                self._id += 1
                payload = json.dumps({
                    "jsonrpc": "2.0",
                    "id":      self._id,
                    "method":  "eth_blockNumber",
                    "params":  [],
                })
                self._ws.settimeout(1.0)
                self._ws.send(payload)
                self._ws.recv()
                return True
            except Exception:
                # Connection was dead — reconnect proactively so next real TX
                # finds a live socket instead of paying reconnect latency.
                self._reconnect()
                return False
        finally:
            self._lock.release()

    def close(self) -> None:
        with self._lock:
            if self._ws:
                try:
                    self._ws.close()
                except Exception:
                    pass
                self._ws = None
        with self._ping_lock:
            if self._ping_ws:
                try:
                    self._ping_ws.close()
                except Exception:
                    pass
                self._ping_ws = None


class WssRpcSenderPool:
    """Round-robin pool of persistent WSS connections to ONE endpoint.

    BROADCAST P2 #2 (2026-05-31): a single WssRpcSender serializes every send on
    self._lock — send+recv is 1:1 over one socket — so in a cascade the WSS broadcast
    for fire #2..N waits for fire #1's recv (and for a 100-300ms reconnect if the socket
    died), losing the WSS speed advantage exactly when it matters. This pool spreads
    concurrent fires across `size` independent connections (each with its own lock), so
    they send in parallel.

    Interface-compatible with WssRpcSender (send_raw_transaction / ping / ping_tx_ws /
    close), so the broadcast submit and the keepalive loop call it unchanged.
    """

    def __init__(self, wss_url: str, size: int = 1, connect_timeout: float = 5.0):
        self._url = wss_url
        self._members: list[WssRpcSender] = []
        _errs: list[str] = []
        for _ in range(max(1, size)):
            try:
                self._members.append(WssRpcSender(wss_url, connect_timeout))
            except Exception as e:
                _errs.append(str(e))
        if not self._members:
            # No live connection — raise so the caller logs "unavailable" and skips this
            # URL (matches single-sender behaviour). Never half-add an empty pool.
            raise ConnectionError(
                f"WssRpcSenderPool: no live members for {wss_url}: {'; '.join(_errs[:2])}"
            )
        self._rr = 0
        self._rr_lock = threading.Lock()

    def member_count(self) -> int:
        return len(self._members)

    def _next(self) -> "WssRpcSender":
        with self._rr_lock:
            m = self._members[self._rr % len(self._members)]
            self._rr += 1
        return m

    def send_raw_transaction(self, raw_tx: bytes, timeout: float = 2.0) -> HexBytes:
        # Round-robin pick — concurrent fires land on different sockets → no lock-serialization.
        # Each member reconnects internally on a dead socket, so a stale pick self-heals.
        return self._next().send_raw_transaction(raw_tx, timeout)

    def ping(self) -> bool:
        # Keepalive must warm EVERY member's dedicated ping socket.
        for m in self._members:
            try:
                m.ping()
            except Exception:
                pass
        return True

    def ping_tx_ws(self) -> bool:
        # Keepalive must warm EVERY member's TX socket (Alchemy idle-close defence).
        for m in self._members:
            try:
                m.ping_tx_ws()
            except Exception:
                pass
        return True

    def close(self) -> None:
        for m in self._members:
            try:
                m.close()
            except Exception:
                pass
