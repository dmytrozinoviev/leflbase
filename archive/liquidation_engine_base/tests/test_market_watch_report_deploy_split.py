"""base_market_watch_report (26.10): «⚠️ наших 0» только по событиям после последнего деплоя (backups/pre_<тег>_<UTC>)."""
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
import base_market_watch_report as R  # noqa: E402

HEAD = 1_000_000          # голова скана — 2026-10-26 06:00 UTC


def _jsonl(tmp_path, evs):
    p = tmp_path / "probe.jsonl"
    rows = [{"k": "meta", "head": HEAD, "start": HEAD - 302_400, "days": 7.0, "events": len(evs), "rpc_calls": 1,
             "rpc_failed": 0, "ts": "2026-10-26 06:00 UTC"}]
    rows += [{"k": "ev", "p": "morpho", "in_perimeter": True, "market": "0xm", "pair": "cbETH/USDC", "to": "0x" + "a" * 40,
              "tx": "0x" + "b" * 64, "tip_gwei": 5.0, **e} for e in evs]
    p.write_text("\n".join(json.dumps(r) for r in rows))
    return str(p)


def _run(tmp_path, monkeypatch, capsys, evs, backups):
    bk = tmp_path / "backups"
    bk.mkdir()
    for n in backups:
        (bk / n).mkdir()
    monkeypatch.setenv("MW_DEPLOY_BACKUPS", str(bk))
    R.main(_jsonl(tmp_path, evs))
    return capsys.readouterr().out


def test_open_only_before_deploy_no_warning(tmp_path, monkeypatch, capsys):
    # деплой 25.10 17:07:39 = 46 941 с до головы → блок ~HEAD−23 470; пролив — раньше
    out = _run(tmp_path, monkeypatch, capsys, [{"bn": HEAD - 60_000, "seg": "open", "prem_usd": 3300.0}],
               ["pre_FX2_20261025_130417", "pre_RT_20261025_170739", "junk"])
    assert "до деплоя RT 25.10 17:07 UTC" in out
    assert "open 1 $3,300 — разобрано" in out
    assert "⚠️" not in out


def test_open_after_deploy_warns_with_tx(tmp_path, monkeypatch, capsys):
    out = _run(tmp_path, monkeypatch, capsys, [{"bn": HEAD - 60_000, "seg": "open", "prem_usd": 3300.0},
                                               {"bn": HEAD - 100, "seg": "open", "prem_usd": 31.0}],
               ["pre_RT_20261025_170739"])
    assert "после: open 1 $31" in out
    assert "⚠️ после деплоя" in out and "0x" + "b" * 64 in out


def test_ours_after_deploy_no_warning(tmp_path, monkeypatch, capsys):
    out = _run(tmp_path, monkeypatch, capsys, [{"bn": HEAD - 100, "seg": "open", "prem_usd": 31.0},
                                               {"bn": HEAD - 50, "seg": "ours", "prem_usd": 12.0}],
               ["pre_RT_20261025_170739"])
    assert "ours 1 $12" in out and "⚠️" not in out


def test_dust_after_deploy_no_warning(tmp_path, monkeypatch, capsys):
    out = _run(tmp_path, monkeypatch, capsys, [{"bn": HEAD - 100, "seg": "open", "prem_usd": 0.3}],
               ["pre_RT_20261025_170739"])
    assert "после: open 1 $0" in out and "⚠️" not in out


def test_deploy_after_head_ignored(tmp_path, monkeypatch, capsys):
    # повторный разбор старой недели: деплой позже головы скана не считается, берётся предыдущий
    out = _run(tmp_path, monkeypatch, capsys, [{"bn": HEAD - 100, "seg": "open", "prem_usd": 31.0}],
               ["pre_RT_20261025_170739", "pre_LATER_20261027_090000"])
    assert "до деплоя RT" in out and "LATER" not in out and "⚠️ после деплоя" in out


def test_no_backups_dir_falls_back_to_week(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("MW_DEPLOY_BACKUPS", str(tmp_path / "nope"))
    R.main(_jsonl(tmp_path, [{"bn": HEAD - 60_000, "seg": "open", "prem_usd": 3300.0}]))
    out = capsys.readouterr().out
    assert "деплоя до конца скана" in out and "⚠️ открытые события в периметре есть" in out
