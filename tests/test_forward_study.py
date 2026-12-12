"""All prospective diagnostics use generated observations, including the end-to-end archive."""

import json
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from quant_cb.config import load
from quant_cb.settlement import Settlement
from research_forward import diagnostics as d
from research_forward import lab
from research_forward import samples as s
from research_forward.books import ACCOUNTS, Books, read, sha


def put(file, obj):
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(json.dumps(obj), encoding="utf8")


def test_calendar_guard_before_any_old_data_or_model(tmp_path, monkeypatch):
    # An impossible-to-decode, otherwise visible old book must never be opened.
    bad = tmp_path / "forward-v1/days/2026-12-31/meta.json"
    bad.parent.mkdir(parents=True)
    bad.write_bytes(bytes([255]))

    def forbidden(*args, **kw):
        pytest.fail("read data or accessed model before calendar gate")

    monkeypatch.setattr(lab, "Books", forbidden)
    monkeypatch.setattr(lab, "frozen_booster", forbidden)
    assert not lab.readiness(tmp_path)["calendar_ready"]
    for day in pd.bdate_range("2027-01-04", periods=20).strftime("%Y-%m-%d"):
        put(
            bad.parents[1] / day / "meta.json",
            {"day": day, "week_end": bool(pd.Timestamp(day).weekday() == 4)},
        )
    before = set(tmp_path.rglob("*"))
    with pytest.raises(ValueError, match="新数据不足"):
        lab.run(tmp_path, tmp_path / "out")
    assert set(tmp_path.rglob("*")) == before
    assert lab.readiness(tmp_path)["weeks_with_next_open"] == 3


def mock_quotes(n=50):
    dates = pd.bdate_range("2030-02-04", periods=n)
    history = {
        t: SimpleNamespace(
            vol=10.0,
            open=100.0 + i,
            close=100.0 + i,
            listed_days=30,
            pre_close=99.0 + i,
            after_delist=False,
            rating="AA",
            terminal_kind=None,
            terminal=False,
            delist_today=False,
            redemption=False,
        )
        for i, t in enumerate(dates)
    }
    return SimpleNamespace(
        sessions=dates, quotes={"A": history}, settlements={}, coupons={}
    )


def test_coupons_sale_order_and_delayed_open():
    q = mock_quotes()
    days = q.sessions
    cfg = load()
    q.coupons[days[1], "A"] = (days[2], 2.0)
    q.coupons[days[6], "A"] = (days[8], 3.0)
    ret, end, reason = s.price_label(q, cfg, "A", 1, 6)
    assert reason == "open" and end == days[6]
    assert ret == pytest.approx((106 + 1.6) / 101 - 1)
    q.quotes["A"][days[6]].vol = 0.0
    ret, end, reason = s.price_label(q, cfg, "A", 1, 6)
    assert reason == "delayed_open" and end == days[8]
    assert ret == pytest.approx((107 + 4.0) / 101 - 1)
    q.coupons[days[6], "A"] = (days[-1] + pd.DateOffset(days=1), 3.0)
    assert s.price_label(q, cfg, "A", 1, 6)[2] == "coupon_pending"
    q.quotes["A"][days[1]].vol = 0.0
    assert s.price_label(q, cfg, "A", 1, 6)[2] == "entry_untradable"


def test_default_unverified_delist_and_credit_censoring():
    q = mock_quotes()
    days = q.sessions
    ratings = {"AA": 1, "A+": 2}

    def label():
        return s.credit_label(q, ratings, "A", 0)

    assert label() == (0.0, days[20], "no_event")
    assert s.credit_label(q, ratings, "A", 30)[2] == "window_censored"
    event = q.quotes["A"][days[4]]
    event.rating = "A+"
    assert label() == (1.0, days[4], "downgrade")
    event.rating = None
    assert label()[2] == "incomplete_history"
    event.delist_today = True
    q.settlements[days[4], "A"] = "unknown"
    assert label()[2] == "competing_exit" and np.isnan(label()[0])
    assert s.price_label(q, load(), "A", 1, 6)[2] == "settlement_unknown"
    event.terminal = True
    event.terminal_kind = "default"
    q.settlements[days[4], "A"] = Settlement("default", 0.0)
    assert label() == (1.0, days[4], "confirmed_default")
    assert s.price_label(q, load(), "A", 1, 6) == (-1.0, days[4], "default")
    q.settlements[days[4], "A"] = Settlement(
        "restructuring", 100.504, components={"source": "synthetic"}
    )
    ret, end, reason = s.price_label(q, load(), "A", 1, 6)
    assert (
        reason == "restructuring_estimated"
        and end == days[4]
        and ret == pytest.approx(100.504 / 101 - 1)
    )
    del q.quotes["A"][days[2]]
    assert s.price_label(q, load(), "A", 1, 6)[2] == "quote_missing"


def test_observed_terms_are_not_backdated_and_coupon_calendar(tmp_path):
    cfg = load()
    state = SimpleNamespace(redemption_terms={}, redemption_resets={}, restructuring={})
    day = pd.Timestamp("2030-12-31")
    terms = pd.DataFrame(
        {
            "ts_code": ["A", "B"],
            "ann_date": ["20301231", "20301201"],
            "pay_date": ["20310102", "20310106"],
            "interest_per_bond": [0.5, 0.6],
        }
    )
    terms.to_parquet(tmp_path / "redemption_terms.parquet")
    pd.DataFrame(
        [{"ts_code": "B", "ann_date": "20301220", "is_call": "公告不强赎"}]
    ).to_parquet(tmp_path / "cb_call.parquet")
    s.add_disclosures(state, tmp_path, day, cfg)
    assert state.redemption_terms["A"].index[0] == pd.Timestamp("2031-01-01")
    assert (
        state.redemption_terms["B"].index[0] == state.redemption_resets["B"][0] == day
    )
    basic = pd.DataFrame(
        [
            {
                "ts_code": "C",
                "rate_clause": "20300101-20301231，票面利率：0.73%",
                "maturity_date": "20350101",
                "list_date": "20290101",
                "delist_date": None,
            }
        ]
    )
    cal = pd.DataFrame(
        {"is_open": [1, 0, 1], "cal_date": ["20301231", "20310101", "20310102"]}
    )
    assert s.coupon_records(basic, cal, day) == {
        (day, "C"): (pd.Timestamp("2031-01-02"), 0.73)
    }
    with pytest.raises(ValueError, match="日历"):
        s.coupon_records(basic, cal.iloc[:2], day)


def test_minimum_variance_caps_and_regime_no_lookahead():
    random = np.random.default_rng(777)
    changes = random.normal(size=(60, 4)) * [0.01, 0.02, 0.025, 0.035]
    w = np.array([0.12, 0.18, 0.25, 0.33])
    sector = ["A", "A", "B", "B"]
    minvar, scaled, info = d.minimum_variance(changes, w, sector)
    assert minvar.sum() == pytest.approx(w.sum()) and minvar.min() >= 0
    assert (
        info["vol_fixed"] < info["vol_actual"]
        and info["vol_scaled"] <= info["vol_actual"] + 1e-10
    )
    assert (
        scaled.max() <= w.max() + 1e-8
        and scaled.sum() <= 1 + 1e-8
        and scaled.sum() >= w.sum() - 1e-8
    )
    assert scaled[:2].sum() <= 0.58 + 1e-8 and scaled[2:].sum() <= 0.58 + 1e-8
    values = pd.Series(100 * np.cumprod(1 + random.normal(0, 0.01, 120)))
    first = d.regimes(values)
    assert (
        first.regime.iloc[:60].eq("warmup").all() and first.regime.iloc[60] != "warmup"
    )
    assert first.prior_median.iloc[60] == pytest.approx(first.vol.iloc[20:60].median())
    values.iloc[81:] *= 18
    pd.testing.assert_frame_equal(first.iloc[:81], d.regimes(values).iloc[:81])
    assert d.average_precision(pd.Series([0, 1, 0, 1]), [0.4, 0.4, 0.4, 0.4]) == 0.5
    assert np.isnan(d.average_precision(pd.Series([0, 0]), [0.2, 0.5]))


def synthetic_archive(root):
    rng = np.random.default_rng(1337)
    dates = pd.bdate_range("2027-01-04", periods=d.WEEKS_REQUIRED * 5 + 1)
    codes = [f"11{i:04d}.SH" for i in range(10)]
    net = 100 * np.cumprod(
        1 + rng.normal(0.0004, 0.008, (len(dates), len(codes))), axis=0
    )
    index = 400 * np.cumprod(1 + rng.normal(0.0003, 0.01, len(dates)))
    booster = lab.frozen_booster(load())
    columns = booster.feature_name()
    (root / "forward-pit").mkdir(parents=True)
    basic = pd.DataFrame(
        {
            "ts_code": codes,
            "rate_clause": "—",
            "maturity_date": "20351231",
            "delist_date": None,
            "list_date": "20270101",
        }
    )
    quality = [
        {"feature": name, "eligible_count": len(codes), "missing_count": 0}
        for name in columns
    ]
    for i, day in enumerate(dates):
        stamp = str(day.date())
        folder = root / "forward-v1/days" / stamp
        batch = root / "forward-inputs" / stamp
        folder.mkdir(parents=True)
        batch.mkdir(parents=True)
        week = day.weekday() == 4
        month = day.month != (day + pd.offsets.BDay()).month
        panel = pd.DataFrame(
            {
                "day": day,
                "code": codes,
                "industry": ["S", "T", "U", "V", "V"] * 2,
                "vol": 1000,
                "open": net[i],
                "close": net[i],
                "pre_close": net[max(0, i - 1)],
                "after_delist": False,
                "terminal": False,
                "delist_today": False,
                "listed_days": 100 + i,
                "terminal_day": pd.NaT,
                "redemption": False,
                "terminal_kind": "",
                "call_status": "",
                "redemption_day": pd.NaT,
                "redeem_price": np.nan,
                "rating": [
                    "A+" if (i + j * 4) % 53 == 0 else "AA" for j in range(len(codes))
                ],
            }
        )
        panel.set_index(["day", "code"]).to_parquet(
            root / "forward-pit" / (stamp + ".parquet")
        )
        pd.DataFrame(
            [
                {
                    "ts_code": "000832.CSI",
                    "trade_date": day.strftime("%Y%m%d"),
                    "close": index[i],
                }
            ]
        ).to_parquet(batch / "index_daily.parquet")
        basic.to_parquet(batch / "cb_basic.parquet")
        pd.DataFrame(
            {
                "cal_date": [
                    day.strftime("%Y%m%d"),
                    (day + pd.offsets.BDay()).strftime("%Y%m%d"),
                ],
                "is_open": 1,
            }
        ).to_parquet(batch / "announced_calendar.parquet")
        put(
            batch / "manifest.json",
            {
                "day": stamp,
                "previous": str(dates[i - 1].date()) if i else "2026-12-31",
                "files": {p.name: sha(p) for p in batch.glob("*.parquet")},
            },
        )
        pd.DataFrame(
            {
                "day": stamp,
                "account": ACCOUNTS,
                "nav": 20000.0,
                "cash": 4000.0,
                "count": 4,
            }
        ).to_csv(folder / "accounts.csv", index=False)
        if month:
            pd.DataFrame(
                [
                    [stamp, name, c, v]
                    for name in s.C1
                    for c, v in zip(codes[:4], [2000, 3000, 5000, 6000], strict=True)
                ],
                columns=["day", "account", "code", "value"],
            ).to_csv(folder / "holdings.csv", index=False)
        if week:
            x = pd.DataFrame(
                {c: rng.permutation(len(codes)) / (len(codes) - 1) for c in columns},
                index=codes,
            )
            x.to_json(
                folder / "feature-ranks.json", orient="index", double_precision=15
            )
            put(folder / "feature-quality.json", quality)
            preds = booster.predict(x, num_threads=1)
            pd.DataFrame({"day": stamp, "code": codes, "prediction": preds}).to_csv(
                folder / "model_scores.csv", index=False, float_format="%.17g"
            )
            pd.DataFrame({"day": stamp, "code": codes, "model_score": preds}).to_csv(
                folder / "weekly_snapshot.csv", index=False
            )
        put(
            folder / "meta.json",
            {
                "first": "2026-12-04",
                "day": stamp,
                "week_end": week,
                "month_end": month,
                "hashes": {p.name: sha(p) for p in folder.iterdir()},
            },
        )
    return dates


@pytest.fixture(scope="module")
def stream(tmp_path_factory):
    parent = tmp_path_factory.mktemp("prospective")
    root = parent / "book"
    days = synthetic_archive(root)
    return root, days


def test_prospective_archive_end_to_end(stream):
    root, days = stream
    assert not lab.readiness(root, days[-2].date())["calendar_ready"]
    assert lab.readiness(root)["calendar_ready"]
    with pytest.raises(ValueError, match="正式账本"):
        lab.run(root, root / "oops")
    result = lab.run(root, root.parent / "observations")
    receipt = read(result / "manifest.json")
    assert receipt["through"] == str(days[-1].date())
    assert receipt["files"] == {
        p.name: sha(p) for p in result.iterdir() if p.name != "manifest.json"
    }
    assert receipt["model_sha256"] == lab.MODEL
    assert not (result / "orders.csv").exists()
    assert len(receipt["files"]) == 11
    summary = pd.read_csv(result / "summary.csv")
    totals = summary[summary.regime.eq("all")]
    assert set(totals.task) == {"return_1w", "return_2w", "return_4w", "credit_20d"}
    assert totals.usable_weeks.eq(13).all() and totals.sufficient.all()
    assert totals.loc[totals.task.eq("credit_20d"), "brier"].between(0, 1).all()
    assert (
        totals.loc[totals.task.str.startswith("return_"), "mean_ic"]
        .between(-1, 1)
        .all()
    )
    folds = pd.read_csv(result / "weekly.csv")
    assert folds.newest_label.lt(folds.day).all() and folds.train_weeks.min() == 26
    exposures = pd.read_csv(result / "weights.csv")
    assert (
        not exposures.empty
        and exposures.groupby(["day", "account"]).scaled.sum().max() <= 1 + 1e-8
    )
    assert pd.read_csv(result / "score-contributions.csv").residual.abs().max() <= 1e-8
    with pytest.raises(FileExistsError):
        lab.run(root, root.parent / "observations")


def test_walk_forward_purging_and_score_integrity(stream):
    root, _ = stream
    cfg = load()
    archive = s.from_books(Books(root, start=s.START), cfg)
    original = s.labels(archive, cfg)
    initial = d.evaluate(archive, original)
    first = initial["weekly"].day.min()
    # Changing all validation-period labels never changes the first prediction vector.
    other = original.copy()
    later = other.available.ge(first)
    other.loc[later, "realized"] = 1 - other.loc[later, "realized"]
    altered = d.evaluate(archive, other)

    def at_first(t):
        pairs = t["forecasts"]
        result = pairs.loc[pairs.day.eq(first), "prediction"].to_numpy()
        assert len(result) == 40
        return result

    np.testing.assert_allclose(at_first(initial), at_first(altered), rtol=0, atol=0)
    # An unsettled delayed exit keeps all names in its cohort out of past training.
    code = archive.features.index[0][1]
    history = archive.quotes[code]
    history[archive.sessions[25]] = history[archive.sessions[25]]._replace(vol=0)
    postponed = s.labels(archive, cfg).loc[("return_4w", archive.weeks[0])]
    assert (
        postponed.reason.loc[code] == "delayed_open"
        and postponed.available.eq(archive.sessions[26]).all()
    )
    rare = original.copy()
    rare.loc["credit_20d", "realized"] = 0.0
    credit = d.evaluate(archive, rare)["weekly"].query("task == 'credit_20d'")
    assert credit.status.eq("rare_events").all() and credit.brier.isna().all()
    archive.scores.iloc[0] += 0.01
    with pytest.raises(ValueError, match="无法还原"):
        d.feature_contributions(archive, lab.frozen_booster(cfg))
