import json
from pathlib import Path

import pytest

from server.board.export import inventory, number
from server.board.pulse import publish


def test_weighted_cost_includes_fee_but_not_redeemed_quantity():
    pos = {}

    def close(hands, side=None, lots=0, amount=0.0, flows=()):
        trades = (
            [{"code": "A", "side": side, "lots": lots, "amount": amount, "fee": 1.0}]
            if side
            else []
        )
        holdings = (
            [{"code": "A", "lots": hands, "value": hands * 1060}] if hands else []
        )
        inventory(
            pos,
            {"fills": trades, "flows": flows, "positions": holdings, "nav": 20000},
            10,
        )
        return holdings

    assert close(1, "buy", 1, 1000)[0]["cost"] == 100.1
    assert close(2, "buy", 1, 1100)[0]["cost"] == 105.1
    held = close(1, "sell", 1, 990)[0]
    assert held["cost"] == 105.1 and held["floating"] == 9
    close(1, flows=[{"code": "A", "kind": "票息"}])
    close(0, flows=[{"code": "A", "kind": "重整结算"}])
    assert not pos
    with pytest.raises(ValueError):
        close(0, "sell", 1, 1000)
    with pytest.raises(ValueError):
        close(2)


def test_atomic_finite_json_and_no_file_leak(tmp_path):
    dest = tmp_path / "snapshot.json"
    publish(dest, {"a": number(float("nan"))})
    with pytest.raises(ValueError):
        publish(dest, {"b": float("inf")})
    assert json.loads(dest.read_text()) == {"a": None}
    assert list(tmp_path.iterdir()) == [dest]


def test_board_requires_auth_for_app_and_both_exports():
    root = Path("server/board")
    routes = (root / "routes.conf").read_text(encoding="utf8")
    assert routes.count("include /etc/nginx/snippets/quant-cb-access.conf;") == 3
    assert "/var/lib/quant-cb/" not in routes
    rules = (root / "access.conf").read_text(encoding="utf8")
    for token in (
        "auth_basic_user_file",
        "no-store",
        "limit_except GET",
        "disable_symlinks on",
        "frame-ancestors 'none'",
    ):
        assert token in rules
    js = (root / "site/board.js").read_text(encoding="utf8")
    assert "https://" not in js and "localStorage" not in js and "open.feishu" not in js
