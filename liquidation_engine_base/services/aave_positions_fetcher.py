from web3 import Web3
from eth_abi import decode

from services.calldata_codec import (
    make_call_encoder, encode_aggregate3, decode_aggregate3,
)

# Precomputed calldata encoders (selector keccak runs once, not per sub-call).
# Replaces contract.functions.X(args)._encode_transaction_data() in the hot
# _build_calls_for loop — byte-identical output, ~80% less GIL-held CPU.
_ENC_USER_ACCOUNT = make_call_encoder("getUserAccountData(address)")
_ENC_USER_RESERVE = make_call_encoder("getUserReserveData(address,address)")

from config import (
    AAVE_POOL_ADDRESS,
    AAVE_DATA_PROVIDER,
    MULTICALL_ADDRESS,
    COLLATERAL_WHITELIST,
    DEBT_TOKENS,
    MIN_DEBT_USD,
    LST_COLLATERAL_SYMBOLS,
    DUAL_AGGREGATOR_ASSETS,
    is_stablecoin,
    is_same_asset_pair,
)
from cache.price_cache import (
    get_price,
    get_oracle_price,
    get_last_http_confirmed_oracle_price,
    get_applied_oracle_price,
)
from cache import rpc_usage_tracker as _rpc_track
from services.rpc_cold_pool import acquire_cold_slot as _acquire_slot

# FIX-4.2a (C9a): семейства со-движущихся collateral-ног для per-asset разложения
# liq_price у multi-collateral портфелей. ETH-семейство = WETH + LST из config
# (single source of truth); BTC-семейство = WBTC + tBTC.
_CO_MOVING_FAMILIES: tuple[frozenset, ...] = (
    frozenset({"WETH", *LST_COLLATERAL_SYMBOLS}),
    frozenset({"WBTC", "tBTC"}),
)


POOL_ABI = [
    {
        "inputs": [{"name": "user", "type": "address"}],
        "name": "getUserAccountData",
        "outputs": [
            {"name": "totalCollateralBase",         "type": "uint256"},
            {"name": "totalDebtBase",               "type": "uint256"},
            {"name": "availableBorrowsBase",        "type": "uint256"},
            {"name": "currentLiquidationThreshold", "type": "uint256"},
            {"name": "ltv",                         "type": "uint256"},
            {"name": "healthFactor",                "type": "uint256"},
        ],
        "stateMutability": "view",
        "type": "function",
    }
]

DATA_PROVIDER_ABI = [
    {
        "inputs": [
            {"name": "asset", "type": "address"},
            {"name": "user",  "type": "address"},
        ],
        "name": "getUserReserveData",
        "outputs": [
            {"name": "currentATokenBalance",            "type": "uint256"},
            {"name": "currentStableDebt",               "type": "uint256"},
            {"name": "currentVariableDebt",             "type": "uint256"},
            {"name": "principalStableDebt",             "type": "uint256"},
            {"name": "scaledVariableDebt",              "type": "uint256"},
            {"name": "stableRate",                      "type": "uint256"},
            {"name": "liquidityRate",                   "type": "uint256"},
            {"name": "stableDebtLastUpdateTimestamp",   "type": "uint40"},
            {"name": "usageAsCollateralEnabled",        "type": "bool"},
        ],
        "stateMutability": "view",
        "type": "function",
    }
]

MULTICALL_ABI = [
    {
        "inputs": [
            {
                "components": [
                    {"name": "target",       "type": "address"},
                    {"name": "allowFailure", "type": "bool"},
                    {"name": "callData",     "type": "bytes"},
                ],
                "name": "calls",
                "type": "tuple[]",
            }
        ],
        "name": "aggregate3",
        "outputs": [
            {
                "components": [
                    {"name": "success",    "type": "bool"},
                    {"name": "returnData", "type": "bytes"},
                ],
                "name": "",
                "type": "tuple[]",
            }
        ],
        "stateMutability": "view",
        "type": "function",
    }
]

# Stable-ordered lists so multicall indices stay consistent across calls
_COLLATERAL_LIST = list(COLLATERAL_WHITELIST.items())   # [(addr_str, info), ...]
_DEBT_LIST       = list(DEBT_TOKENS.items())             # [(addr_str, info), ...]

_ACCOUNT_TYPES = ("uint256", "uint256", "uint256", "uint256", "uint256", "uint256")
_RESERVE_TYPES = ("uint256", "uint256", "uint256", "uint256", "uint256",
                   "uint256", "uint256", "uint40", "bool")


class AavePositionsFetcher:

    def __init__(self, w3: Web3, skip_throttle: bool = False):

        self.w3 = w3
        # BUG-83-FOLLOWUP-3 (2026-05-16): skip the global cold-pool 2 req/s slot
        # when fetcher is built around a paid Alchemy-warm endpoint. The slot was
        # designed to protect free providers (arb1, dRPC) from rate-limit, but it
        # unintentionally throttles the HOT-priority warm path as well. With 50
        # HOT positions × 0.5s slot = 25s to refresh the bucket; concurrent
        # near-scan flood adds further delay before STALE_URGENT_REQUEUE can land.
        # When True: caller asserts the underlying w3 is paid/unmetered and the
        # multicall call goes through without slot waiting.
        self.skip_throttle = skip_throttle

        self.pool = w3.eth.contract(
            address=Web3.to_checksum_address(AAVE_POOL_ADDRESS),
            abi=POOL_ABI,
        )

        self.data_provider = w3.eth.contract(
            address=Web3.to_checksum_address(AAVE_DATA_PROVIDER),
            abi=DATA_PROVIDER_ABI,
        )

        self.multicall = w3.eth.contract(
            address=Web3.to_checksum_address(MULTICALL_ADDRESS),
            abi=MULTICALL_ABI,
        )

    # ── Number of sub-calls per borrower in aggregate3 ────────────────────
    _N_PER_BORROWER: int = 1 + len(_COLLATERAL_LIST) + len(_DEBT_LIST)  # = 25
    _DEBT_OFFSET: int = 1 + len(_COLLATERAL_LIST)

    def _build_calls_for(self, address: str) -> list:
        """Build the _N_PER_BORROWER aggregate3 sub-calls for one checksum address."""
        dp_addr = self.data_provider.address
        calls = [{
            "target":       self.pool.address,
            "allowFailure": True,
            "callData":     _ENC_USER_ACCOUNT(address),
        }]
        # addr_str (static token addresses) passed raw — eth_abi accepts lowercase,
        # so no per-call to_checksum_address. `address` is already checksummed by caller.
        for addr_str, _ in _COLLATERAL_LIST:
            calls.append({
                "target":       dp_addr,
                "allowFailure": True,
                "callData":     _ENC_USER_RESERVE(addr_str, address),
            })
        for addr_str, _ in _DEBT_LIST:
            calls.append({
                "target":       dp_addr,
                "allowFailure": True,
                "callData":     _ENC_USER_RESERVE(addr_str, address),
            })
        return calls

    def _decode_results(self, results: list) -> list:
        """Decode one borrower's aggregate3 result slice into a position list.

        `results` must be exactly _N_PER_BORROWER items in the order produced
        by _build_calls_for(). Returns [] for no-debt / dust / decode errors.
        """
        acc_success, acc_data = results[0]
        if not acc_success or not acc_data:
            return []

        acc            = decode(_ACCOUNT_TYPES, acc_data)
        total_debt_usd = acc[1] / 1e8
        hf             = acc[5] / 1e18
        # acc[3] = currentLiquidationThreshold in 4-decimal bps (e.g. 9300 = 93% E-Mode ETH-category).
        # Aave computes this with E-Mode-aware per-asset LT already applied — use it in liq_price
        # formula instead of the hardcoded standard-mode LT from COLLATERAL_WHITELIST.
        _current_lt_portfolio = acc[3] / 10000.0

        if total_debt_usd == 0:
            return []

        # ── Find best collateral (indices 1..C) ───────────────────────────

        best_collateral     = None
        best_collateral_usd = 0.0
        all_collateral      = []

        for i, (addr_str, info) in enumerate(_COLLATERAL_LIST):

            success, data = results[1 + i]
            if not success or not data:
                continue

            # F12: don't kill whole position on single corrupted reserve.
            try:
                reserve = decode(_RESERVE_TYPES, data)
            except Exception as _e:
                print(f"[POSITIONS_FETCH] decode error for {info['symbol']} collateral reserve: {_e}")
                continue
            atoken_balance      = reserve[0]
            usage_as_collateral = reserve[8]

            if atoken_balance == 0 or not usage_as_collateral:
                continue

            price = get_price(info["symbol"])
            if not price:
                continue

            collateral_tokens = atoken_balance / 10 ** info["decimals"]
            collateral_usd    = collateral_tokens * price

            all_collateral.append({
                "symbol": info["symbol"],
                "tokens": collateral_tokens,
                "price":  price,
                "lt":     info["liq_threshold"],
            })

            if collateral_usd > best_collateral_usd:
                best_collateral_usd = collateral_usd
                best_collateral = {
                    "asset":  Web3.to_checksum_address(addr_str),
                    "symbol": info["symbol"],
                    "tokens": collateral_tokens,
                    "price":  price,
                    "usd":    collateral_usd,
                    "lt":     info["liq_threshold"],
                    "bonus":  info["liq_bonus"],
                }

        if not best_collateral:
            return []

        # Dust collateral guard: if our best listed collateral is worth less than
        # MIN_DEBT_USD, the real collateral is an unlisted asset. liq_price formula
        # would return ≤ 0 anyway (listed collateral can't trigger liquidation),
        # so return early — avoids DB pollution and endless re-processing.
        if best_collateral["usd"] < MIN_DEBT_USD:
            return []

        # ── Per-asset liq_price using Aave's on-chain HF ─────────────────
        # liq_price = P_A + total_debt × (1 - hf) / (tokens_A × LT_A)
        # Uses HTTP-confirmed oracle price (= price Aave's oracle used for on-chain HF).
        # BUG-ORACLE-LAG: oracle_price_cache may carry round N+1 from WS before on-chain
        # confirmation, while hf comes from getUserAccountData (round N). Inconsistency
        # shifts liq_price by (ws_price - aave_price) → false oracle gate blocks.
        # get_last_http_confirmed_oracle_price falls back to oracle_price_cache if unset.
        _oracle_p   = get_oracle_price(best_collateral["symbol"])
        _oracle_p_confirmed = (get_last_http_confirmed_oracle_price(best_collateral["symbol"])
                               or _oracle_p)
        # FIX-LIQ-FORMULA-DUAL (2026-07-26, рецидив attempt 826 ARB/LINK): для
        # DualAggregator-активов hf (getUserAccountData) посчитан Aave по applied
        # SVR-цене, а HTTP-confirmed/WS = Chainlink-раунд, опережающий её на
        # 2s-3min. Смешение завышает liq_price на весь SVR-гэп (+0.11% в кейсе
        # 0x027D 16:26:20 → not_liquidatable revert). Числитель формулы обязан
        # быть той же ценой, по которой Aave считал hf.
        if best_collateral["symbol"] in DUAL_AGGREGATOR_ASSETS:
            _applied = get_applied_oracle_price(best_collateral["symbol"], max_age_s=10.0)
            if _applied and _applied > 0:
                _oracle_p_confirmed = _applied
        _best_price = (_oracle_p_confirmed if _oracle_p_confirmed and _oracle_p_confirmed > 0
                       else (_oracle_p if _oracle_p and _oracle_p > 0
                             else best_collateral["price"]))
        _effective_lt = _current_lt_portfolio if 0.0 < _current_lt_portfolio <= 1.0 else best_collateral["lt"]
        best_denom  = best_collateral["tokens"] * _effective_lt
        # FIX-4.2a (C9a): multi-collateral с со-движущимися ногами (WETH+wstETH+weETH,
        # E-Mode). Когда underlying падает, падают ВСЕ ноги семейства одновременно —
        # чувствительность HF к цене best-актива = Σ co-moving tokens_i×(P_i/P_best)×LT,
        # а не только best-leg. Со старым знаменателем (только best) liq_price выходил
        # слишком НИЗКИМ → Gate 12 блокировал реально ликвидируемые позиции на
        # ETH-каскаде. Per-leg E-Mode LT Aave не отдаёт (acc[3] — портфельный агрегат);
        # для портфеля одного семейства портфельный LT ≈ per-asset E-Mode LT.
        # Single-collateral путь не меняется (сумма вырождается в best tokens).
        _co_family = next(
            (f for f in _CO_MOVING_FAMILIES if best_collateral["symbol"] in f), None
        )
        if _co_family is not None and best_collateral["price"] > 0:
            _co_tokens = best_collateral["tokens"]
            for _c in all_collateral:
                if _c["symbol"] == best_collateral["symbol"]:
                    continue
                if _c["symbol"] in _co_family:
                    _co_tokens += _c["tokens"] * (_c["price"] / best_collateral["price"])
            best_denom = _co_tokens * _effective_lt
        if best_denom > 0 and _best_price > 0:
            liq_price_exact = _best_price + total_debt_usd * (1 - hf) / best_denom
        else:
            # F14: frozen/unlisted collateral (LT=0 → best_denom=0) или нет oracle-цены.
            # liq_price=0 КОРРЕКТЕН (listed collateral не может вызвать ликвидацию),
            # но раньше был молчаливым → frozen-reserve в active-наборе невидим.
            print(
                f"[POSITIONS_FETCH] liq_price=0 for {best_collateral['symbol']} "
                f"(LT={_effective_lt:.4f} denom={best_denom:.6f} price={_best_price:.2f}) — frozen/unlisted?"
            )
            liq_price_exact = 0.0

        # ── Find best debt (indices C+1..C+D) ────────────────────────────

        all_debts = []

        for i, (addr_str, info) in enumerate(_DEBT_LIST):

            success, data = results[self._DEBT_OFFSET + i]
            if not success or not data:
                continue

            # F12: don't kill whole position on single corrupted reserve.
            try:
                reserve = decode(_RESERVE_TYPES, data)
            except Exception as _e:
                print(f"[POSITIONS_FETCH] decode error for {info['symbol']} debt reserve: {_e}")
                continue
            total_debt_wei = reserve[1] + reserve[2]  # stableDebt + variableDebt

            if total_debt_wei == 0:
                continue

            if is_stablecoin(info["symbol"]):
                price = 1.0
            else:
                price = get_price(info["symbol"])
                if not price:
                    continue

            debt_tokens = total_debt_wei / 10 ** info["decimals"]
            debt_usd = debt_tokens * price
            all_debts.append({
                "asset":    Web3.to_checksum_address(addr_str),
                "symbol":   info["symbol"],
                "usd":      debt_usd,
                "tokens":   debt_tokens,
                "decimals": info["decimals"],
                "price":    price,
            })

        if not all_debts:
            return []

        all_debts.sort(key=lambda d: d["usd"], reverse=True)
        collateral_sym = best_collateral["symbol"]

        best_debt = next(
            (d for d in all_debts if d["symbol"] != collateral_sym),
            all_debts[0],
        )

        # FIX-5.1 (same-asset пары): HF пары coll==debt не зависит от цены — обе ноги
        # один актив, формула liq_price выше невалидна (давала false positives при
        # движении цены). liq_price = P/hf: прокси price/liq_price == hf на момент
        # фетча; рефреш — attack_refresh/breakdown каждые ≤10s для HOT. Fire-путь —
        # только sweeper (подтверждённый on-chain HF<1), гейт same_asset_needs_onchain.
        if (best_debt["symbol"] == collateral_sym
                and is_same_asset_pair(collateral_sym, best_debt["symbol"])
                and hf > 0 and _best_price > 0):
            liq_price_exact = _best_price / hf

        # ── Debt-side liq_price per debt leg ─────────────────────────────
        # total_collateral_adjusted = Σcoll×LT (Aave applied basis): risk-adjusted collateral.
        total_collateral_adjusted = hf * total_debt_usd

        # FIX-A (2026-06-15, выстрел #658 self-hedge): debt_liq_price = решение HF(P)=1 по
        # цене актива долга. Старая форма (TCA − other_debt)/debt_tokens держала залог
        # ПОСТОЯННЫМ относительно цены долга. Но если актив долга держится И в залоге
        # (зацикленная позиция: WETH-долг + WETH-залог), при росте цены растёт и долг,
        # и залог — эффекты гасятся. Нетто-чувствительность:
        #   net = debt_tokens_A − Σ_{c co-moves with A} coll_tokens_c×(price_c/price_A)×LT_c
        #   P_liq = P_cur + (TCA − total_debt_usd)/net
        # net≤ε → актив над-хеджирован, debt-side триггера нет (debt_liq_price=0).
        # Нетто-форма заодно убирает смешение базисов (явного other_debt_usd больше нет).
        # Обычные позиции (актив долга не в залоге, нет co-moving) не меняются: net=debt_tokens.
        _MIN_NET_DEBT_TOKENS = 1e-12
        volatile_debts = []

        for debt in all_debts:
            if is_stablecoin(debt["symbol"]):
                continue
            debt_tokens = debt.get("tokens", 0.0) or 0.0
            if debt_tokens <= 0:
                continue

            _debt_price = debt.get("price", 0.0) or 0.0
            _debt_fam = next(
                (f for f in _CO_MOVING_FAMILIES if debt["symbol"] in f), None
            )
            _coll_sens_tokens = 0.0
            if _debt_price > 0:
                for _c in all_collateral:
                    if _c["symbol"] != debt["symbol"] and (
                            _debt_fam is None or _c["symbol"] not in _debt_fam):
                        continue
                    _cp = _c.get("price", 0.0) or 0.0
                    if _cp <= 0:
                        continue
                    _coll_sens_tokens += _c["tokens"] * (_cp / _debt_price) * _c["lt"]

            _net_debt_tokens = debt_tokens - _coll_sens_tokens
            if _net_debt_tokens <= _MIN_NET_DEBT_TOKENS:
                # Над-хеджирован: рост цены долга поднимает залог ≥ долга → нет триггера.
                debt_liq_price = 0.0
            else:
                debt_liq_price = max(
                    0.0, _debt_price + (total_collateral_adjusted - total_debt_usd) / _net_debt_tokens
                )
            volatile_debts.append({
                "asset":           debt["asset"],
                "symbol":          debt["symbol"],
                "usd":             debt["usd"],
                "tokens":          debt_tokens,
                "decimals":        debt["decimals"],
                "price":           debt["price"],
                "debt_liq_price":  debt_liq_price,
            })

        debt_liq_price_exact = 0.0
        if not is_stablecoin(best_debt["symbol"]):
            for debt in volatile_debts:
                if debt["symbol"] == best_debt["symbol"] and debt["asset"] == best_debt["asset"]:
                    debt_liq_price_exact = debt["debt_liq_price"]
                    break

        return [{
            "collateral_asset":  best_collateral["asset"],
            "collateral_symbol": best_collateral["symbol"],
            "collateral_tokens": best_collateral["tokens"],
            "collateral_usd":    best_collateral["usd"],
            "debt_asset":        best_debt["asset"],
            "debt_symbol":       best_debt["symbol"],
            "debt_usd":          best_debt["usd"],
            "total_debt_usd":    total_debt_usd,  # Aave aggregate (acc[1]); liq_price derives from this
            "debt_token_amount": best_debt.get("tokens", 0.0),
            "debt_price_at_breakdown": best_debt.get("price", 0.0),
            "volatile_debts":    volatile_debts,
            "health_factor":     hf,
            "liq_threshold":     best_collateral["lt"],
            "effective_lt":      _effective_lt,  # E-Mode-aware portfolio LT (matches liq_price/HF)
            "liq_bonus":         best_collateral["bonus"],
            "liq_price":         liq_price_exact,
            "debt_liq_price":    debt_liq_price_exact,
        }]

    def fetch_user_positions(self, address: str) -> list:
        """
        Returns a list with the best liquidation pair for this borrower.

        Batches getUserAccountData + all getUserReserveData calls into a
        single Multicall3 aggregate3() round-trip instead of N sequential RPCs.

        Returns [] if no liquidatable position found.
        """

        try:
            address = Web3.to_checksum_address(address)
        except Exception:
            return []

        calls = self._build_calls_for(address)

        try:
            if not self.skip_throttle:
                _acquire_slot()
            # Manual aggregate3 encode/decode — bypasses web3's recursive_map
            # normalization over the (address,bool,bytes)[] array (2nd GIL hotspot).
            _raw = self.w3.eth.call({"to": self.multicall.address, "data": encode_aggregate3(calls)})
            results = decode_aggregate3(_raw)
            _rpc_track.record("multicall", "positions_fetcher")  # aggregate3 = 1 eth_call = 26 CU
        except Exception as e:
            _e_str = str(e)
            # BUG-89: detect RPC returning b'\x00' (single-byte garbage) for aggregate3.
            _rpc_url = ""
            try:
                _rpc_url = str(self.w3.provider.endpoint_uri)
            except Exception:
                pass
            _is_malformed = (
                "return data: b'\\x00'" in _e_str
                or ("return data: b'" in _e_str and len(_e_str) < 200)
            )
            if _is_malformed:
                _short_url = _rpc_url.split("//")[-1].split("/")[0][:30] if _rpc_url else "?"
                print(f"[POSITIONS_FETCH] malformed_multicall_response from {_short_url} for {address[:8]}: b'\\x00' — rotating RPC")
                raise Exception(f"malformed_multicall_response: {_e_str}") from e
            print(f"[POSITIONS_FETCH] multicall error {address[:8]}: {e}")
            raise  # re-raise so callers can detect 429 and rotate RPC provider

        return self._decode_results(results)

    def fetch_multi_user_positions(
        self, addresses: list[str], batch_size: int = 10
    ) -> dict[str, list]:
        """P2-1 (2026-05-24): batch-fetch multiple borrowers in one aggregate3 call.

        Instead of N sequential aggregate3 calls (N cold_pool slots), interleaves all
        sub-calls for `batch_size` borrowers into a single call (1 slot consumed).
        At batch_size=10: 250 sub-calls, ~10× throughput vs individual fetches.

        Returns {checksum_address: positions_list}. Addresses that fail decode return [].
        If the aggregate3 call itself fails (RPC 429 / malformed), raises so the caller
        can rotate the provider and fall back to individual fetches.
        """
        if not addresses:
            return {}

        result: dict[str, list] = {}

        for chunk_start in range(0, len(addresses), batch_size):
            chunk = addresses[chunk_start:chunk_start + batch_size]

            # Validate + checksum. Invalid addresses return [] without failing the batch.
            valid_pairs: list[tuple[str, str]] = []  # (original, checksum)
            for addr in chunk:
                try:
                    cs = Web3.to_checksum_address(addr)
                    valid_pairs.append((addr, cs))
                except Exception:
                    result[addr] = []

            if not valid_pairs:
                continue

            # One flat call list: [addr0_call0..addr0_call24, addr1_call0..addr1_call24, ...]
            all_calls: list = []
            for _, cs_addr in valid_pairs:
                all_calls.extend(self._build_calls_for(cs_addr))

            try:
                if not self.skip_throttle:
                    _acquire_slot()
                _raw_all = self.w3.eth.call({"to": self.multicall.address, "data": encode_aggregate3(all_calls)})
                all_results = decode_aggregate3(_raw_all)
                _rpc_track.record("multicall", "positions_fetcher_batch")
                # F10: defensive assertion against malformed RPC partial response.
                # Without this, zip() in _decode_results silently truncates → empty positions,
                # borrowers get marked inactive incorrectly.
                _expected_len = len(valid_pairs) * self._N_PER_BORROWER
                if len(all_results) != _expected_len:
                    raise RuntimeError(
                        f"malformed_multicall_response: expected {_expected_len} results, "
                        f"got {len(all_results)} for batch of {len(valid_pairs)}"
                    )
            except Exception as e:
                _e_str = str(e)
                _is_malformed = (
                    "return data: b'\\x00'" in _e_str
                    or ("return data: b'" in _e_str and len(_e_str) < 200)
                )
                if _is_malformed:
                    raise Exception(f"malformed_multicall_response: {_e_str}") from e
                raise  # caller handles rotation + individual fallback

            # Decode each borrower's slice independently
            for i, (_, cs_addr) in enumerate(valid_pairs):
                offset = i * self._N_PER_BORROWER
                try:
                    result[cs_addr] = self._decode_results(
                        all_results[offset:offset + self._N_PER_BORROWER]
                    )
                except Exception:
                    result[cs_addr] = []

        return result
