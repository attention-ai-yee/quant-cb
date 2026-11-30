from types import SimpleNamespace

import pytest

from quant_cb import research
from quant_cb.config import load


@pytest.mark.parametrize(
    ("expected", "changed", "count"), [("B", "D0", 2), ("A", "D4", 3)]
)
def test_changed_development_conclusion_stops_at_first_available_decision(
    monkeypatch, tmp_path, expected, changed, count
):
    calls = []
    monkeypatch.setattr(research, "simulate", lambda *args: None)

    def save(result, market, config, score, mode, style, variant, root):
        calls.append((score, style))
        return root / str(len(calls)), {
            "cagr": 0.19 if style == "B2" else 0.18,
            "max_drawdown": 0.15,
            "annual_returns": {"2019": 0.18},
            "top5_profit_share": 0.30,
            "excess_vs_b1": 0.10,
        }

    monkeypatch.setattr(research, "save", save)
    decisions = {"D0": expected, **{f"D{i}": True for i in range(1, 8)}}
    with pytest.raises(ValueError, match=changed + " 结论改变"):
        research.development(
            SimpleNamespace(source="test", snapshot="fixture"),
            load(),
            tmp_path,
            expected_decisions=decisions,
        )
    assert len(calls) == count
