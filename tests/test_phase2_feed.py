"""Regression checks for the observed 18:00 release and exchange-calendar edge cases."""

import json

import numpy as np
import pandas as pd
import pytest

from forward_cb import feed
from quant_cb.v1_rules import disclosure_days


def valuations():
    bars = pd.DataFrame(
        {"ts_code": ["113043.SH", "123005.SZ"], "trade_date": ["20261201"] * 2}
    )
    for name in ["open", "high", "low", "close", "pre_close", "vol", "amount"]:
        bars[name] = [107.0, 125.0]
    for name in ["cb_value", "cb_over_rate", "bond_value", "bond_over_rate"]:
        bars[name] = [101.0, 119.0]
    return bars


def test_late_close_fills_missing_valuations_only():
    original = valuations()
    original.loc[0, "cb_value"] = np.nan
    original.loc[1, "cb_over_rate"] = 30.0
    filled, count = feed.closing_values(
        original, "20261201", lambda *args: valuations()
    )
    assert count == 1
    assert filled.loc[0, "cb_value"] == 101
    assert filled.loc[1, "cb_over_rate"] == 30
    assert pd.isna(original.loc[0, "cb_value"])
    _, count = feed.closing_values(filled, "20261201", lambda *args: pytest.fail())
    assert count == 0


@pytest.mark.parametrize("issue", ["conflicting_close", "missing_bond", "unpublished"])
def test_late_close_refuses_changed_or_unavailable_data(issue):
    archived = valuations()
    archived["cb_value"] = np.nan
    later = valuations()
    if issue == "conflicting_close":
        later.loc[0, "close"] += 1
    elif issue == "missing_bond":
        later = later.iloc[:1]
    else:
        later["cb_value"] = np.nan
    with pytest.raises(ValueError, match="冲突|尚未发布"):
        feed.closing_values(archived, "20261201", lambda *args: later)


@pytest.mark.parametrize(
    ("days", "error"),
    [([0, 0], None), ([0, 1], "起日冲突"), ([0], "日历不完整")],
)
def test_conversion_start_resolves_calendar_days_to_same_open(days, error):
    code = "123005.SZ"
    master = pd.DataFrame(
        [{"ts_code": code, "conv_start_date": "20261130", "call_clause": ""}]
    )
    other = pd.DataFrame(
        [{"SECUCODE": code, "TRANSFER_START_DATE": "2026-11-28", "REDEEM_CLAUSE": ""}]
    ).set_index("SECUCODE")

    def calendar(api, params):
        assert api == "trade_cal"
        assert params == {
            "exchange": "SSE",
            "start_date": "20261128",
            "end_date": "20261129",
        }
        return pd.DataFrame(
            {"cal_date": ["20261128", "20261129"][: len(days)], "is_open": days}
        )

    if error:
        with pytest.raises(ValueError, match=error):
            feed.verify_contract_dates(master, other, "20261201", calendar)
    else:
        feed.verify_contract_dates(master, other, "20261201", calendar)


def test_delisting_notice_is_visible_next_day_and_reports_gross_only():
    code = "113043.SH"
    notice = {
        "title": "关于财通转债到期兑付暨摘牌的第三次提示性公告",
        "time": int(
            pd.Timestamp("2026-12-01 18:00", tz="Asia/Shanghai").timestamp() * 1000
        ),
        "issuer": "601108",
        "id": "test",
        "path": "sample",
    }
    basic = pd.DataFrame(
        [
            {
                "ts_code": code,
                "stk_code": "601108.SH",
                "list_date": "20190101",
                "delist_date": None,
                "cb_type": "CB",
                "bond_short_name": "财通转债",
            }
        ]
    )
    em = pd.DataFrame(
        [
            {
                "SECUCODE": code,
                "NOTICE_DATE_SH": "2026-12-01",
                "EXECUTE_START_DATESH": "2026-12-10",
                "EXECUTE_PRICE_SH": 106.0,
            }
        ]
    ).set_index("SECUCODE")
    assert all(
        f.empty for f in feed.decisions([notice], basic, em, "20261130").values()
    )
    rows = feed.decisions([notice], basic, em, "20261201")
    halt = rows["bond_halt"].assign(available_date="20261201")
    assert halt.action.item() == "stop"
    assert disclosure_days(halt, 1).available_date.item() == "20261202"
    call = rows["cb_call"].iloc[0]
    assert call.call_date == "20261210" and pd.isna(call.call_price_tax)
    for hour, day in [(0, "20261202"), (12, "20261201"), (18, "20261202")]:
        stamp = pd.Timestamp("2026-12-01", tz="Asia/Shanghai") + pd.Timedelta(
            hours=hour
        )
        timed = feed.decisions(
            [{**notice, "time": int(stamp.timestamp() * 1000)}], basic, em, "20261201"
        )
        assert (
            disclosure_days(
                timed["cb_call"].assign(available_date="20261201"),
                1,
                timed["cb_disclosure_clock"],
            ).available_date.item()
            == day
        )
    terms = rows["redemption_terms"].iloc[0]
    assert (terms.principal_per_bond, terms.interest_per_bond) == (100.0, 6.0)
    # A later-published structured schedule is still unknown on this signal day.
    em.loc[code, "NOTICE_DATE_SH"] = "2026-12-02"
    rows = feed.decisions([notice], basic, em, "20261201")
    assert pd.isna(rows["cb_call"].call_date.item()) and rows["redemption_terms"].empty


def test_disclosed_net_and_pay_date_can_come_from_different_sources():
    original = pd.DataFrame(
        [
            {
                "ts_code": "113043.SH",
                "ann_date": "20261201",
                "is_call": "公告到期赎回",
                "call_date": "20261210",
                "call_price_tax": np.nan,
            }
        ]
    )
    extra = original.assign(call_date=None, call_price_tax=104.8)
    merged = feed.merge_calls(original, extra)
    assert list(zip(merged.call_date, merged.call_price_tax)) == [("20261210", 104.8)]
    with pytest.raises(ValueError, match="冲突"):
        feed.merge_calls(original, extra.assign(call_date="20261211"))


def test_archived_batch_detects_tampering_before_idempotent_sync(tmp_path):
    path = tmp_path / "forward-inputs" / "2026-12-01"
    path.mkdir(parents=True)
    tests = path / "cb_daily.parquet"
    valuations().to_parquet(tests, index=False)
    manifest = {"day": path.name, "files": {tests.name: feed.file_hash(tests)}}
    (path / "manifest.json").write_text(json.dumps(manifest), encoding="utf8")
    feed.sync_day(tmp_path, path.name)
    tests.write_bytes(b"changed")
    with pytest.raises(ValueError, match="校验失败"):
        feed.sync_day(tmp_path, path.name)


def test_bounded_static_merge_preserves_earlier_unrepeated_rows_and_asof(
    tmp_path, monkeypatch
):
    from quant_cb.store import Store

    base = tmp_path / "base"
    Store(base).db.close()
    monkeypatch.setattr(feed, "BASE", base)
    for i, day in enumerate(pd.date_range("2026-12-01", periods=11)):
        batch = tmp_path / "forward-inputs" / str(day.date())
        batch.mkdir(parents=True)
        (batch / "manifest.json").write_text("{}", encoding="utf8")
        rows = [
            {"ts_code": "113043.SH", "list_date": "20190101", "par": float(100 + i)}
        ]
        if i == 0:
            rows.append({"ts_code": "123004.SZ", "list_date": "20200102", "par": 100.0})
        pd.DataFrame(rows).to_parquet(batch / "cb_contract.parquet", index=False)
    store = feed.open_store(tmp_path, "2026-12-10")
    try:
        for until, value in [
            ("20261207", 106.0),
            ("20261208", 107.0),
            ("20261210", 109.0),
        ]:
            contracts = store.read("cb_contract", until).set_index("ts_code")
            assert contracts.par.to_dict() == {"113043.SH": value, "123004.SZ": 100.0}
        with pytest.raises(ValueError, match="超过当日"):
            store.read("cb_contract", "20261211")
    finally:
        store.db.close()
