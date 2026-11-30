from pathlib import Path

import pytest


def test_named_implementation_and_after_close_stop(monkeypatch):
    pytest.importorskip("bs4")
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    from event_gaps import close_stop, explicit_call

    assert explicit_call("关于实施“样本转债”赎回的第一次提示性公告", "样本转债")
    assert explicit_call("关于“样本转债”赎回及摘牌的公告", "样本转债")
    assert not explicit_call("关于实施“另一转债”赎回的公告", "样本转债")
    assert not explicit_call("关于可能提前赎回样本转债的公告", "样本转债")
    assert not explicit_call("关于样本转债赎回公告的更正公告", "样本转债")
    clause = "2020年4月8日收市后，未实施转股的“样本转债”将全部冻结，停止交易"
    assert close_stop(clause, "样本转债", "20200408")
    assert not close_stop(clause, "样本转债", "20200409")
    assert not close_stop(
        clause.replace("停止交易", "停止转股"), "样本转债", "20200408"
    )


def test_disclosure_classification(monkeypatch):
    pytest.importorskip("akshare")
    pytest.importorskip("bs4")
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    from akshare_fill import labelled_date, status

    category = "其他|赎回提示性公告"
    assert status("关于预计满足可转债赎回条件的提示性公告", category) == "公告提示强赎"
    assert status("关于已满足提前赎回条件的公告", category) == "已满足强赎条件"
    assert status("关于不提前赎回样本转债的公告", category) == "公告不强赎"
    assert status("关于取消实施赎回的公告", category) is None
    assert status("关于不提前赎回承诺期届满的公告", category) is None
    assert status("董事会关于是否行使提前赎回权的公告", category) is None
    assert (
        labelled_date(
            "发行人到账日：2023年3月2日；投资者赎回款到账日：2023年3月8日",
            "投资者赎回款到账日",
        )
        == "20230308"
    )
    assert (
        labelled_date("摘牌日：2022年11月1日，更正后摘牌日：2022年11月2日", "摘牌日")
        is None
    )
