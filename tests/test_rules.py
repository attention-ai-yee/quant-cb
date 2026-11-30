import numpy as np
import pandas as pd
import pytest

from quant_cb.config import load
from quant_cb.strategy import (
    choose,
    fee,
    parity,
    present_value,
    rank_pool,
    targets,
    yield_to_maturity,
)


def test_price_and_yield():
    assert parity(9.2, 10) == pytest.approx(92)
    flows = [1.5, 1.8, 110]
    assert present_value(flows, 0.04) == pytest.approx(100.90, abs=0.01)
    assert [
        100 * yield_to_maturity(flows, p) for p in (115, 100, 95, 85)
    ] == pytest.approx([-0.5, 4.3, 6.1, 10.2], abs=0.05)
    for price in (115, 100, 95, 85):
        assert present_value(flows, yield_to_maturity(flows, price)) == pytest.approx(
            price
        )


def test_scores():
    cfg = load()
    df = pd.DataFrame(
        {
            "close": [98, 112, 125, 92, 105],
            "premium": [15, 8, 3, 70, 25],
            "eligible": True,
        },
        index=list("abcde"),
    )
    ranks = rank_pool(df, cfg)
    assert ranks.sort_values("rank_A").index.tolist() == list("abced")
    assert ranks.sort_values("rank_B").index.tolist() == list("abcde")
    np.testing.assert_allclose(ranks.score_B, [0.625, 0.5, 0.5, 0.5, 0.375])


def test_fees_and_lots():
    cfg = load()
    for floor, sh, sz in [(5, 5, 5), (1, 1, 1.15), (0, 0.23, 1.15)]:
        cfg.execution.min_commission_yuan = floor
        assert fee(1150, cfg, "110001.SH") == pytest.approx(sh)
        assert fee(1150, cfg, "123001.SZ") == pytest.approx(sz)
    cfg.execution.commission_rate = 0
    prices = [
        97.2,
        97.9,
        98.2,
        98.3,
        98.9,
        100,
        100.8,
        106.4,
        107.7,
        109.6,
        109.9,
        112.2,
        113.1,
        116.8,
        122.5,
    ]
    pool = pd.DataFrame(
        {"close": prices, "industry": range(15), "issuer": range(15)},
        index=list(map(str, range(15))),
    )
    lots = targets(pool, {}, 20000, cfg)
    assert list(lots.values()) == [2] * 4 + [1] * 11
    assert 20000 - sum(
        lots[c] * 10 * pool.at[c, "close"] * 1.001 for c in lots
    ) == pytest.approx(169, abs=2)


def test_selection():
    cfg = load()
    assert choose(0.1, 0.2, 0.11, 0.2, cfg) == "B"
    assert choose(0.1, 0.2, 0.12, 0.201, cfg) == "A"
