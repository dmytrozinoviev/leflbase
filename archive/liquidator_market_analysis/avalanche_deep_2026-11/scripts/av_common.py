"""Общее для проб AV (Avalanche, 11.2026): пул публичных RPC с вежливым темпом, TG, константы.

Правила нагрузки (владелец 08.11): движок le-base и параллельные пробы не должны пострадать.
- Ключевые RPC (Infura / Chainstack / dRPC с ключом) не используются вообще — только публичные без ключа.
- Хосты, общие с идущими пробами Ethereum/BSC на том же IP (drpc, publicnode, 1rpc), по умолчанию
  только «лёгкие» (WS-подписка, единичные вызовы) — тяжёлые выборки на них не идут (DENY_HEAVY).
- Темп на хост — не чаще `gap` с; 429 / 1015 / 403 → хост на паузе 5 мин (api.avax.network банит IP на десятки минут).
"""
import json
import os
import random
import threading
import time
import urllib.request

UA = "Mozilla/5.0 (research probe)"
CHAIN_ID = 43114

# общие с пробами Ethereum/BSC на pylnist (лимит по IP на все сети) → только лёгкие вызовы
DENY_HEAVY = ("drpc.org", "publicnode.com", "1rpc.io")

AAVE_POOL = "0x794a61358d6845594f94dc1db02a252b5b4814ad"
BENQI_COMPTROLLER = "0x486af39519b4dc9a7fccd318217352830e8ad9b4"
T_AAVE_LIQ = "0xe413a321e8681d831f4dbccbca790d2952b56f977908e45be37335533e005286"   # LiquidationCall
T_COMP_LIQ = "0x298637f684da70674f26509b10f07ec2fbc77a335ab1e7d6215a4b2484d8bb52"   # LiquidateBorrow
T_NEW_TRANSMISSION = "0xc797025feeeaf2cd924c99e9205acb8ec04d5cad21c41ce637a38fb6dee6016a"
T_ANSWER_UPDATED = "0x0559884fd3a460db3073b7fc896cc77986f16e378210ded43186175bf646fc5f"
SEL_FORWARD = "0x6fadcf72"          # AuthorizedForwarder.forward(address,bytes)
SEL_OCR2_TRANSMIT = "0xb1dc65a4"    # OCR2Aggregator.transmit(...)

FEEDS = {   # агрегаторы всех фаз прокси (a3_feeds.json, 09.10); дополняется в AV1
    "AVAX": ["0x9450a29ef091b625e976ce66f2a5818e20791999", "0xcfbfe648ba88bf7d9776d970417a0b26c315feb4"],
    "BTC": ["0x154bab1fc1d87ff641eed0e9bc0f8a50d880d2b6", "0xa9afa74ddac812b86eeaa60a035c6592470f4a48"],
    "ETH": ["0xefaa69f461e0aaf0be1798b01371daf14ac55ea8", "0x9ff520924dc295074f43a8a01ee30a4d39a4223b"],
    "USDC": ["0xfbd998938f8f7210eec3d1e12e80a10972f02aed", "0x65527d2556fffee7e545c5ee5b81f5dae925ce00",
             "0xb051a0a13fe913c6c723ac7111a17508081dbd3a"],
    "USDT": ["0xb8aeb9160385fa2d1b63b5e88351238593ba0127", "0xd761cfc03e833febb04297cc1ab7291d80c9595f",
             "0x05d9c76a8f5ff38c5040ccb50fff9d6aaa9eeb25"],
}
AGG2FEED = {a: k for k, v in FEEDS.items() for a in v}

# публичные HTTP (chainlist 10.2026 + известные); WS — отдельно
HTTP_CANDIDATES = [
    "https://api.avax.network/ext/bc/C/rpc",
    "https://avalanche-mainnet.gateway.tenderly.co",
    "https://ava-mainnet.public.blastapi.io/ext/bc/C/rpc",
    "https://avalanche-c-chain-rpc.publicnode.com",
    "https://avalanche.drpc.org",
    "https://public.1rpc.io/avax/c",
    "https://avalanche-public.nodies.app/ext/bc/C/rpc",
    "https://avalanche.api.onfinality.io/public/ext/bc/C/rpc",
    "https://endpoints.omniatech.io/v1/avax/mainnet/public",
    "https://avax.meowrpc.com",
    "https://api.zan.top/avax-mainnet/ext/bc/C/rpc",
    "https://public.stackup.sh/api/v1/node/avalanche-mainnet",
    "https://avax-mainnet.gateway.tatum.io",
    "https://avax-x-mainnet.gateway.tatum.io",
    "https://spectrum-01.simplystaking.xyz/avalanche-mn-rpc/ext/bc/C/rpc",
    "https://avalanche.therpc.io",
    "https://rpc.poolz.finance/avalanche",
    "https://avax.api.pocket.network",
    "https://avalanche.rpc.sentio.xyz",
    "https://rpc.swiftnodes.io/rpc/avalanche",
    "https://avax-rpc.keccak.io",
    "https://rpc-avalanche.blockmachine.io",
    "https://43114.rpc.thirdweb.com",
    "https://xrpc.cl/avalanche",
    "https://rpc.hostdefi.com/api/rpc/avalanche",
    "https://lb.routeme.sh/rpc/evm/43114",
    "https://rpc.nodeflare.app/avax/public",
    "https://avalanche.public-rpc.com",
    "https://avalancheapi.terminet.io/ext/bc/C/rpc",
    "https://rpc.ankr.com/avalanche",
    "https://avalanche.blockpi.network/v1/rpc/public",
    "https://avax.rpc.subquery.network/public",
    "https://avalanche.gateway.tenderly.co",
    "https://avax-pokt.nodies.app/ext/bc/C/rpc",
    "https://avalanche.llamarpc.com",
    "https://rpc.owlracle.info/avax/70d38ce1826c4a60bb2a8e05a6c8b20f",
]
WS_CANDIDATES = [
    "wss://api.avax.network/ext/bc/C/ws",
    "wss://avalanche-c-chain-rpc.publicnode.com",
    "wss://avalanche.drpc.org",
    "wss://avalanche-mainnet.gateway.tenderly.co",
    "wss://ava-mainnet.public.blastapi.io/ext/bc/C/ws",
    "wss://avalanche-public.nodies.app/ext/bc/C/ws",
    "wss://avalanche.api.onfinality.io/public-ws/ext/bc/C/ws",
    "wss://avax.meowrpc.com",
    "wss://avalanche.callstaticrpc.com",
    "wss://rpc.ankr.com/avalanche/ws",
    "wss://avalanche.blockpi.network/v1/ws/public",
    "wss://avax-pokt.nodies.app/ext/bc/C/ws",
    "wss://spectrum-01.simplystaking.xyz/avalanche-mn-rpc/ext/bc/C/ws",
    "wss://avalanche.rpc.sentio.xyz",
]

ROUTESCAN = "https://api.routescan.io/v2/network/mainnet/evm/43114/etherscan/api"


def host(u):
    return u.split("//", 1)[1].split("/", 1)[0]


def _read_capped(r, deadline):
    """Чтение ответа с общим дедлайном: медленная «капельная» отдача (thirdweb, 08.11) не вешает пробу."""
    buf = []
    while True:
        if time.time() > deadline:
            raise TimeoutError("общий дедлайн ответа")
        chunk = r.read(65536)
        if not chunk:
            return b"".join(buf)
        buf.append(chunk)


def post(url, body, timeout=20):
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json", "User-Agent": UA})
    dl = time.time() + timeout * 2
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return _read_capped(r, dl)


def get(url, timeout=30):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


class RpcError(Exception):
    pass


class Pool:
    """Пул узлов: темп на хост, пауза хоста после лимита/бана, ротация. Без ключей."""

    def __init__(self, urls, gap=0.5, log=print, heavy=True):
        if heavy:
            urls = [u for u in urls if not any(d in u for d in DENY_HEAVY)]
        self.urls = list(dict.fromkeys(urls))
        self.gap, self.log = gap, log
        self.lock = threading.Lock()
        self.last, self.cool = {}, {}
        self.stats = {u: {"ok": 0, "err": 0, "limit": 0} for u in self.urls}

    def _pace(self, url):
        while True:
            with self.lock:
                now = time.time()
                ready = max(self.last.get(url, 0) + self.gap, self.cool.get(url, 0))
                if now >= ready:
                    self.last[url] = now
                    return
                w = ready - now
            time.sleep(min(w, 2))

    def _avail(self, nodes):
        now = time.time()
        a = [u for u in nodes if self.cool.get(u, 0) <= now]
        return a or nodes

    def call1(self, url, m, p, timeout=20):
        """Один вызов на конкретный узел: (result) или исключение RpcError/сеть."""
        self._pace(url)
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": m, "params": p}).encode()
        try:
            d = json.loads(post(url, body, timeout))
        except Exception as e:                       # noqa: BLE001
            s = str(e)
            lim = any(k in s for k in ("429", "1015", "403"))
            with self.lock:
                self.cool[url] = time.time() + (300 if lim else 20)
                st = self.stats.setdefault(url, {"ok": 0, "err": 0, "limit": 0})
                st["limit" if lim else "err"] += 1
            raise
        if "error" in d:
            msg = str(d["error"])[:200]
            if any(k in msg.lower() for k in ("rate", "too many", "capacity", "exceeded the", "limit reached")):
                with self.lock:
                    self.cool[url] = time.time() + 120
                    self.stats.setdefault(url, {"ok": 0, "err": 0, "limit": 0})["limit"] += 1
            raise RpcError(msg)
        with self.lock:
            self.stats.setdefault(url, {"ok": 0, "err": 0, "limit": 0})["ok"] += 1
        return d.get("result")

    def call(self, m, p, nodes=None, tries=None, nonnull=False, timeout=20):
        nodes = nodes or self.urls
        tries = tries or max(4, 2 * len(nodes))
        last = None
        for i in range(tries):
            av = self._avail(nodes)
            url = random.choice(av)
            try:
                r = self.call1(url, m, p, timeout)
                if nonnull and r is None:
                    last = f"{host(url)}: null"
                    continue
                return r
            except RpcError as e:
                s = str(e).lower()
                if "revert" in s or "execution reverted" in s:
                    raise
                last = f"{host(url)}: {e}"
            except Exception as e:                   # noqa: BLE001
                last = f"{host(url)}: {str(e)[:120]}"
            if i and i % max(1, len(nodes)) == 0:
                time.sleep(min(30, 2 ** (i // max(1, len(nodes)))))
        raise RuntimeError(f"{m}: {last}")


def tg(msg):
    p = os.path.expanduser("~/research/.tg")
    if not os.path.exists(p):
        return
    kv = {}
    for line in open(p):
        if "=" in line:
            k, v = line.strip().split("=", 1)
            kv[k.strip()] = v.strip().strip('"').strip("'")
    tok, chat = kv.get("TOKEN"), kv.get("CHAT")
    if not tok or not chat:
        return
    import urllib.parse
    data = urllib.parse.urlencode({"chat_id": chat, "text": msg[:3900]}).encode()
    try:
        urllib.request.urlopen(f"https://api.telegram.org/bot{tok}/sendMessage", data=data, timeout=20).read()
    except Exception:                                # noqa: BLE001
        pass


def hx(x):
    return int(x, 16) if isinstance(x, str) else x


def pct(a, q):
    if not a:
        return None
    a = sorted(a)
    return a[min(len(a) - 1, int(q * (len(a) - 1) + 0.5))]
