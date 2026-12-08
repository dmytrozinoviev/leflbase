"""
B2 (ревью 2026-09-27 §4.7) — прямой вход секвенсера `mainnet-sequencer.base.org` в broadcast.

Секвенсер принимает только eth_sendRawTransaction (чтения — 403 `rpc method is not allowed`),
поэтому он живёт в отдельном RPC_SEQUENCER_DIRECT, а не в RPC_EXEC_PRIMARY (тот читают
price_worker / chainlink_aggregators). Флаг BROADCAST_SEQUENCER_DIRECT ставит его первым в
PRIMARY-тир; при выключенном флаге тиры ровно те же, что до B2.
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

import config
from workers import sniper_broadcast as sb

pytestmark = pytest.mark.unit

_SEQ = "https://mainnet-sequencer.base.org"


def _cfg(**over):
    """Копия config с переопределёнными полями — _build_broadcast_tiers читает только атрибуты."""
    ns = SimpleNamespace(**{k: getattr(config, k) for k in dir(config) if k.startswith("RPC_")})
    ns.BROADCAST_SEQUENCER_DIRECT = False
    for k, v in over.items():
        setattr(ns, k, v)
    return ns


class TestTiers:
    def test_default_off_module_lists_have_no_sequencer(self):
        """Дефолт флага 0 → на импорте секвенсера нет ни в одном тире."""
        assert config.BROADCAST_SEQUENCER_DIRECT is False
        assert config.RPC_SEQUENCER_DIRECT == _SEQ
        assert _SEQ not in sb._BROADCAST_URLS

    def test_off_equals_pre_b2_tiers(self):
        """Флаг off → тиры совпадают с построенными без поля секвенсера вовсе (как до B2)."""
        p_off, f_off = sb._build_broadcast_tiers(_cfg())
        p_nofield, f_nofield = sb._build_broadcast_tiers(_cfg(RPC_SEQUENCER_DIRECT=""))
        assert (p_off, f_off) == (p_nofield, f_nofield)
        assert _SEQ not in p_off + f_off

    def test_on_sequencer_first_in_primary_rest_unchanged(self):
        p_off, f_off = sb._build_broadcast_tiers(_cfg())
        p_on, f_on = sb._build_broadcast_tiers(_cfg(BROADCAST_SEQUENCER_DIRECT=True))
        assert p_on[0] == _SEQ
        assert p_on[1:] == p_off           # остальной PRIMARY — тот же порядок
        assert f_on == f_off               # FALLBACK не тронут
        assert _SEQ not in f_on

    def test_on_but_url_empty_adds_nothing(self):
        """Карантин/пустой .env → флаг без URL ничего не добавляет."""
        p_off, f_off = sb._build_broadcast_tiers(_cfg())
        p, f = sb._build_broadcast_tiers(_cfg(BROADCAST_SEQUENCER_DIRECT=True, RPC_SEQUENCER_DIRECT=""))
        assert (p, f) == (p_off, f_off)

    def test_no_duplicate_if_exec_primary_points_to_sequencer(self):
        """Если кто-то всё же выставит RPC_EXEC_PRIMARY=секвенсер — URL в тире один раз."""
        p, f = sb._build_broadcast_tiers(_cfg(BROADCAST_SEQUENCER_DIRECT=True, RPC_EXEC_PRIMARY=_SEQ))
        assert (p + f).count(_SEQ) == 1

    def test_sequencer_not_a_read_role(self):
        """Секвенсер не заходит в роли чтения: RPC_EXEC_PRIMARY и cold/warm его не содержат."""
        for role in ("RPC_EXEC_PRIMARY", "RPC_WARM", "RPC_COLD", "RPC_NATIVE"):
            assert getattr(config, role, "") != _SEQ


class TestRace:
    def test_sequencer_wins_race_is_winning_url(self):
        """При включённом флаге ответ секвенсера — обычный победитель гонки (winning_rpc)."""
        primary = [_SEQ, "https://mainnet.base.org"]

        async def _send(session, url, raw_tx):
            if url == _SEQ:
                return "0xSEQ"
            await asyncio.sleep(0.05)
            return "0xNATIVE"

        async def _run():
            sessions = {u: MagicMock() for u in primary}
            with patch.object(sb, "_BROADCAST_URLS_PRIMARY", primary), \
                 patch.object(sb, "_BROADCAST_URLS_FALLBACK", []), \
                 patch.object(sb, "_aio_http_sessions", sessions), \
                 patch.object(sb, "_wss_senders", []), \
                 patch.object(sb, "_send_http_aio", side_effect=_send):
                return await sb._do_broadcast_aio(b"\x02" * 32)

        tx, url, _ = asyncio.run(_run())
        assert (tx, url) == ("0xSEQ", _SEQ)

    def test_sequencer_error_does_not_break_race(self):
        """Отказ секвенсера (напр. 403 на прокси) — остальной PRIMARY довозит tx."""
        primary = [_SEQ, "https://mainnet.base.org"]

        async def _send(session, url, raw_tx):
            if url == _SEQ:
                raise ValueError("RPC error: rpc method is not allowed")
            await asyncio.sleep(0.01)
            return "0xNATIVE"

        async def _run():
            sessions = {u: MagicMock() for u in primary}
            with patch.object(sb, "_BROADCAST_URLS_PRIMARY", primary), \
                 patch.object(sb, "_BROADCAST_URLS_FALLBACK", []), \
                 patch.object(sb, "_aio_http_sessions", sessions), \
                 patch.object(sb, "_wss_senders", []), \
                 patch.object(sb, "_send_http_aio", side_effect=_send):
                return await sb._do_broadcast_aio(b"\x02" * 32)

        tx, url, _ = asyncio.run(_run())
        assert (tx, url) == ("0xNATIVE", "https://mainnet.base.org")
