from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from quant_cb.announcements import import_ledger
from quant_cb.audit import covers
from quant_cb.config import load
from quant_cb.corrections import corrected_bars, revised_coupons
from quant_cb.store import Store
from quant_cb.strategy import instrument_mask


def test_exchange_correction_preserves_precision_and_detects_vendor_revision():
    row = {"ts_code": "110046.SH", "trade_date": "20190724", "amount": 3768.5687}
    df = corrected_bars(pd.DataFrame([row]))
    assert df.amount.iloc[0] == 4768.5687
    assert corrected_bars(df).amount.iloc[0] == 4768.5687
    with pytest.raises(ValueError):
        corrected_bars(pd.DataFrame([{**row, "amount": 4768.0}]))


def test_coupon_change_visible_only_after_notice():
    old = pd.DataFrame(
        [
            {
                "ts_code": "113008.SH",
                "ann_date": "20150216",
                "record_date": "20200123",
                "pay_date": "20200203",
                "gross": 1.5,
            }
        ]
    )
    assert revised_coupons(old.copy(), "20200130").equals(old)
    changed = revised_coupons(old.copy(), "20200131").iloc[0]
    assert (changed.ann_date, changed.record_date, changed.pay_date) == (
        "20200131",
        "20200203",
        "20200204",
    )


def test_directed_issue_distinguished_from_public_offering():
    frame = pd.DataFrame(
        {
            "ts_code": ["110801.SH", "110001.SH"],
            "cb_type": ["CB", "CB"],
            "exchange": ["SH", "SH"],
            "bond_full_name": [
                "第一期定向可转换公司债券",
                "向不特定对象发行可转换公司债券",
            ],
        }
    )
    assert instrument_mask(frame, load().universe).tolist() == [False, True]


def test_partial_events_preserve_pit_and_coverage(tmp_path):
    ledger = pd.read_csv(Path("config/reviewed_events.csv"), dtype=str)
    df = ledger[ledger.table.eq("cb_call") & ledger.ts_code.eq("110046.SH")]
    path = tmp_path / "calls.csv"
    df.to_csv(path, index=False)
    store = Store(tmp_path / "db")
    try:
        args = (store, load(), "cb_call", path, "2020-02-01", "2020-03-31", "双来源")
        for _ in range(2):
            import_ledger(*args, partial=True)
        assert len(store.read("cb_call", "20200331")) == 2
        assert np.isnan(store.read("cb_call", "20200221").iloc[0].call_price_tax)
        assert not covers(store, "cb_call", "20200221", "20200221")
        assert store.read("cb_call", "20200228").iloc[-1].call_price_tax == 100.22
        df.assign(call_price_tax=101).to_csv(path, index=False)
        with pytest.raises(ValueError, match="冲突"):
            import_ledger(*args, partial=True)
        assert store.read("cb_call", "20200228").iloc[-1].call_price_tax == 100.22
    finally:
        store.db.close()


def test_after_close_call_keeps_announcement_date(tmp_path):
    source = pd.read_csv(Path("config/reviewed_events.csv"), dtype=str)
    rows = (
        source[(source.table == "cb_call") & (source.ts_code == "110046.SH")]
        .iloc[[0]]
        .copy()
    )
    rows["signal_asof"] = "20200222"
    path = tmp_path / "late.csv"
    rows.to_csv(path, index=False)
    store = Store(tmp_path / "db")
    try:
        import_ledger(
            store,
            load(),
            "cb_call",
            path,
            "20200201",
            "20200229",
            "issuer",
            partial=True,
        )
        assert store.read("cb_call", "20200221").empty
        assert store.read("cb_call", "20200222").iloc[0].ann_date == "20200221"
        rows.drop(columns="signal_asof").to_csv(path, index=False)
        import_ledger(
            store,
            load(),
            "cb_call",
            path,
            "20200201",
            "20200229",
            "issuer",
            partial=True,
        )
        assert store.read("cb_call", "20200221").empty
    finally:
        store.db.close()
