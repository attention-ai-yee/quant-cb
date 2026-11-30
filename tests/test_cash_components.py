from decimal import Decimal
from pathlib import Path


def test_only_current_gross_redemption_price_can_supply_interest(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    from window_cash_components import components

    contract = "每张面值100元，赎回价为债券面值加当期应计利息。"
    net = "个人扣税后实际赎回价格为100.10元/张。"
    gross = "本次赎回价格为每张100.13元（债券面值加当期应计利息）。"
    kind = "公告实施强赎"
    assert components(net + contract + gross, kind) == (
        Decimal(100),
        Decimal("0.13"),
        Decimal("100.13"),
    )
    assert components(net + contract, kind) is None
    assert components(contract + "每股派发红利0.165元（含税）。", kind) is None
    assert (
        components(contract + "募集时约定到期赎回价为115元（含最后一期利息）。", kind)
        is None
    )
