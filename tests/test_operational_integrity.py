import json
import sqlite3
from datetime import date, datetime

import numpy as np
import pandas as pd
import pytest

from forward_cb import feed, runner
from server.alerts import feishu_failure as incidents, notify_results as notices
from server.continuity import valuation_ready
from server.public_backup import collect, compare
from test_phase2_feed import valuations


def test_scattered_and_infinite_valuations_never_seal():
    raw = valuations()
    raw.loc[0, "cb_value"] = np.inf
    raw.loc[1, "cb_over_rate"] = np.nan
    day = date(2026, 12, 1)
    read = lambda *_: raw
    assert not valuation_ready.ready(day, read)
    with pytest.raises(ValueError, match="日终估值尚未发布"):
        feed.closing_values(raw, "20261201", read)
    raw.loc[1, "vol"] = 0
    raw.loc[0, "cb_value"] = 100
    assert valuation_ready.ready(day, read)
    assert feed.closing_values(raw, "20261201", read)[1] == 0


@pytest.mark.parametrize(
    "stamp,missed", [("09:29:59", False), ("09:30:00", True), ("18:00:00", True)]
)
def test_signal_release_deadline(tmp_path, stamp, missed):
    fri, mon = date(2026, 12, 4), date(2026, 12, 7)
    (tmp_path / str(fri)).mkdir()
    (tmp_path / str(fri) / "meta.json").write_text(
        json.dumps({"recorded_at": f"{mon}T{stamp}+08:00"})
    )
    assert bool(runner.missed_openings(tmp_path, [fri, mon])) == missed


def test_missed_open_preserves_cash_for_candidates_b2_and_all_random_controls():
    from forward_engine import run_all
    from quant_cb.config import load
    from quant_cb.demo import demo_market

    cfg = load()
    market = demo_market(cfg)
    market.panel["bond_over_rate"] = 0.0
    fri, mon = pd.Timestamp("2019-01-04"), pd.Timestamp("2019-01-07")
    result = run_all(
        market, cfg, fri, mon, market.sessions, include_c3=False, missed_openings={mon}
    )
    for account, ledger in result["accounts"].items():
        if not account.startswith("B1-"):
            assert ledger.trades.empty
            assert (ledger.events.reason == "signal_unavailable_at_open").any()
    assert len(result["random"]) == 4000
    assert result["random"].nav.eq(result["random"].capital).all()


def test_stale_benchmarks_require_positive_closure_evidence():
    m = dict(
        same_session_both_market_indices=False,
        traded=0,
        em_valuation_prefix_universe=0,
        tencent_same_day_quotes=0,
        sina_same_day_quotes=0,
    )
    assert (
        collect.capture_status(m, True) == collect.capture_status(m, None) == "partial"
    )
    assert collect.capture_status(m, False) == "closed"
    assert collect.capture_status(dict(m, traded=1), False) == "partial"


def test_two_source_comparison_requires_both_sets_and_every_field():
    ref = valuations().set_index("ts_code")
    public = ref.copy()
    scope = set(ref.index)
    assert compare.differences(ref, public, scope)[1]["passed"]
    public.loc[public.index[0], "close"] += 0.01
    assert not compare.differences(ref, public, scope)[1]["passed"]
    assert compare.differences(ref, public.iloc[:1], scope)[1]["missing_public"]
    assert compare.differences(ref.iloc[:1], public, scope)[1]["missing_primary"]


def test_reconcile_late_primary_and_persist_discrepancies(tmp_path, monkeypatch):
    root, state = tmp_path / "public", tmp_path / "state"
    day = "2026-12-07"
    capture = root / day / "2220"
    capture.mkdir(parents=True)
    bars = valuations().assign(trade_date="20261207")
    bars.rename(columns={"ts_code": "code"}).assign(close=1, date=day).to_csv(
        capture / "public.csv", index=False
    )
    (capture / "manifest.json").write_text(
        json.dumps(
            {
                "status": "complete",
                "sources": [],
                "public_csv_sha256": compare.digest(capture / "public.csv"),
                "observation": day,
            }
        )
    )
    now = datetime(2026, 12, 7, 23, tzinfo=runner.TZ)
    assert compare.backlog(root, state, now) == 0
    batch = state / "forward-inputs" / day
    batch.mkdir(parents=True)
    bars.to_parquet(batch / "cb_daily.parquet")
    (batch / "manifest.json").write_text(
        json.dumps(
            {"files": {"cb_daily.parquet": compare.digest(batch / "cb_daily.parquet")}}
        )
    )
    market = state / "market" / day
    market.mkdir(parents=True)
    bars[["ts_code"]].to_csv(market / "cb_basic.csv", index=False)
    monkeypatch.setattr(compare, "instrument_mask", lambda b, _: b.ts_code.notna())
    assert compare.backlog(root, state, now) == 1
    reports = list(root.rglob("result.json"))
    assert len(reports) == 1 and not compare.read(reports[0])["passed"]
    assert compare.backlog(root, state, now) == 1


def test_bad_old_report_does_not_starve_current_delivery(tmp_path):
    correction = tmp_path / "forward-v1/correction-notes"
    correction.mkdir(parents=True)
    bad = correction / "a.json"
    bad.write_text("{")
    for key in ("b", "c"):
        (correction / (key + ".json")).write_text(
            json.dumps(dict(id=key, start="1", through="2", reason="ok"))
        )
    sent = []
    with sqlite3.connect(":memory:") as db:
        for _ in range(2):
            with pytest.raises(RuntimeError, match="1 notification"):
                notices.process(tmp_path, db, sent.append, pause=0)
        assert len(sent) == 2
        assert db.execute("SELECT key FROM failures").fetchall() == [("correction/a",)]
        bad.write_text((correction / "b.json").read_text())
        assert notices.process(tmp_path, db, sent.append, pause=0) == 1
        assert not db.execute("SELECT * FROM failures").fetchall()


def test_incident_receipts_deduplicate_and_retry_in_order():
    db = sqlite3.connect(":memory:")
    incidents.initialize(db)
    push = []
    for at in (0, 60, 1800, 3700, 7200):
        incidents.enqueue(db, "public-quotes", "exit-code", "1", at)
    incidents.enqueue(db, "public-quotes", "success", "0", 7250)
    assert incidents.drain(db, lambda _: (_ for _ in ()).throw(OSError())) == 1
    assert not db.execute("SELECT * FROM incident").fetchall()
    assert incidents.drain(db, push.append) == 0
    assert len(push) == 3 and "持续失败" in push[1] and "已恢复" in push[2]
    assert not incidents.enqueue(db, "public-quotes", "success", "0", 7300)
