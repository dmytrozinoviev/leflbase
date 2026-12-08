"""MP1 (27.10): путь выстрела (trigger_reason) пишется в execution_attempts и печатается в [SNIPER] FIRE.

До фикса у всех 125 записей Morpho trigger_reason был пуст — статистика по путям только из журнала."""
import asyncio
from unittest.mock import patch

from workers import sniper_broadcast as sb


def _run(trigger: str, capsys):
    jobs = []

    async def _bcast():
        return "0xabc", "https://mainnet-sequencer.base.org", None

    async def _go():
        await sb._fire_forensics_coro(
            _bcast(), b"\x02", "0x2EdDe1006e88b73B148A6ED4D90b537A42ED0e7A", 0.01, 0.9995,
            1.0, 1.0, "cbETH", "USDC", "protocol_morpho", 0.0, 0.0, 28,
            None, None, None, 0.0, 0.05, 0.0, trigger, False, "0x3F41272b00000000000000000000000000000000",
        )

    with patch.object(sb, "_enqueue_forensics_job", side_effect=jobs.append), \
         patch.object(sb, "_tg_notifier", None):
        asyncio.run(_go())
    out = capsys.readouterr().out
    assert len(jobs) == 1
    with patch("db.database.insert_execution_attempt", return_value=7) as ins, \
         patch("db.database.update_execution_attempt_by_id"), \
         patch.object(sb, "_mark_fire"), \
         patch("services.receipt_collector.submit"):
        jobs[0]()
    return ins.call_args[0][0], out


def test_trigger_reason_persisted(capsys):
    data, out = _run("svr_transmit", capsys)
    assert data["trigger_reason"] == "svr_transmit"
    assert data["path"] == "protocol_morpho"
    assert " trig=svr_transmit [protocol_morpho]" in out


def test_standard_not_tagged(capsys):
    data, out = _run("standard", capsys)
    assert data["trigger_reason"] == "standard"
    assert "trig=" not in out
