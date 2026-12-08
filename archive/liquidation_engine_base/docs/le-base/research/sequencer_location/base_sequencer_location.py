#!/usr/bin/env python3
"""Разведка физического расположения инфраструктуры Base sequencer.

Метод — тот же, что `18_SEQUENCER_LOCATION_AUDIT_2026-03-30.md` использовал
для Arbitrum (dig/whois/TLS-cert на публичных эндпоинтах + latency-замер),
адаптирован под то, что реально доступно на Base:

1. Публичные HTTP-эндпоинты (mainnet.base.org, mainnet-sequencer.base.org) —
   ЦЕЛИКОМ за Cloudflare, прямого AWS-IP как у arb1-sequencer.arbitrum.io НЕТ
   (проверено: dig/openssl, см. отчёт). Этот путь не даёт региона.
2. Официальные P2P bootnode'ы Base (`base/node` репо, `.env.mainnet`,
   `BASE_NODE_P2P_BOOTNODES`) — ENR-записи с открытым IP:PORT. Это узлы,
   которые Coinbase держит для discovery/gossip unsafe-блоков — включая сам
   sequencer, который тоже участвует в gossipsub. Декодируем ENR (RLP+base64url,
   чистый stdlib, без внешних библиотек) → реальные publicIP всех 5 bootnode'ов.
3. Whois/rDNS каждого IP — определяем AWS-регион по суффиксу rDNS
   (`compute-1.amazonaws.com` = us-east-1 legacy naming, см. AWS docs).
4. Independent cross-check: bloXroute Flashblocks BDN (`base.blxrbdn.com`,
   сторонний low-latency провайдер стрима преконфирмаций) — куда физически
   встал THIRD-PARTY, чтобы быть близко к sequencer.
5. TCP-connect latency (не ICMP — AWS security groups почти всегда режут
   inbound ICMP от произвольных хостов, зато порт 9222 P2P открыт и отвечает
   на SYN) до всех 5 bootnode-IP, с трёх точек: sandbox (baseline, не показателен
   из-за неизвестной сетевой топологии), прод-сервер Ohio us-east-2b (даёт
   честную inter-region AWS latency us-east-2 → us-east-1).

Запуск: `python3 base_sequencer_location.py` (stdlib-only, работает где угодно;
whois требует системную утилиту `whois` в PATH).
"""
import base64
import json
import os
import socket
import subprocess
import time
import urllib.request

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))

BASE_NODE_ENV_URL = "https://raw.githubusercontent.com/base/node/main/.env.mainnet"
BOOTNODE_TCP_PORT = 9222
BLOXROUTE_FLASHBLOCKS_HOST = "base.blxrbdn.com"

SEQUENCER_HTTP_CANDIDATES = [
    "https://mainnet.base.org",
    "https://mainnet-sequencer.base.org",
]


# ---------------------------------------------------------------- ENR decode

def _rlp_decode(data: bytes):
    """Минимальный RLP-декодер (только то, что нужно для ENR: строки и списки)."""

    def decode_item(buf: bytes, pos: int):
        prefix = buf[pos]
        if prefix < 0x80:
            return bytes([prefix]), pos + 1
        if prefix < 0xB8:
            length = prefix - 0x80
            return buf[pos + 1:pos + 1 + length], pos + 1 + length
        if prefix < 0xC0:
            length_of_length = prefix - 0xB7
            length = int.from_bytes(buf[pos + 1:pos + 1 + length_of_length], "big")
            start = pos + 1 + length_of_length
            return buf[start:start + length], start + length
        if prefix < 0xF8:
            length = prefix - 0xC0
            items, p, end = [], pos + 1, pos + 1 + length
            while p < end:
                item, p = decode_item(buf, p)
                items.append(item)
            return items, end
        length_of_length = prefix - 0xF7
        length = int.from_bytes(buf[pos + 1:pos + 1 + length_of_length], "big")
        start = pos + 1 + length_of_length
        end = start + length
        items, p = [], start
        while p < end:
            item, p = decode_item(buf, p)
            items.append(item)
        return items, end

    result, _ = decode_item(data, 0)
    return result


def decode_enr(enr: str) -> dict:
    """enr:-J24Q... → {"ip": "a.b.c.d", "tcp": int, "udp": int, ...}"""
    b64 = enr.split("enr:", 1)[1]
    padded = b64 + "=" * (-len(b64) % 4)
    raw = base64.urlsafe_b64decode(padded)
    items = _rlp_decode(raw)
    # items = [signature, seq, k1, v1, k2, v2, ...]
    kv = items[2:]
    d = {}
    for i in range(0, len(kv) - 1, 2):
        key = kv[i].decode("utf-8", errors="replace")
        d[key] = kv[i + 1]
    out = {}
    if "ip" in d and len(d["ip"]) == 4:
        out["ip"] = ".".join(str(b) for b in d["ip"])
    for port_key in ("tcp", "udp"):
        if port_key in d:
            out[port_key] = int.from_bytes(d[port_key], "big")
    if "opstack" in d:
        out["opstack_raw_len"] = len(d["opstack"])
    return out


def fetch_base_bootnodes() -> list:
    req = urllib.request.Request(BASE_NODE_ENV_URL, headers={"User-Agent": "curl/8"})
    with urllib.request.urlopen(req, timeout=15) as resp:
        text = resp.read().decode()
    for line in text.splitlines():
        if line.startswith("BASE_NODE_P2P_BOOTNODES="):
            raw = line.split("=", 1)[1].strip().strip('"')
            enrs = [e for e in raw.split(",") if e.strip()]
            return [decode_enr(e) for e in enrs]
    raise RuntimeError("BASE_NODE_P2P_BOOTNODES не найден в .env.mainnet — формат репо изменился")


# ------------------------------------------------------------------- whois

def whois_lookup(ip: str) -> dict:
    try:
        out = subprocess.run(["whois", ip], capture_output=True, text=True, timeout=15).stdout
    except Exception as e:
        return {"error": str(e)}
    info = {}
    for line in out.splitlines():
        low = line.lower()
        for key in ("orgname", "org-name", "netname", "country", "cidr"):
            if low.startswith(key + ":"):
                info.setdefault(key, line.split(":", 1)[1].strip())
    try:
        rdns = subprocess.run(["dig", "+short", "-x", ip], capture_output=True, text=True, timeout=10).stdout.strip()
        info["rdns"] = rdns
        # AWS legacy rDNS suffix -> region:
        #   compute-1.amazonaws.com     = us-east-1 (N. Virginia)
        #   us-east-2.compute.amazonaws.com = us-east-2 (Ohio)
        #   us-west-2.compute.amazonaws.com = us-west-2 (Oregon), etc.
        if "compute-1.amazonaws.com" in rdns:
            info["aws_region_guess"] = "us-east-1 (legacy compute-1 rDNS suffix)"
        elif ".compute.amazonaws.com" in rdns:
            # формат ec2-A-B-C-D.<region>.compute.amazonaws.com
            parts = rdns.split(".")
            if len(parts) > 2:
                info["aws_region_guess"] = parts[1]
    except Exception:
        pass
    return info


# ------------------------------------------------------------------ latency

def tcp_connect_latency_ms(host: str, port: int, attempts: int = 5, timeout_s: float = 3.0):
    times = []
    for _ in range(attempts):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(timeout_s)
        t0 = time.time()
        try:
            s.connect((host, port))
            times.append((time.time() - t0) * 1000)
        except Exception:
            pass
        finally:
            s.close()
    return times


def sendrawtx_probe(url: str) -> dict:
    """Отправляет заведомо битый raw tx — если метод существует, вернётся
    RLP-ошибка (-32602/-32000), а не 'method not found' (-32601)."""
    body = json.dumps({"jsonrpc": "2.0", "method": "eth_sendRawTransaction",
                        "params": ["0xdeadbeef"], "id": 1}).encode()
    req = urllib.request.Request(url, data=body, headers={
        "Content-Type": "application/json",
        "User-Agent": "curl/8.7.1",
    })
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as e:
        raw = e.read()
    except Exception as e:
        return {"error": str(e)}
    try:
        return json.loads(raw)
    except Exception:
        return {"non_json_response": raw[:500].decode(errors="replace")}


# --------------------------------------------------------------------- main

def main():
    print("=== 1. Base P2P bootnodes (base/node .env.mainnet) ===")
    bootnodes = fetch_base_bootnodes()
    for bn in bootnodes:
        print(bn)

    print("\n=== 2. whois / rDNS каждого bootnode-IP ===")
    whois_results = {}
    for bn in bootnodes:
        ip = bn.get("ip")
        if not ip:
            continue
        info = whois_lookup(ip)
        whois_results[ip] = info
        print(f"{ip}: {info}")

    print(f"\n=== 3. Кросс-чек: bloXroute Flashblocks BDN ({BLOXROUTE_FLASHBLOCKS_HOST}) ===")
    try:
        bx_ips = socket.gethostbyname_ex(BLOXROUTE_FLASHBLOCKS_HOST)[2]
    except Exception as e:
        bx_ips = []
        print(f"resolve failed: {e}")
    bloxroute_whois = {}
    for ip in bx_ips:
        info = whois_lookup(ip)
        bloxroute_whois[ip] = info
        print(f"{ip}: {info}")

    print("\n=== 4. TCP-connect latency до bootnode'ов (порт 9222) с ТЕКУЩЕЙ машины ===")
    latency_results = {}
    for bn in bootnodes:
        ip = bn.get("ip")
        if not ip:
            continue
        times = tcp_connect_latency_ms(ip, BOOTNODE_TCP_PORT)
        latency_results[ip] = times
        if times:
            print(f"{ip}: {[f'{t:.1f}ms' for t in times]} avg={sum(times)/len(times):.1f}ms")
        else:
            print(f"{ip}: connect failed")

    print("\n=== 5. eth_sendRawTransaction probe (проверка, что endpoint принимает tx) ===")
    sendtx_results = {}
    for url in SEQUENCER_HTTP_CANDIDATES:
        r = sendrawtx_probe(url)
        sendtx_results[url] = r
        print(f"{url}: {r}")

    result = {
        "bootnodes": bootnodes,
        "bootnode_whois": whois_results,
        "bloxroute_flashblocks_ips": bx_ips,
        "bloxroute_whois": bloxroute_whois,
        "bootnode_tcp_latency_ms": latency_results,
        "sendrawtx_probe": sendtx_results,
    }
    out_path = os.path.join(_SCRIPT_DIR, "..", "data", "base_sequencer_location_results.json")
    try:
        with open(out_path, "w") as f:
            json.dump(result, f, indent=2)
        print(f"\nСохранено: {out_path}")
    except Exception as e:
        print(f"\nНе удалось сохранить {out_path}: {e}")


if __name__ == "__main__":
    main()
