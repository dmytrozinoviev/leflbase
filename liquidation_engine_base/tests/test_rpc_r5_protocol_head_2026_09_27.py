"""R5 RPC-ревизии 27.09: голова протокольного пула — по `--heavy` с прода.

get_protocol_w3 раскладывает round-robin по первым _SPREAD_N живым. До R5 в эту четвёрку
попадали Tenderly/blastapi/dRPC (429 под нашей нагрузкой, `off[dRPC:89/125]`), а лучшие по
тяжёлым чтениям стояли на [8] (Chainstack) и [15] (dRPC-key). Цикл admission — 44–56 мин.
"""

import config
import services.rpc_protocol_pool as rpp

# DT (25.10): dRPC-key (бесплатный план, 429 на всё под нашей нагрузкой) ушёл в хвост — четвёртым
# в голову встаёт Tenderly (проба с прода 25.10: 14/15 при 1 req/s).
HEAVY_OK = {"publicnode", "Chainstack", "blastapi", "Tenderly"}


def test_spread_head_is_the_heavy_set():
    names = [n for n, u in rpp._PROVIDER_DEFS if u]
    head = names[:rpp._SPREAD_N]
    assert set(head) <= HEAVY_OK, head
    for bad in ("dRPC-key", "base.org", "dRPC"):
        assert bad not in head, (bad, head)


def test_pool_and_attack_do_not_share_the_first_provider():
    pool_first = next(n for n, u in rpp._PROVIDER_DEFS if u)
    attack_first = rpp._ATTACK_CANDIDATES[0][0] if rpp._ATTACK_CANDIDATES else None
    assert pool_first != attack_first


def test_base_org_is_in_the_tail():
    names = [n for n, _u in rpp._PROVIDER_DEFS]
    assert names.index("base.org") >= len(names) // 2


def test_rps_and_spread_are_env_tunable():
    """Ступени 3 → 5 → 8 идут через env без правки кода (откат — PROTOCOL_POOL_RPS=3)."""
    assert rpp._SLOT_RPS == float(config.PROTOCOL_POOL_RPS)
    assert rpp._SPREAD_N == max(1, int(config.PROTOCOL_POOL_SPREAD_N))


def test_drpc_key_is_last_resort_everywhere():
    """DT (25.10): бесплатный dRPC-key — последний в протокольном пуле и у attack-пути."""
    names = [n for n, _u in rpp._PROVIDER_DEFS if n != "Lava"]
    # IK2 (30.10): второй ключ dRPC — сразу за первым, оба в хвосте
    assert names[-2:] == ["dRPC-key", "dRPC-key-2"], names
    assert [n for n, _u in rpp._ATTACK_URL_DEFS][-2:] == ["dRPC-key", "dRPC-key-2"]
