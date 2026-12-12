"""Offline, synthetic provider responses. These tests never call an external service."""

import gzip
import hashlib
import json
from datetime import date, datetime
from types import SimpleNamespace

import pandas as pd
import pytest

from forward_cb.continuity import Provider
from forward_cb.equity_reserve import TZ, equity, read_stocks, stocks_for_feed
from server.reserve.collect import index_row, reconcile

DAY = date(2032, 4, 7)
NOW = datetime(2032, 4, 7, 18, 44, tzinfo=TZ)
STAMP = "20320407"
CODES = {"688002.SH", "002452.SZ", "603213.SH"}
STOP = pd.DataFrame(
    {"ts_code": ["603213.SH"], "trade_date": [STAMP], "suspend_type": ["S"]}
)


def sample(code, shares=123456):
    ticker = code[:6]
    tx = [""] * 38
    tx[2], tx[3], tx[5], tx[6], tx[30], tx[33], tx[34] = (
        ticker,
        "11.54",
        "11.25",
        str(shares if ticker.startswith("688") else round(shares / 100)),
        STAMP + "155915",
        "11.65",
        "11.20",
    )
    em = {
        "f12": ticker,
        "f13": 1 if code.endswith(".SH") else 0,
        "f2": 11.54,
        "f5": round(shares / 100),
        "f17": 11.25,
        "f15": 11.65,
        "f16": 11.20,
        "f124": int(datetime(2032, 4, 7, 15, 30, tzinfo=TZ).timestamp()),
    }
    sina = {
        "symbol": code[-2:].lower() + ticker,
        "ticktime": "15:30:01",
        "volume": shares,
        "trade": 11.54,
        "open": 11.25,
        "high": 11.65,
        "low": 11.20,
    }
    return tx, em, sina


def test_share_units_and_dates_preserved():
    for c in ("688002.SH", "002452.SZ"):
        tx, em, sina = sample(c)
        assert equity(tx, em, sina, str(DAY)) == (
            "confirmed",
            {"close": 11.54, "vol": 1234.56},
        )
        assert equity(tx, {**em, "f124": 1}, sina, str(DAY))[0] == "wrong_timestamp"
        assert (
            equity(tx, em, {**sina, "trade": 11.55}, str(DAY))[0] == "price_difference"
        )
        assert (
            equity(tx, em, {**sina, "volume": 12345600}, str(DAY))[0]
            == "volume_difference"
        )
        assert equity(tx, em, {}, str(DAY))[1] is None
        assert equity(tx, em, {**sina, "ticktime": "14:58:00"}, str(DAY))[1] is None
        assert index_row(tx, em, {}, str(DAY))["support"] == "eastmoney"
        assert (
            index_row(
                tx,
                em,
                {"open": 11.25, "high": 11.65, "low": 11.20, "close": 11.56},
                str(DAY),
            )
            is None
        )
        tx[30] = STAMP + "145900"
        assert equity(tx, em, sina, str(DAY))[0] == "wrong_timestamp"


def reserve(root, retro=False):
    batch = root / str(DAY) / "184400-000000-0123456789"
    batch.mkdir(parents=True)
    txs, ems, sinas, rows = [], [], [], []
    for c in sorted(CODES):
        halted = c in set(STOP.ts_code)
        tx, em, sina = sample(c, 0 if halted else 123456)
        txs.append("v_" + sina["symbol"] + '="' + "~".join(tx) + '";')
        ems.append(em)
        sinas.append(sina)
        if not halted:
            rows.append(
                {"ts_code": c, "trade_date": STAMP, "close": 11.54, "vol": 1234.56}
            )

    def write(filename, content):
        b = content if isinstance(content, bytes) else json.dumps(content).encode()
        (batch / filename).write_bytes(b)
        return hashlib.sha256(b).hexdigest()

    raw = []
    for k, host, body in (
        ("tx", "qt.gtimg.cn", "".join(txs)),
        ("em", "push2.eastmoney.com", json.dumps({"rc": 0, "data": {"diff": ems}})),
        ("sina", "vip.stock.finance.sina.com.cn", json.dumps(sinas)),
    ):
        name = k + "-1.gz"
        raw.append(
            {
                "file": name,
                "url": "https://" + host + "/",
                "at": NOW.isoformat(),
                "sha256": write(name, gzip.compress(body.encode())),
            }
        )
    doc = {
        "schema": 1,
        "summary": {
            "date": str(DAY),
            "at": NOW.isoformat(),
            "retrospective": retro,
            "equities_ready": True,
        },
        "raw": raw,
        "files": {
            "equities.parquet": write(
                "equities.parquet", pd.DataFrame(rows).to_parquet(index=False)
            )
        },
        "zero_volume": ["603213.SH"],
        "missing": {},
        "issuer_conflicts": [],
        "universe": sorted(CODES),
    }
    digest = write("manifest.json", doc)
    (batch.parent / "closing.json").write_text(
        json.dumps({"directory": batch.name, "manifest_sha256": digest})
    )
    return batch


def test_guard_and_automatic_recovery(tmp_path, monkeypatch):
    batch = reserve(tmp_path)

    def unavailable(*args):
        raise TimeoutError()

    monkeypatch.setenv("QUANT_CB_STOCK_RESERVE", str(tmp_path))
    monkeypatch.delenv("TUSHARE_BACKUP_TOKEN", raising=False)
    from forward_cb import equity_reserve

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW

    monkeypatch.setattr(equity_reserve, "datetime", Clock)
    client = Provider(
        tmp_path, SimpleNamespace(frame=unavailable), directory=tmp_path / "reviewed"
    )
    client.begin(DAY)
    df = stocks_for_feed(client, DAY, CODES, STOP)
    assert len(df) == 2 and df.vol.eq(1234.56).all() and df.trade_date.eq(STAMP).all()
    assert client.log[-1]["source"] == "equity-reserve" and client.log[-1]["rows"] == 2
    client.primary = SimpleNamespace(
        frame=lambda *args: pd.DataFrame({"unmodified": [1]})
    )
    assert list(stocks_for_feed(client, DAY, CODES, STOP)) == ["unmodified"]
    with pytest.raises(ValueError, match="停牌"):
        read_stocks(tmp_path, DAY, CODES, STOP.iloc[:0], now=NOW)
    with pytest.raises(ValueError, match="名录"):
        read_stocks(tmp_path, DAY, CODES | {"600000.SH"}, STOP, now=NOW)
    with pytest.raises(ValueError, match="收盘后"):
        read_stocks(tmp_path, DAY, CODES, STOP, now=NOW.replace(hour=14))
    (batch / "sina-1.gz").write_bytes(b"changed")
    with pytest.raises(ValueError, match="摘要"):
        read_stocks(tmp_path, DAY, CODES, STOP, now=NOW)


def test_retrospective_archive_never_authorizes_replay(tmp_path):
    reserve(tmp_path, True)
    with pytest.raises(ValueError, match="条件"):
        read_stocks(tmp_path, DAY, CODES, STOP, now=NOW)
    a = pd.DataFrame({"ts_code": ["first", "second"], "close": [100.0, 101.0]})
    b = pd.DataFrame({"ts_code": ["second", "third"], "close": [101.004, 98.0]})
    assert reconcile(a, b, ["close"], 0.00501) == (1, ["first", "third"])
    assert reconcile(a, b, ["close"], 0.00051) == (0, ["first", "second", "third"])


def test_empty_daily_can_recover_but_not_data_conflict(tmp_path, monkeypatch):
    from forward_cb import equity_reserve

    monkeypatch.setenv("QUANT_CB_STOCK_RESERVE", str(tmp_path))
    monkeypatch.delenv("TUSHARE_BACKUP_TOKEN", raising=False)
    client = Provider(tmp_path, SimpleNamespace(frame=lambda *args: pd.DataFrame()))
    client.begin(DAY)
    calls = []

    def fake_check(folder, day, issuers, suspended):
        calls.append(day)
        return pd.DataFrame({"ts_code": ["688002.SH"]}), "sealed"

    monkeypatch.setattr(equity_reserve, "read_stocks", fake_check)
    assert len(stocks_for_feed(client, DAY, CODES, STOP)) == 1
    assert calls == [DAY]

    def conflict(*args):
        raise ValueError("signed export hash mismatch")

    monkeypatch.setattr(client, "frame", conflict)
    with pytest.raises(ValueError, match="mismatch"):
        stocks_for_feed(client, DAY, CODES, STOP)
    assert calls == [DAY]


def test_tampered_or_wrong_source_blocks_even_with_updated_manifest(tmp_path):
    batch = reserve(tmp_path)
    doc = json.loads((batch / "manifest.json").read_text())
    doc["raw"][0]["url"] = "https://example.org/fake"
    original = json.dumps(doc).encode()
    (batch / "manifest.json").write_bytes(original)
    path = batch.parent / "closing.json"
    entry = json.loads(path.read_text())
    entry["manifest_sha256"] = hashlib.sha256(original).hexdigest()
    path.write_text(json.dumps(entry))
    with pytest.raises(ValueError, match="来源"):
        read_stocks(tmp_path, DAY, CODES, STOP, now=NOW)
