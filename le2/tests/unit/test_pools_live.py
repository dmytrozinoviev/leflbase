"""G1 (3а п.2, 16.12): живые пулы — Swap/Mint/Burn/Collect из потока логов поверх чтения на блоке."""
from dex import pools as P
from tests.unit.fakes import FakeChain, addr_word, log, word

POOL, T0, T1 = "0x" + "a1" * 20, "0x" + "c0" * 20, "0x" + "d0" * 20
SENDER = "0x" + "00" * 12 + "55" * 20


def tick_topic(t: int) -> str:
    return "0x" + word(t).hex()


def swap(a0, a1, sp, liq, tick, block, idx=0, pcs=False):
    data = word(a0) + word(a1) + word(sp) + word(liq) + word(tick) + (word(0) * 2 if pcs else b"")
    return log(POOL, [P.T_SWAP_PCS if pcs else P.T_SWAP, SENDER, SENDER], data, block=block, log_idx=idx)


def mint(tl, tu, amt, a0, a1, block, idx=0):
    return log(POOL, [P.T_MINT, SENDER, tick_topic(tl), tick_topic(tu)],
               addr_word("0x" + "55" * 20) + word(amt) + word(a0) + word(a1), block=block, log_idx=idx)


def burn(tl, tu, amt, block, idx=0):
    return log(POOL, [P.T_BURN, SENDER, tick_topic(tl), tick_topic(tu)], word(amt) + word(4) + word(4),
               block=block, log_idx=idx)


def collect(a0, a1, block, idx=0, fees=False):
    if fees:
        # формат с цепи (16.12, пул SlipStream): recipient — в темах, data — amount0, amount1 (64 байта)
        return log(POOL, [P.T_COLLECT_FEES, SENDER], word(a0) + word(a1), block=block, log_idx=idx)
    return log(POOL, [P.T_COLLECT, SENDER, tick_topic(0), tick_topic(10)], addr_word("0x" + "55" * 20) + word(a0) + word(a1),
               block=block, log_idx=idx)


def chain(liq=10 ** 18):
    c = FakeChain()
    c.view(POOL, P.S_T0, addr_word(T0))
    c.view(POOL, P.S_T1, addr_word(T1))
    c.view(POOL, P.S_SPACING, word(10))
    c.view(POOL, P.S_SLOT0, word(2 ** 96) + word(-25) + word(0) * 4)
    c.view(POOL, P.S_LIQ, word(liq))
    c.view(POOL, P.S_FEE, word(500))
    c.view(T0, P.S_BAL, word(700))
    c.view(T1, P.S_BAL, word(900))
    c.view(POOL, P.S_BITMAP, lambda a, s: word({-1: 1 << 246, 0: 1 << 20}.get(int.from_bytes(a[:32], "big", signed=True), 0)))
    c.view(POOL, P.S_TICKS, lambda a, s: word(1) + word({-100: 5, 200: -5}[int.from_bytes(a[:32], "big", signed=True)]))
    return c


async def live_pools(c, ok=True, window=300):
    ps = P.Pools(c, c.MC, [{"pool": POOL, "venue": "uniswap"}], window_ticks=window)
    ps.live, ps.stream_ok = True, (lambda: ok)
    await ps.load_static(1)
    assert ps.track({(T1, T0)}) == {POOL} and ps.due() == [POOL]
    return ps


def test_decode_all_venue_events():
    assert P.decode_event(swap(-3, 5, 7, 9, -11, 12, 2)) == ((12, 2), "swap", (-3, 5, 7, 9, -11))
    assert P.decode_event(swap(-3, 5, 7, 9, -11, 12, pcs=True))[2] == (-3, 5, 7, 9, -11)       # Pancake: +2 поля
    assert P.decode_event(mint(-60, 120, 3, 1, 2, 13)) == ((13, 0), "mint", (-60, 120, 3, 1, 2))
    assert P.decode_event(burn(-60, 120, 3, 14)) == ((14, 0), "burn", (-60, 120, 3, 4, 4))
    assert P.decode_event(collect(1, 2, 15))[1:] == ("collect", (1, 2))
    assert P.decode_event(collect(1, 2, 15, fees=True))[1:] == ("collect", (1, 2))
    assert P.decode_event(log(POOL, ["0x" + "12" * 32], b"", block=1)) is None


async def test_events_move_state_and_ticks_after_read():
    ps = await live_pools(chain())
    assert ps.fresh(POOL, 30) is None                            # ещё не прочитан
    await ps.refresh(10, [POOL])
    await ps.refresh_ticks(10, [POOL])
    p = ps.fresh(POOL, 30)
    assert p is not None and ps.due() == []
    assert ps.apply_log(swap(5, -4, 2 ** 96 + 1, 10 ** 18, 150, 10))   # блок чтения — уже учтён
    assert p.tick == -25 and p.bal0 == 700
    ps.apply_log(swap(5, -4, 2 ** 96 + 7, 2 * 10 ** 18, 150, 12))
    assert (p.sqrt_p, p.liq, p.tick, p.bal0, p.bal1) == (2 ** 96 + 7, 2 * 10 ** 18, 150, 705, 896)
    assert p.gross == {-100: 1, 200: 1}                          # liquidityGross — первое поле ticks(t) (слой 2)
    ps.apply_log(mint(-60, 120, 3, 10, 20, 13, 1))               # цена 150 вне [−60, 120): L не меняется
    assert p.liq == 2 * 10 ** 18 and p.net[-60] == 3 and p.net[120] == -3 and p.ticks == [-100, -60, 120, 200]
    assert p.gross[-60] == 3 and p.gross[120] == 3               # gross растёт на обоих краях
    assert (p.bal0, p.bal1) == (715, 916)
    ps.apply_log(burn(100, 300, 2, 14))                         # 100 ≤ 150 < 300 — в диапазоне; 300 за окном
    assert p.liq == 2 * 10 ** 18 - 2 and p.net[100] == -2 and 300 not in p.net
    assert p.gross[100] == 0                                     # burn — gross вниз (не ниже 0)
    ps.apply_log(collect(15, 16, 15))
    assert (p.bal0, p.bal1) == (700, 900)
    assert ps.fresh(POOL, 30) is p and ps.stats["events"] == 5


async def test_out_of_order_event_makes_pool_dirty_until_reread():
    ps = await live_pools(chain())
    await ps.refresh(10, [POOL])
    await ps.refresh_ticks(10, [POOL])
    ps.apply_log(swap(1, -1, 2 ** 96, 10 ** 18, 0, 16))
    ps.apply_log(swap(1, -1, 2 ** 96, 10 ** 18, 0, 15))          # поздний HTTP после WS
    assert ps.stats["out_of_order"] == 1 and ps.fresh(POOL, 30) is None and ps.due() == [POOL]
    await ps.refresh(16, [POOL])
    await ps.refresh_ticks(16, [POOL])
    assert ps.fresh(POOL, 30) is not None


async def test_read_replays_buffered_events_after_read_block():
    ps = await live_pools(chain())
    ps.apply_log(swap(1, -1, 2 ** 96 + 9, 5 * 10 ** 18, 40, 12))  # событие пришло раньше чтения
    ps.apply_log(mint(0, 100, 7, 0, 0, 12, 1))
    ps.apply_log(swap(1, -1, 2 ** 96 + 3, 10 ** 18, -30, 9))      # старше блока чтения — в чтении уже есть
    await ps.refresh(11, [POOL])
    await ps.refresh_ticks(11, [POOL])
    p = ps.fresh(POOL, 30)
    assert (p.sqrt_p, p.liq, p.tick) == (2 ** 96 + 9, 5 * 10 ** 18 + 7, 40)
    assert p.net[0] == 7 and p.net[100] == -7 and ps.stats["drift"] == 0


async def test_verification_counts_drift_only_on_real_mismatch():
    c = chain()
    ps = await live_pools(c)
    await ps.refresh(10, [POOL])
    await ps.refresh_ticks(10, [POOL])
    await ps.refresh(11, [POOL])
    await ps.refresh_ticks(11, [POOL])
    assert ps.stats["drift"] == ps.stats["ticks_drift"] == 0 and ps.take_drift() == []
    c.view(POOL, P.S_LIQ, word(10 ** 18 + 1))                     # цепь разошлась с живым состоянием
    await ps.refresh(12, [POOL])
    assert ps.stats["drift"] == 1
    d = ps.take_drift()
    assert d[0]["pool"] == POOL and d[0]["what"] == "state" and ps.take_drift() == []
    await ps.refresh(11, [POOL])                                  # чтение старше уже применённого — мимо
    assert ps.stats["stale_read"] == 1


async def test_fresh_needs_stream_and_tracking_and_edge_rereads_ticks():
    ps = await live_pools(chain(), ok=False)
    await ps.refresh(10, [POOL])
    await ps.refresh_ticks(10, [POOL])
    assert ps.fresh(POOL, 30) is None                            # поток логов отстал — пул не годен
    ps.stream_ok = lambda: True
    p = ps.fresh(POOL, 30)
    assert p is not None
    ps.apply_log(swap(1, -1, 2 ** 96, 10 ** 18, p.hi - 10, 11))   # у края окна
    assert p.need_ticks and ps.due() == [POOL] and ps.fresh(POOL, 30) is p
    ps.invalidate()                                              # дыра потока
    assert ps.fresh(POOL, 30) is None
    ps.track(set())
    assert p.blk == p.tblk == 0 and not ps.apply_log(swap(1, -1, 2 ** 96, 1, 0, 20)) and ps.due() == []


async def test_read_older_than_buffer_cut_is_refused():
    ps = await live_pools(chain())
    await ps.refresh(10, [POOL])
    await ps.refresh_ticks(10, [POOL])
    for b in range(11, 11 + P.BUF_BLOCKS + 20, 5):                # буфер срезает старые события
        ps.apply_log(swap(1, -1, 2 ** 96 + b, 10 ** 18, 0, b))
    p = ps.pools[POOL]
    assert p.cut > 10 and p.sqrt_p == 2 ** 96 + 326
    await ps.refresh(p.cut - 1, [POOL])                          # курсор отстал: доиграть (cut−1, сейчас] нечем
    assert p.sqrt_p == 2 ** 96 + 326 and ps.stats["stale_read"] == 1
    await ps.refresh(p.cut + 1, [POOL])
    assert p.blk == p.cut + 1 and p.sqrt_p == 2 ** 96 + 326          # чтение + доигрывание = то же


async def test_ticks_stay_dirty_until_window_is_read():
    c = chain()
    ps = await live_pools(c)
    await ps.refresh(10, [POOL])
    await ps.refresh_ticks(10, [POOL])
    ps.invalidate()
    await ps.refresh(11, [POOL])                                  # состояние прочитано, окно — нет
    c.views[(POOL, P.S_TICKS)] = None
    await ps.refresh_ticks(11, [POOL])
    p = ps.pools[POOL]
    assert not p.dirty and p.tdirty and ps.fresh(POOL, 30) is None and ps.due() == [POOL]
    ps.apply_log(burn(-100, 200, 1, 12))
    ps.apply_log(mint(-100, 200, 1, 0, 0, 11, 3))                # Mint не по порядку → окно грязное
    assert p.tdirty and ps.stats["out_of_order"] == 1


async def test_ticks_drift_is_checked_on_window_overlap_after_price_move():
    c = chain()
    ps = await live_pools(c)
    await ps.refresh(10, [POOL])
    await ps.refresh_ticks(10, [POOL])
    ps.apply_log(swap(1, -1, 2 ** 96, 10 ** 18, 40, 11))          # цена сдвинулась — окно другое
    c.view(POOL, P.S_SLOT0, word(2 ** 96) + word(40) + word(0) * 4)
    c.view(T0, P.S_BAL, word(701))
    c.view(T1, P.S_BAL, word(899))
    await ps.refresh(12, [POOL])
    await ps.refresh_ticks(12, [POOL])
    assert ps.stats["ticks_checked"] == 1 and ps.stats["ticks_drift"] == 0
    c.view(POOL, P.S_TICKS, lambda a, s: word(1) + word({-100: 6, 200: -5}[int.from_bytes(a[:32], "big", signed=True)]))
    await ps.refresh_ticks(13, [POOL])
    assert ps.stats["ticks_drift"] == 1 and ps.take_drift()[0]["what"] == "ticks"
