"""PE-JITO (29.10.2026): фид SOL/USD оракула JitoSOL/USDC в периметре + обёртка-оракул в svr_shot.

Повод: 29.10 20:05 Atlas разлокал DualAggregator 0x43151D66 («SOL / USD», не наш SOL) и взял JitoSOL/USDC
0x201A959e ($157.80) — раунда мы не видели: оракул рынка 0x78F7…BE1C — обёртка MetaOracle, BASE_FEED_* ревертит.

Покрытие:
  1. Флаг PERIMETER_EXTRA off — JitoSOL нет в фидах/Dual/cutoff/обёртках; on — прокси 0xB221…67b0, Dual,
     SVR_AFFECTED, cutoff 30 с, обёртка → оракул V2 0x2Be8…3E5b (подпроцесс: config читается при импорте).
  2. svr_shot._read_oracle_feeds у обёртки читает селекторы у внутреннего оракула; feed_exponent раунда
     «JitoSOL» = +1 (BASE_FEED_2), курс JITOSOL-SOL (BASE_FEED_1) не отображён ни на один символ.
  3. Оракул без записи в MORPHO_ORACLE_INNER читается как раньше (сам адрес).
"""
import json
import os
import subprocess
import sys
from unittest.mock import patch

from workers import svr_shot

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_WRAP = "0x78f772f5fcc03256260cc1165e34da9bb3f9be1c"
_INNER = "0x2be831d635f3d6fe4fa63c78f66cf793fa3b3e5b"
_RATE = "0x4b28dfaf2acaf982524a75409ab59dff85942ad7"     # JITOSOL-SOL Calculated
_SOL2 = "0xb221fff161c23c6473a6316294e2d510cfb667b0"     # SOL / USD → агрегатор 0x43151D66


def _state(flag: str) -> dict:
    code = (
        "import json, config\n"
        "print(json.dumps({"
        "'feed': config.CHAINLINK_FEEDS.get('JitoSOL'),"
        "'dual': 'JitoSOL' in config.DUAL_AGGREGATOR_ASSETS,"
        "'affected': 'JitoSOL' in config.SVR_AFFECTED_ASSETS,"
        "'cutoff': config.SVR_CUTOFF_SEC_BY_ASSET.get('JitoSOL'),"
        "'inner': config.MORPHO_ORACLE_INNER.get('" + _WRAP + "'),"
        "'sane': list(config.PRICE_SANITY_BOUNDS.get('JitoSOL') or [])}))\n"
    )
    env = {k: v for k, v in os.environ.items() if k != "PERIMETER_EXTRA"}
    env.update({"PYTHONPATH": _ROOT, "PERIMETER_EXTRA": flag})
    out = subprocess.run([sys.executable, "-c", code], cwd=_ROOT, env=env, capture_output=True,
                         text=True, check=True).stdout
    return json.loads(out.strip().splitlines()[-1])


def _word(addr: str) -> str:
    return "0x" + "0" * 24 + addr[2:]


class TestConfig:
    def test_off_no_jitosol_feed(self):
        st = _state("0")
        assert st["feed"] is None and not st["dual"] and not st["affected"]
        assert st["cutoff"] is None and st["inner"] is None

    def test_on_feed_dual_cutoff_inner(self):
        st = _state("1")
        assert st["feed"] == "0xB221fFf161c23C6473a6316294E2d510cfb667b0"
        assert st["dual"] and st["affected"]
        assert st["cutoff"] == 30.0
        assert st["inner"] == _INNER
        lo, hi = st["sane"]
        assert lo < 98.8 < hi                  # «JitoSOL» = SOL/USD 29.10


class TestOracleFeeds:
    def _calls(self, inner_map: dict):
        seen = []
        answers = {"0xf50a4718": _word(_RATE), "0xdc53858c": _word(_SOL2),
                   "0x56095e11": _word("0x" + "0" * 40), "0xacfbd39e": _word("0x" + "0" * 40)}

        def fake(to, data):
            seen.append(to)
            if to != _INNER:
                return None, True              # обёртка: BASE_FEED_* ревертит
            return answers[data], False

        with patch.object(svr_shot.config, "MORPHO_ORACLE_INNER", inner_map, create=True), \
                patch.object(svr_shot, "_eth_call_raw", side_effect=fake):
            feeds = svr_shot._read_oracle_feeds(_WRAP)
        return feeds, seen

    def test_wrapper_reads_inner(self):
        feeds, seen = self._calls({_WRAP: _INNER})
        assert set(seen) == {_INNER}
        assert feeds == ((_RATE, 1), (_SOL2, 1))

    def test_unmapped_wrapper_as_before(self):
        feeds, seen = self._calls({})
        assert seen == [_WRAP] and feeds == ()  # не V2 → () (кэш навсегда, раунд HF не двигает)

    def test_feed_exponent_round_jitosol(self):
        feeds = ((_RATE, 1), (_SOL2, 1))
        cl = {"JitoSOL": "0xB221fFf161c23C6473a6316294E2d510cfb667b0",
              "SOL": "0x975043adBb80fc32276CbF9Bbcfd4A601a12462D"}
        with patch.object(svr_shot.config, "CHAINLINK_FEEDS", cl), \
                patch.dict(svr_shot._oracle_feeds, {_WRAP: feeds}):
            assert svr_shot.feed_exponent(_WRAP, ["JitoSOL"], fetch=False) == 1
            assert svr_shot.feed_exponent(_WRAP, ["SOL"], fetch=False) == 0   # наш SOL рынок не двигает
