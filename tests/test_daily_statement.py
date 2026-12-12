"""The daily Feishu event must report fills, not the new closing targets."""

import json
import sqlite3
from types import SimpleNamespace

import pandas as pd
import pytest

from quant_cb.config import load
from research_forward.books import ACCOUNTS
from server.alerts import notify_results as notify
from server.alerts import statement


def test_trade_statement_tracks_partial_reductions_and_carry(tmp_path):
    folder = tmp_path / "2031-02-03"
    folder.mkdir()
    account = "C1-W-20k"
    full, held, blocked = "110001.SH", "110002.SH", "123003.SZ"

    def save(file, cols, rows):
        pd.DataFrame(rows, columns=cols.split()).to_csv(
            folder / (file + ".csv"), index=False
        )

    save("holdings", "account code lots mark value", [[account, held, 1, 105, 1050]])
    save(
        "trades",
        "account code side lots price amount fee slippage signal reason",
        [
            [
                account,
                full,
                "sell",
                2,
                102.123456,
                2042.46912,
                1,
                2.04,
                "2031-01-31",
                "E2",
            ]
        ],
    )
    save(
        "cashflows",
        "account code kind amount amount_estimated",
        [[account, held, "coupon", 3.20, "False"]],
    )
    save(
        "orders",
        "account code unit target signal reason",
        [
            [account, held, "lots", 2, "2031-02-03", "rebalance"],
            [account, blocked, "lots", 1, "2031-01-31", "rebalance"],
        ],
    )
    accounts = pd.DataFrame(
        [
            {
                "account": a,
                "nav": float(statement.account_parts(a)[1]),
                "cash": 500.12,
                "count": int(a == account),
                "stopped": False,
                "max_drawdown": 0.021,
            }
            for a in ACCOUNTS
        ]
    ).set_index("account")
    prev = accounts.copy()
    prev.loc[account, "nav"] -= 23.51
    prior = pd.DataFrame(
        [
            {"account": account, "code": full, "target": 0, "signal": "2031-01-31"},
            {"account": account, "code": blocked, "target": 1, "signal": "2031-01-31"},
        ]
    )
    panel = pd.DataFrame(
        {
            "name": ["甲转债", "乙转债", "丙转债"],
            "vol": [20, 10, 0],
            "after_delist": False,
        },
        index=[full, held, blocked],
    )
    result = statement.build(
        folder,
        accounts,
        prev,
        prior,
        {(account, full): 2, (account, held): 1},
        panel,
        {account: {full: "sold", blocked: "blocked/carry"}},
    )
    lines = "\n".join(statement.render(result))
    assert "已卖出 甲转债 110001.SH 2手 × 102.123456，佣金 1.00" in lines
    assert "今日 +23.51" in lines and "最大回撤 2.10%" in lines
    assert "待买入 乙转债 110002.SH 1手" in lines
    assert "未成交 · 买入 丙转债 123003.SZ 1手（无有效成交量，续挂" in lines
    assert "续挂买入 丙转债" in lines and "票息 乙转债 +3.20" in lines
    assert "已买入" not in lines


@pytest.mark.parametrize(
    ("outcome", "buy", "price", "text"),
    [
        ("blocked/carry", False, 80, "跌停"),
        ("blocked/carry", True, 120, "涨停"),
        ("cash_shortfall", True, 100, "现金不足"),
        ("capacity/replaced", True, 100, "行业"),
        ("signal_unavailable_at_open/cancelled", True, 100, "尚未封存，撤销"),
    ],
)
def test_evidence_bound_outcomes(outcome, buy, price, text):
    bar = SimpleNamespace(vol=1, open=price, pre_close=100, after_delist=False)
    assert text in statement.not_filled(outcome, bar, buy, load().execution)


def test_account_event_corrected_history_and_partial_receipts(tmp_path, monkeypatch):
    days = tmp_path / "forward-v1/days"
    for day in ("2031-03-05", "2031-03-06"):
        f = days / day
        f.mkdir(parents=True)
        (f / "meta.json").write_text(
            json.dumps({"day": day, "correction": day.endswith("05")})
        )
    monkeypatch.setattr(
        notify, "account_summary", lambda *args: ["title", "x" * 7900, "y" * 8300]
    )
    with sqlite3.connect(":memory:") as db:
        sent = []

        def push(body):
            if sent:
                raise RuntimeError("simulated delivery timeout")
            sent.append(body)

        with pytest.raises(RuntimeError, match="require retry"):
            notify.process(tmp_path, db, push, pause=0)
        assert notify.process(tmp_path, db, sent.append, pause=0) == 1
        assert notify.process(tmp_path, db, sent.append, pause=0) == 0
        assert len(sent) == 2 and "(1/2)" in sent[0].replace("（", "(").replace(
            "）", ")"
        )
        assert not db.execute("select key from sent where key like '%05#%'").fetchall()
        assert not db.execute("select * from failures").fetchall()
