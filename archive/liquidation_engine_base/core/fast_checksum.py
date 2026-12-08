"""HL-CS (28.10): кэш eth_utils.to_checksum_address на весь процесс.

LOOP_STALL с 26.10: из 53 тыс. зависаний hot loop ~35 тыс. сэмплов — keccak (pycryptodome) внутри
to_checksum_address (morpho_positions_fetcher._get_symbol/_get_decimals на каждого кандидата перебора,
Web3.to_checksum_address по коду). Вызов на проде ≈ 51 мкс, из кэша ≈ 0.05 мкс; перебор cbBTC — 5000+
кандидатов на раунд. Результат детерминирован (адрес → его checksum), кэшировать безопасно.

install() — в main.py до импорта web3: `from eth_utils import to_checksum_address` в web3 и в наших
модулях связывается с кэшированной версией. Нехэшируемый вход (bytearray) — без кэша, как было.
"""
from __future__ import annotations

import functools

_CACHE_MAX = 1 << 17           # ≈131k адресов (census Morpho ~77k + рынки/токены/операторы)


def install() -> bool:
    import eth_utils
    import eth_utils.address as _ea
    orig = _ea.to_checksum_address
    if getattr(orig, "_hl_cached", False):
        return False
    cached = functools.lru_cache(maxsize=_CACHE_MAX)(orig)

    def to_checksum_address(value):
        try:
            return cached(value)
        except TypeError:          # bytearray и пр. нехэшируемое — как было (и та же ошибка на мусоре)
            return orig(value)

    to_checksum_address._hl_cached = True
    to_checksum_address.__wrapped__ = orig
    to_checksum_address.cache_info = cached.cache_info
    to_checksum_address.__doc__ = orig.__doc__
    _ea.to_checksum_address = to_checksum_address
    eth_utils.to_checksum_address = to_checksum_address
    return True
