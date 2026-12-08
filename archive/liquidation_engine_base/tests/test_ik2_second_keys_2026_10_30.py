"""IK2 (30.10): вторые ключи Infura и dRPC — отдельные слоты рядом с первыми (лимит в секунду, не квота)."""
import types

from workers import sniper_broadcast

I1 = "https://base-mainnet.infura.io/v3/aaaa1111"
I2 = "https://base-mainnet.infura.io/v3/bbbb2222"
D1 = "https://lb.drpc.live/base/aaaa1111"
D2 = "https://lb.drpc.live/base/bbbb2222"


def _cfg(**kw):
    base = {n: "" for n in dir(sniper_broadcast.config) if n.startswith("RPC_")}
    base.update(BROADCAST_SEQUENCER_DIRECT=False, RPC_INFURA=I1, RPC_DRPC_KEY=D1, **kw)
    return types.SimpleNamespace(**base)


def test_broadcast_second_keys_follow_first():
    _p, fb = sniper_broadcast._build_broadcast_tiers(_cfg(RPC_INFURA_2=I2, RPC_DRPC_KEY_2=D2))
    assert fb.index(D2) == fb.index(D1) + 1
    assert fb.index(I2) == fb.index(I1) + 1


def test_broadcast_without_second_keys_unchanged():
    _p, fb = sniper_broadcast._build_broadcast_tiers(_cfg())
    assert I1 in fb and D1 in fb and "" not in fb


def test_pools_list_second_key_slots():
    from services import rpc_cold_pool, rpc_logs_pool, rpc_protocol_pool
    names = lambda defs: [n for n, _u in defs]
    for defs in (rpc_cold_pool._PROVIDER_DEFS, rpc_protocol_pool._PROVIDER_DEFS):
        n = names(defs)
        assert n.index("Infura-2") == n.index("Infura") + 1
        assert n.index("dRPC-key-2") == n.index("dRPC-key") + 1
    n = names(rpc_logs_pool._PROVIDER_DEFS)
    assert n.index("Infura-2") == n.index("Infura") + 1
    assert "dRPC-key-2" in names(rpc_protocol_pool._ATTACK_URL_DEFS)
