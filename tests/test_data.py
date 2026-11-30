import pandas as pd
import pytest
from typer.testing import CliRunner

from quant_cb.announcements import import_ledger
from quant_cb.audit import audit
from quant_cb.cli import app
from quant_cb.config import load
from quant_cb.pit import history, signal_days
from quant_cb.store import Store


def test_store_idempotent_snapshot_and_date_bound(tmp_path):
    s = Store(tmp_path)

    def put(date, price):
        s.put(
            "daily",
            pd.DataFrame(
                [{"ts_code": "a", "trade_date": date, "close": price, "vol": 1}]
            ),
            {"trade_date": date},
            "",
            "20231229",
        )

    put("20190102", 4)
    digest = s.snapshot("20190102")
    put("20190102", 4)
    put("20190103", 8)
    assert s.snapshot("20190102") == digest
    assert len(s.read("daily", "20190102")) == 1
    put("20190102", 5)
    assert s.snapshot("20190102") != digest
    assert len(list((tmp_path / "raw" / "daily").glob("*.parquet"))) >= 2
    s.db.close()


def test_holdout_rejected_before_data_access(tmp_path):
    cfg = load()
    with pytest.raises(ValueError):
        cfg.guard("2024-01-02")
    for args in [
        ["backtest", "--period", "holdout"],
        ["universe", "--date", "2024-01-02"],
        ["data", "sync", "--until", "2024-01-02"],
    ]:
        result = CliRunner().invoke(app, args + ["--db-dir", str(tmp_path / "never")])
        assert result.exit_code != 0 and not (tmp_path / "never").exists()


def test_history_pending_effective_dates_and_holidays():
    dates = pd.to_datetime(
        ["2019-01-02", "2019-01-03", "2019-01-04", "2019-01-07", "2019-01-10"]
    )
    f = pd.DataFrame({"day": dates, "issuer": "x"})
    changes = pd.DataFrame(
        {
            "issuer": ["x", "x"],
            "available_date": ["20181231", "20190103"],
            "start_date": ["20181201", "20190107"],
            "end_date": [None, None],
            "name": ["正常", "ST样本"],
        }
    )
    a = history(f, changes, "issuer", "name", "stock_name", "start_date", "end_date")
    assert a.stock_name.tolist() == ["正常"] * 3 + ["ST样本"] * 2
    assert signal_days(dates, "weekly") == {dates[2], dates[-1]}
    assert signal_days(dates, "biweekly") == {dates[2]}


def test_empty_audit_fails_and_announcements_checked(tmp_path):
    s = Store(tmp_path / "store")
    cfg = load()
    checks = audit(s, cfg, tmp_path / "audit.md")
    assert not checks["A5"][0] and not checks["A6"][0]
    p = tmp_path / "coupon.csv"
    p.write_text(
        "ts_code,ann_date,record_date,pay_date,gross\n110001.SH,20190102,20190104,20190107,2.0\n",
        encoding="utf8",
    )
    assert (
        import_ledger(s, cfg, "coupon", p, "2019-01-01", "2019-01-31", "issuer filing")
        == 1
    )
    assert s.read("coupon", "20190104").gross.iloc[0] == 2.0
    with pytest.raises(ValueError):
        import_ledger(s, cfg, "coupon", p, "2019-01-03", "2019-01-31", "issuer filing")
    s.db.close()


def test_unit_check_rejects_yuan_as_wan(tmp_path):
    s = Store(tmp_path / "store")
    day = "20190104"
    row = {
        "ts_code": "110001.SH",
        "trade_date": day,
        "open": 100.0,
        "close": 100.0,
        "high": 101.0,
        "low": 99.0,
        "vol": 100.0,
        "pre_close": 100.0,
        "cb_value": 100.0,
        "cb_over_rate": 0.0,
        "amount": 10.0,
    }

    def check():
        s.put("cb_daily", pd.DataFrame([row]), {"trade_date": day}, "", day)
        return audit(s, load(), tmp_path / "audit.md")["A1"][0]

    assert check()
    row["amount"] *= 10000
    assert not check()
    s.db.close()
