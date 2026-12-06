from pathlib import Path

import pandas as pd

from server.alerts import monday_fills as notice


def test_report_joins_friday_orders_to_actual_monday_fills(tmp_path, monkeypatch):
    days = tmp_path / "forward-v1/days"
    friday = days / notice.SIGNAL
    monday = days / notice.DAY
    inputs = tmp_path / "forward-inputs" / notice.DAY
    for folder in (friday, monday, inputs):
        folder.mkdir(parents=True)

    filled, missed = "110001.SH", "123001.SZ"
    (friday / "holdings.csv").write_text("account,code,lots\n")
    (friday / "orders.csv").write_text(
        "account,code,target\n"
        + "".join(f"{a},{filled},1\n{a},{missed},2\n" for a in notice.ACCOUNTS)
    )
    (monday / "accounts.csv").write_text(
        "account,cash\n" + "".join(f"{a},876.54\n" for a in notice.ACCOUNTS)
    )
    (monday / "trades.csv").write_text(
        "account,day,signal,side,code,lots,price\n"
        + "".join(f"{a},{notice.DAY},{notice.SIGNAL},buy,{filled},1,103.456789\n" for a in notice.ACCOUNTS)
    )
    (monday / "events.csv").write_text("account,code,reason\nC1-20k,123001.SZ,cash_shortfall\n")
    pd.DataFrame({"ts_code": [filled, missed], "vol": [100, 0], "open": [103, 0],
                  "pre_close": [101, 98]}).to_parquet(inputs / "cb_daily.parquet")
    pd.DataFrame({"ts_code": [filled, missed], "bond_short_name": ["甲转债", "乙转债"]}).to_parquet(
        inputs / "cb_basic.parquet"
    )
    config = Path(__file__).resolve().parents[1] / "config/strategy_v1.yaml"
    monkeypatch.setattr(notice, "Path", lambda _: config)
    sections = notice.render(tmp_path)[2:]
    assert len(sections) == len(notice.ACCOUNTS)
    for name, section in zip(notice.ACCOUNTS, sections):
        assert name in section and "876.54 元" in section
        assert "甲转债 110001.SH  1手 × 103.456789元" in section
        assert "乙转债 123001.SZ  2手" in section
        assert ("可用现金不足" if name == "C1-20k" else "无有效成交量") in section
