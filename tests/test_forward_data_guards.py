import gzip
import json
import sqlite3
from datetime import date
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from forward_cb import continuity, feed, terminal
from forward_cb.runner import TZ
from forward_cb.state import active_state
from quant_cb.config import load
from quant_cb.settlement import SettlementDataError
from server.alerts import feishu_failure, notify_results
from server.public_backup import collect, compare

CODE = "113001.SH"
DAY = date(2026, 12, 10)
STAMP = "20261210"


def dump(path, item):
    path.parent.mkdir(exist_ok=True, parents=True)
    path.write_text(json.dumps(item), encoding="utf8")


@pytest.mark.parametrize(
    "title,kind",
    [
        ("关于对可转换公司债券不予提前赎回的公告", "公告不强赎"),
        ("关于不赎回可转换公司债券的公告", "公告不强赎"),
        ("关于决定不行使可转换公司债券提前赎回权的公告", "公告不强赎"),
        ("关于拟不提前赎回公司可转债的公告", None),
        ("关于可转债预计触发提前赎回的提示", None),
        ("关于本次不提前赎回承诺期限届满的公告", None),
        ("关于转债到期兑付暨摘牌的提示性公告", "公告到期赎回"),
        ("关于提前赎回可转换公司债券的公告", "公告实施强赎"),
    ],
)
def test_negative_or_conditional_redemption(title, kind):
    assert feed.notice_kind(title) == kind


def test_stock_notices_and_ambiguous_issuer():
    one = dict(
        ts_code=CODE,
        stk_code="600012.SH",
        list_date="20200101",
        delist_date="20271231",
        cb_type="CB",
        bond_short_name="案例转债",
    )
    basic = pd.DataFrame([one])
    item = dict(
        title="公司股票可能被终止上市的第二次风险提示公告",
        issuer="600012",
        id="stop",
        time=int(pd.Timestamp("2026-12-10 10:00", tz=TZ).timestamp() * 1000),
    )
    review = []
    assert feed.decisions([item], basic, pd.DataFrame(), STAMP, review=review)[
        "bond_halt"
    ].empty
    assert review
    item["title"] = "关于公司股票终止上市的公告"
    assert feed.decisions([item], basic, pd.DataFrame(), STAMP)["bond_halt"].empty
    item["title"] = "关于可转换公司债券最后交易日的公告"
    multiple = pd.DataFrame(
        [one, dict(one, ts_code="113002.SH", bond_short_name="案例转2")]
    )
    with pytest.raises(ValueError, match="多只"):
        feed.decisions([item], multiple, pd.DataFrame(), STAMP)
    item["title"] = "关于案例转2停止交易的提示"
    assert (
        feed.decisions([item], multiple, pd.DataFrame(), STAMP)[
            "bond_halt"
        ].ts_code.item()
        == "113002.SH"
    )


def test_terminal_verification_and_actual_payment(tmp_path):
    path = tmp_path / "terminal.json"
    basic = pd.DataFrame({"ts_code": [CODE]})
    event = dict(
        ts_code=CODE,
        kind="restructuring",
        ann_date="20261209",
        event_date=STAMP,
        principal_per_bond=100,
        interest_per_bond=0.63,
        cash_limit_yuan=50315,
        source_url="https://a.test/1",
        second_url="https://b.test/2",
    )

    def check(**kwargs):
        dump(
            path,
            dict(observed=STAMP, verified_by="fixture", events=[dict(event, **kwargs)]),
        )
        return terminal.verified_events(path, basic, STAMP)

    for fields in [
        dict(second_url="https://a.test/2"),
        dict(ann_date="20261211"),
        dict(kind="default"),
        dict(kind="delisting"),
        dict(cash_limit_yuan=0),
        dict(cash_per_bond_net=500),
        dict(interest_per_bond=-1),
    ]:
        with pytest.raises(ValueError):
            check(**fields)
    assert (
        check(kind="default", nonpayment_confirmed=True)["terminal"].kind.item()
        == "default"
    )
    assert (
        check(kind="redemption", is_call="公告到期赎回")[
            "redemption_terms"
        ].gross_per_bond.item()
        == 100.63
    )
    assert (
        check(kind="redemption", is_call="公告实施强赎", cash_per_bond_net=100.5)[
            "cb_call"
        ].call_price_tax.item()
        == 100.5
    )
    plan = check()["restructuring"]
    plan["pay_date"] = pd.to_datetime(plan.pay_date)
    plan.index = pd.to_datetime(plan.ann_date)
    market = SimpleNamespace(restructuring={CODE: plan})
    row = SimpleNamespace(
        terminal_kind="restructuring",
        delist_today=True,
        terminal=True,
        call_status="",
        redemption=False,
        terminal_day=pd.Timestamp("2026-12-09"),
    )
    cfg = load()
    assert (
        terminal.checked_settlement(
            market, cfg, row, CODE, pd.Timestamp("2026-12-09"), 10, 99
        )
        is None
    )
    paid = terminal.checked_settlement(
        market, cfg, row, CODE, pd.Timestamp(DAY), 10, 99
    )
    assert (
        paid.price == pytest.approx(100.504)
        and paid.components["interest_per_bond"] == 0.63
    )
    with pytest.raises(SettlementDataError, match="现金档"):
        terminal.checked_settlement(market, cfg, row, CODE, pd.Timestamp(DAY), 1000, 99)
    row.terminal_kind = None
    with pytest.raises(SettlementDataError, match="禁止按违约清零"):
        terminal.checked_settlement(market, cfg, row, CODE, pd.Timestamp(DAY), 10, 99)
    row.terminal_kind = "default"
    assert (
        terminal.checked_settlement(
            market, cfg, row, CODE, pd.Timestamp(DAY), 10, 99
        ).kind
        == "default"
    )


def test_required_issuer_cannot_disappear_from_both_frames():
    scoped = pd.DataFrame({"ts_code": [CODE], "stk_code": ["600012.SH"]})
    bars = pd.DataFrame({"ts_code": [CODE], "vol": [31]})
    daily = pd.DataFrame(
        {
            "ts_code": ["600013.SH"],
            "trade_date": [STAMP],
            "close": [20],
            "adj_factor": [1.5],
        }
    )
    with pytest.raises(ValueError, match="600012.SH"):
        feed.verify_equities(scoped, bars, daily, daily, pd.DataFrame(), STAMP)
    susp = daily.assign(ts_code="600012.SH", suspend_type="S")
    feed.verify_equities(scoped, bars, daily, daily, susp, STAMP)
    with pytest.raises(ValueError, match="adj_factor"):
        feed.verify_equities(
            scoped, bars, susp, susp.assign(adj_factor=np.inf), pd.DataFrame(), STAMP
        )
    with pytest.raises(ValueError, match="600012.SH"):
        feed.verify_equities(
            scoped, bars.assign(vol=0), daily, daily, pd.DataFrame(), STAMP, [CODE]
        )


def test_conflict_is_retried_only_until_sealed(tmp_path, monkeypatch):
    import forward_monitor as monitor

    monkeypatch.setattr(monitor, "STATE", tmp_path)
    market = tmp_path / "market" / str(DAY)

    def save(mismatch):
        dump(market / "summary.json", {"mismatches": int(mismatch)})
        dump(market / "crosscheck.json", [{"matches": not mismatch}])

    save(True)
    assert monitor.prepare_market(DAY)
    assert len(list(tmp_path.glob("market-attempts/*/*/crosscheck.json"))) == 1
    save(False)
    assert not monitor.prepare_market(DAY)
    dump(tmp_path / "forward-inputs" / str(DAY) / "manifest.json", {})
    save(True)
    with pytest.raises(ValueError, match="更正"):
        monitor.prepare_market(DAY)
    assert market.is_dir()


@pytest.mark.parametrize(
    "field,value",
    [("close", np.inf), ("high", 95), ("low", 103), ("amount", 0), ("vol", -1)],
)
def test_invalid_bar(field, value):
    import forward_monitor as monitor

    frame = pd.DataFrame(
        [
            dict(
                ts_code=CODE,
                vol=1,
                open=100,
                high=102,
                low=99,
                close=100,
                pre_close=99,
                amount=0.1,
            )
        ]
    )
    assert monitor.invalid_bars(frame) == []
    assert monitor.invalid_bars(frame.assign(**{field: value})) == [CODE]


def deliberate_failure(*_):
    raise TimeoutError("synthetic outage")


@pytest.mark.parametrize("api", continuity.REQUIRED)
def test_each_dependency_recovers_or_fails_closed(tmp_path, monkeypatch, api):
    monkeypatch.delenv("TUSHARE_BACKUP_TOKEN", raising=False)
    failed = SimpleNamespace(frame=deliberate_failure)
    ok = SimpleNamespace(frame=lambda *_: "from alternate")
    provider = continuity.Provider(tmp_path, failed, ok, tmp_path / "fallback")
    provider.begin(DAY)
    params = {"trade_date": STAMP}
    assert provider.frame(api, params) == "from alternate"
    assert provider.log[0]["source"] == "tushare-backup"
    provider.alternate = None
    with pytest.raises(ValueError, match=api):
        provider.frame(api, params)
    assert provider.log[-1]["source"] == "unavailable"


def test_sealed_calendar_has_no_guessed_open_days(tmp_path):
    path = tmp_path / "forward-inputs" / str(DAY)
    path.mkdir(parents=True)
    cal = path / "announced_calendar.parquet"
    pd.DataFrame(
        {"cal_date": ["20261210", "20261211", "20261212"], "is_open": [1, 1, 0]}
    ).to_parquet(cal)
    dump(
        path / "manifest.json",
        dict(day=str(DAY), files={cal.name: feed.file_hash(cal)}),
    )
    params = dict(exchange="SSE", start_date=STAMP, end_date="20261212")
    assert continuity.archived_calendar(tmp_path, params).is_open.tolist() == [1, 1, 0]
    assert (
        continuity.archived_calendar(tmp_path, dict(params, end_date="20261213"))
        is None
    )
    cal.write_bytes(b"changed")
    with pytest.raises(ValueError, match="摘要"):
        continuity.archived_calendar(tmp_path, params)


def test_verified_export_binds_fields_date_and_payload(tmp_path):
    DAY, STAMP = date(2020, 12, 10), "20201210"
    api, params, fields = "daily", dict(trade_date=STAMP), "ts_code,trade_date,close"
    key = continuity.key_for(api, params, fields)
    root = tmp_path / str(DAY) / api / key
    root.mkdir(parents=True)
    payload = root / "response.parquet"
    pd.DataFrame([dict(ts_code="600012.SH", trade_date=STAMP, close=12)]).to_parquet(
        payload
    )
    doc = dict(
        day=str(DAY),
        query_sha256=key,
        sources=["https://a.test", "https://b.test"],
        verified_by="fixture",
        observed_at=str(DAY) + "T18:10:00+08:00",
        complete=True,
        units="tushare",
        rows=1,
        response_sha256=feed.file_hash(payload),
    )
    dump(root / "manifest.json", doc)
    assert (
        continuity.reviewed_frame(tmp_path, DAY, api, params, fields)[0].close.item()
        == 12
    )
    assert continuity.reviewed_frame(tmp_path, DAY, api, params, "") is None
    payload.write_bytes(b"changed")
    with pytest.raises(ValueError):
        continuity.reviewed_frame(tmp_path, DAY, api, params, fields)


def test_dual_delisting_review_requires_whole_evidence(tmp_path):
    assert not collect.listed_on(
        dict(LISTING_DATE="2020-01-01", DELIST_DATE=str(DAY)), str(DAY)
    )
    catalog = pd.DataFrame({"ts_code": [CODE], "delist_date": [20261210.0]})
    raw = tmp_path / "em-catalog-1.gz"
    raw.write_bytes(
        gzip.compress(
            json.dumps(
                {"result": {"data": [dict(SECUCODE=CODE, DELIST_DATE=str(DAY))]}}
            ).encode()
        )
    )
    opts = dict(
        sources=[dict(file=raw.name)],
        status="partial",
        errors={"uncorroborated-listed": [CODE]},
        exchange_open=True,
        em_listed_no_current_tencent_quote=[CODE],
        same_session_both_market_indices=True,
        traded=1,
        traded_sina_seven_field_matches=1,
        traded_em_close_differences={},
        traded_no_em_valuation=[],
        em_listed_prefix_universe=1,
        em_valuation_prefix_universe=1,
    )
    df = pd.DataFrame({"vol": [np.nan]}, index=[CODE])
    check = lambda m, c, p, q: compare.delisting_evidence(
        m, tmp_path, c, p, q, str(DAY)
    )
    assert check(opts, catalog, df, df)[0]["code"] == CODE
    for args in (
        (opts, catalog.assign(delist_date=20261211), df, df),
        (opts, catalog, df.assign(vol=1), df),
        (opts, catalog, df, df.assign(vol=1)),
        (dict(opts, errors={"other": 1}), catalog, df, df),
        (dict(opts, traded_sina_seven_field_matches=0), catalog, df, df),
    ):
        with pytest.raises(ValueError):
            check(*args)


def test_new_failures_are_distinct_and_progress_once(tmp_path, monkeypatch):
    path = tmp_path / "quant-cb-public-quotes/latest-faults.json"
    dump(path, ["2026-12-10/ValueError/0000000001"])
    a = feishu_failure.detail_status("public-compare", "exit-code", "1", tmp_path)
    dump(path, ["2026-12-11/ValueError/0000000001"])
    assert a != feishu_failure.detail_status(
        "public-compare", "exit-code", "1", tmp_path
    )
    monkeypatch.setattr(
        notify_results,
        "events",
        lambda *_: iter(
            [
                ("awaiting-signal/2026-12-11", lambda: ["first"]),
                ("awaiting-signal/2026-12-11", lambda: ["second"]),
            ]
        ),
    )
    with sqlite3.connect(":memory:") as db:
        sent = []
        assert notify_results.process(
            tmp_path, db, sent.append, pause=0
        ) == 1 and sent == ["first"]
        assert notify_results.process(tmp_path, db, sent.append, pause=0) == 0


def test_invalid_state_pointer_cannot_escape(tmp_path):
    dump(tmp_path / "forward-v1/active.json", {"id": "../../other"})
    with pytest.raises(ValueError):
        active_state(tmp_path)


def test_late_balance_is_visible_only_from_actual_observation(tmp_path, monkeypatch):
    from quant_cb.store import Store

    raw = pd.DataFrame(
        [
            dict(
                ts_code=CODE,
                publish_date="20261209",
                end_date="20261209",
                remain_size=100.0,
            ),
            dict(
                ts_code="113002.SH",
                publish_date="20261209",
                end_date="20261209",
                remain_size=200.0,
            ),
            dict(
                ts_code="113003.SH",
                publish_date="20261209",
                end_date="20261209",
                remain_size=300.0,
            ),
        ]
    )
    previous = tmp_path / "forward-inputs/2026-12-09"
    previous.mkdir(parents=True)
    dump(previous / "manifest.json", {})
    raw.iloc[:2].to_parquet(previous / "cb_share.parquet")
    daily = raw.iloc[[0]].assign(
        ts_code="113004.SH", publish_date=STAMP, end_date=STAMP
    )

    def provider(api, params):
        if params["start_date"] == STAMP:
            return daily
        return raw.assign(remain_size=[100.0, 10, 300])

    frame, audit = feed.balance_observations(
        tmp_path, DAY, STAMP, provider, observed=date(2026, 12, 11)
    )
    assert set(frame.ts_code) == {"113003.SH", "113004.SH"}
    assert len(audit["late"]) == 1 and len(audit["quarantined_revisions"]) == 1
    new = tmp_path / "forward-inputs" / str(DAY)
    dump(new / "manifest.json", {})
    frame.to_parquet(new / "cb_share.parquet")
    store_dir = tmp_path / "history"
    Store(store_dir).db.close()
    monkeypatch.setattr(feed, "BASE", store_dir)
    store = feed.open_store(tmp_path, "2026-12-11")
    try:
        result = store.read("cb_share", "20261211").set_index("ts_code")
        assert result.at["113003.SH", "available_date"] == "20261211"
        assert result.at["113002.SH", "remain_size"] == 200.0
        assert result.at[CODE, "available_date"] == "20261209"
    finally:
        store.db.close()
