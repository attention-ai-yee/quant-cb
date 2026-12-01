import json

import pandas as pd
import pytest

from forward_cb.models import SNAPSHOT, SPEC, admission, weekly_ic
from quant_cb.config import load
from quant_cb.demo import demo_market


@pytest.mark.parametrize(
    ("mean", "positive", "ok"),
    [(0.03, 0.55, True), (0.029999, 0.99, False), (0.9, 0.549999, False)],
)
def test_admission_uses_both_unrounded_criteria(tmp_path, mean, positive, ok):
    evidence = {
        "model_config_sha256": SPEC,
        "holdout_snapshot": SNAPSHOT,
        "overall": {"mean_rank_ic": mean, "positive_share": positive},
        "both_pass": ok,
    }
    path = tmp_path / "evidence.json"
    path.write_text(json.dumps(evidence))
    assert admission(path)["included"] == ok


def test_price_ic_later_horizons_use_the_individual_week():
    cfg = load()
    market = demo_market(cfg)
    weeks = pd.date_range("2019-01-04", "2019-02-15", freq="W-FRI")
    sig = pd.Timestamp("2019-01-11")
    a, b = "110008.SH", "110009.SH"
    rows = pd.MultiIndex.from_product([[sig], [a, b]], names=["day", "code"])
    snapshots = pd.DataFrame({"price_score": [1.0, 2.0]}, index=rows)
    # Week 1 prefers the higher score; week 2 reverses, although its cumulative
    # two-week outcome would still have preferred that same higher score.
    for day, pa, pb in [
        ("2019-01-14", 100, 100),
        ("2019-01-21", 100, 110),
        ("2019-01-28", 101, 109),
    ]:
        for code, price in [(a, pa), (b, pb)]:
            market.panel.loc[
                (pd.Timestamp(day), code), ["open", "pre_close", "vol"]
            ] = [price, price, 100]
    ranks = weekly_ic(market, cfg, snapshots, weeks, price_horizons=(1, 2)).set_index(
        "horizon"
    )
    assert ranks.at[1, "rank_ic"] == pytest.approx(1.0)
    assert ranks.at[2, "rank_ic"] == pytest.approx(-1.0)
    # Latest week is never treated as a completed exit without a later open.
    late = pd.concat({weeks[-1]: snapshots.droplevel("day")}, names=["day", "code"])
    waiting = weekly_ic(market, cfg, late, weeks, price_horizons=(1,))
    assert waiting.pairs.tolist() == [0]
    assert waiting.rank_ic.isna().all()
