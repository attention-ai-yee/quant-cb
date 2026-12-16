"""The notification layer never changes targets, trades or balances."""

import copy
import json
import sqlite3
from types import SimpleNamespace

import pytest

from server.alerts import notify_results
from server.alerts import position_watch as w
from server.board.pulse import publish

CODE = "123456.SZ"
FIRST = "2030-06-03"
NEXT = "2030-06-04"


def held(prior, day, close, *, buy=0, cost=100, fee=0, sell=0, income=0, volume=100):
    lots = prior[CODE].lots if CODE in prior else 0
    current = lots + buy - sell
    bids = (
        [
            {
                "code": CODE,
                "side": "buy",
                "lots": buy,
                "amount": cost * 10 * buy,
                "fee": fee,
                "slippage": 1,
            }
        ]
        if buy
        else []
    )
    asks = [{"code": CODE, "side": "sell", "lots": sell}] if sell else []
    positions = (
        [
            {
                "code": CODE,
                "name": "示例转债",
                "lots": current,
                "mark": close,
                "value": current * 10 * close,
            }
        ]
        if current
        else []
    )
    a = {
        "nav": 20000,
        "cash": 1200,
        "positions": positions,
        "fills": bids + asks,
        "missed": [],
        "pending": [],
        "flows": [{"kind": "票息", "code": CODE, "amount": income}] if income else [],
    }
    before = copy.deepcopy(a)
    quote = SimpleNamespace(close=close, vol=volume, after_delist=False)
    w.inventory(prior, a, 10, day=day, panel={CODE: quote})
    assert {k: v for k, v in a.items() if k != "positions"} == {
        k: v for k, v in before.items() if k != "positions"
    }
    return a


@pytest.mark.parametrize(
    "mark,cost,low,loss",
    [
        (90, 100, False, True),
        (90, 99.999, False, False),
        (89.999, 92, True, False),
        (89, 100, True, True),
        (99, 110, False, True),
        (99.001, 110, False, False),
        (80.6, 93.95763377, True, True),
        (130.001, 125, False, False),
    ],
)
def test_independent_exact_boundaries(mark, cost, low, loss):
    r = held({}, FIRST, mark, buy=2, cost=cost)
    alarm = r["positions"][0]["watch"]
    assert bool(alarm["lowSince"]) == low and bool(alarm["lossSince"]) == loss
    assert alarm["rate"] == pytest.approx(mark / cost - 1)
    assert alarm["net"] == pytest.approx(20 * (mark - cost))
    assert bool(w.breaches(FIRST, {"C1-20k": r})) == (low or loss)
    assert not w.breaches(FIRST, {"B2-20k": r})


def test_no_double_slippage_and_sell_quantity_reduction():
    state = {}
    h = held(state, FIRST, 90, buy=2, cost=99.9, fee=2)["positions"][0]
    assert h["cost"] == 100 and h["watch"]["lossSince"] == FIRST
    h = held(state, NEXT, 89.5, sell=1, income=20)["positions"][0]
    assert h["cost"] == 100 and h["watch"]["income"] == 10 and h["watch"]["net"] == -95
    assert h["watch"]["lowSince"] == NEXT and not h["watch"]["lossSince"]
    assert h["floating"] == -105
    h = held(state, "2030-06-05", 90, buy=1, cost=120, income=3)["positions"][0]
    assert h["watch"]["income"] == 13 and h["cost"] == 110
    assert h["watch"]["net"] == -387
    assert not held(state, "2030-06-06", 85, sell=2)["positions"]
    h = held(state, "2030-06-07", 89, buy=1, cost=92)["positions"][0]
    assert h["watch"]["income"] == 0 and h["watch"]["lowSince"] == "2030-06-07"


def test_no_false_signal_from_carry_price_or_duplicate_while_active():
    basis = {}
    first = held(basis, FIRST, 89, buy=1, cost=95)
    assert len(w.breaches(FIRST, {"C1-20k": first})) == 1
    missing = held(basis, NEXT, 89, volume=0)
    assert not w.breaches(NEXT, {"C1-20k": missing}, initial=True)
    watch = missing["positions"][0]["watch"]
    assert (
        watch["asOf"] == FIRST and watch["lowSince"] == FIRST and watch["rate"] is None
    )
    for stamp, value, trigger in [
        ("2030-06-05", 88, False),
        ("2030-06-06", 85.5, True),
        ("2030-06-07", 80, False),
        ("2030-06-10", 91, False),
        ("2030-06-11", 89, True),
    ]:
        r = held(basis, stamp, value)
        assert bool(w.breaches(stamp, {"C1-20k": r})) == trigger
    assert r["positions"][0]["watch"]["lowSince"] == "2030-06-11"
    assert not r["pending"]


def test_current_summary_grouping_and_feishu_retries(tmp_path):
    canonical = tmp_path / "quant-cb"
    shelf = tmp_path / "quant-cb-position-watch"
    daydir = canonical / "forward-v1/days" / FIRST
    daydir.mkdir(parents=True)
    meta = daydir / "meta.json"
    meta.write_text(json.dumps({"day": FIRST, "correction": "old"}))
    pit = canonical / "forward-pit" / (FIRST + ".parquet")
    pit.parent.mkdir()
    pit.write_bytes(b"verified")
    inputs = {FIRST: {"meta": w.digest(meta), "pit": w.digest(pit)}}
    books = SimpleNamespace(
        days=["2030-05-31", FIRST], revision="original", inputs=inputs, meta={FIRST: {}}
    )
    prior = {}
    held(prior, "2030-05-31", 89, buy=2)
    same = held(prior, FIRST, 88)
    accounts = {"C1-20k": same, "C3-20k": same}
    rows = w.breaches(FIRST, accounts, initial=True)
    assert not w.breaches(FIRST, accounts)
    assert len(rows) == 2
    for _ in range(2):
        w.write_events(shelf, books, {"2030-05-31": rows, FIRST: rows}, publish)
    files = list((shelf / "original").glob("*.json"))
    assert len(files) == 1 and files[0].stem == FIRST
    emitted = []

    def failed(_):
        raise TimeoutError

    with sqlite3.connect(":memory:") as db:
        with pytest.raises(RuntimeError):
            notify_results.process(canonical, db, failed, pause=0)
        assert notify_results.process(canonical, db, emitted.append, pause=0) == 1
        assert notify_results.process(canonical, db, emitted.append, pause=0) == 0
        assert not db.execute("select * from failures").fetchall()
    text = emitted[0]
    assert text.count(CODE) == 1 and "C1-20k、C3-20k" in text and "仅提醒" in text
    assert "90 元" in text and "10%" in text and "2030-05-31" in text
    assert "买入" not in text and "卖出" not in text
    pit.write_bytes(b"changed")
    with pytest.raises(ValueError, match="凭证"):
        w.render(files[0], canonical, "original")


def test_watch_receipt_rejects_a_changed_amount(tmp_path):
    folder = tmp_path / "alerts"
    day_folder = tmp_path / "forward-v1/days" / FIRST
    day_folder.mkdir(parents=True)
    meta = day_folder / "meta.json"
    meta.write_text("{}")
    pit = tmp_path / "forward-pit" / (FIRST + ".parquet")
    pit.parent.mkdir()
    pit.write_bytes(b"close")
    books = SimpleNamespace(
        days=[FIRST],
        revision="original",
        inputs={FIRST: {"meta": w.digest(meta), "pit": w.digest(pit)}},
        meta={FIRST: {}},
    )
    items = w.breaches(FIRST, {"C1-20k": held({}, FIRST, 85, buy=1)})
    w.write_events(folder, books, {FIRST: items}, publish)
    path = folder / "original" / (FIRST + ".json")
    data = json.loads(path.read_text())
    data["entries"][0]["mark"] = 111.0
    publish(path, data)
    with pytest.raises(ValueError, match="摘要"):
        w.render(path, tmp_path, "original")
    with pytest.raises(ValueError, match="不一致"):
        w.write_events(folder, books, {FIRST: items}, publish)


def test_prior_alert_does_not_repeat_but_new_condition_gets_one_more_message(tmp_path):
    state = {}
    folder = tmp_path / "alerts"
    times = [FIRST, NEXT, "2030-06-05", "2030-06-06", "2030-06-07"]
    days = {}
    basis = {}
    for i, (day, mark) in enumerate(zip(times, [89, 88, 85, 91, 89], strict=True)):
        days[day] = w.breaches(
            day,
            {"C1-20k": held(state, day, mark, buy=1 if i == 0 else 0, cost=95)},
            initial=i == 0,
        )
        basis[day] = {"meta": day, "pit": day}
    publish(folder / "start.json", {"since": FIRST})
    books = SimpleNamespace(
        days=times, revision="original", meta={d: {} for d in times}, inputs=basis
    )
    w.write_events(folder, books, days, publish)
    assert sorted(p.stem for p in (folder / "original").glob("*.json")) == [
        times[i] for i in (0, 2, 4)
    ]
    assert days[times[2]][0]["watch"]["lowSince"] == FIRST
    assert days[times[2]][0]["watch"]["lossSince"] == times[2]
