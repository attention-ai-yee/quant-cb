"""Close incident regression: private inputs, dual delist and pre-open zero quotes."""

import gzip
import json
from datetime import datetime
from pathlib import Path

import pandas as pd
import pytest

from forward_cb.equity_reserve import TZ
from server.public_backup.compare import digest
from server.reserve import collect

DAY = "2030-12-16"
PREV = "2030-12-13"
BOND, STOCK = "128001.SZ", "002001.SZ"


def test_nightly_tasks_get_only_private_readonly_inputs():
    install = Path("server/install.sh").read_text(encoding="utf8")
    for unit, subsets in (
        ("quant-cb@daily", ["terminal", "reviewed-feed"]),
        ("quant-cb-valuation-ready", ["reviewed-feed"]),
    ):
        conf = Path("server/systemd") / (unit + ".service.d/review-inputs.conf")
        assert conf.is_file()
        body = conf.read_text(encoding="utf8")
        assert (
            "BindPaths=" not in body and "BindReadOnlyPaths=/etc/quant-cb:" not in body
        )
        for sub in subsets:
            var = (
                "QUANT_CB_TERMINALS" if sub == "terminal" else "QUANT_CB_REVIEWED_FEED"
            )
            target = "/run/quant-cb-inputs/" + sub
            assert f"BindReadOnlyPaths=/etc/quant-cb/{sub}:{target}" in body
            assert f"Environment={var}={target}" in body
            assert sub in install
            assert "systemctl show" in install and "-p BindReadOnlyPaths" in install


def test_outdated_exposure_cannot_clear_today(tmp_path):
    state, public, raw = make_inputs(tmp_path)
    newer = state / "forward-v1/days" / "2030-12-14"
    newer.mkdir()
    (newer / "meta.json").write_text("{}")
    assert not evidence(state, public, raw)


def make_inputs(tmp_path):
    state = tmp_path / "state"
    batch = state / "forward-inputs" / PREV
    market = state / "market" / DAY
    book = state / "forward-v1/days" / PREV
    public = tmp_path / "public"
    raw = tmp_path / "reserve"
    for p in (batch, market, book, public, raw):
        p.mkdir(parents=True)
    pd.DataFrame(
        [
            {
                "ts_code": BOND,
                "stk_code": STOCK,
                "delist_date": None,
                "list_date": "20181216",
            }
        ]
    ).to_parquet(batch / "cb_basic.parquet")
    (batch / "manifest.json").write_text(
        json.dumps(
            {
                "day": PREV,
                "files": {"cb_basic.parquet": digest(batch / "cb_basic.parquet")},
            }
        )
    )
    for file in ("holdings.csv", "orders.csv"):
        (book / file).write_text("account,code\n")
    (book / "meta.json").write_text(
        json.dumps(
            {
                "day": PREV,
                "hashes": {
                    name: digest(book / name) for name in ("holdings.csv", "orders.csv")
                },
            }
        )
    )
    (market / "cb_basic.csv").write_text(f"ts_code,delist_date\n{BOND},20301216.0\n")
    (market / "cb_daily.csv").write_text(
        "ts_code,trade_date,vol\n110005.SH,20301216,33\n"
    )
    (market / "summary.json").write_text(json.dumps({"day": DAY}))
    (public / "public.csv").write_text(f"code,date,vol\n{BOND},{DAY},\n")
    archive = public / "em-catalog-1.gz"
    archive.write_bytes(
        gzip.compress(
            json.dumps(
                {
                    "result": {
                        "data": [
                            {
                                "SECUCODE": BOND,
                                "CONVERT_STOCK_CODE": STOCK[:6],
                                "DELIST_DATE": DAY,
                            }
                        ]
                    }
                }
            ).encode()
        )
    )
    (public / "manifest.json").write_text(
        json.dumps(
            {
                "status": "complete",
                "observation": DAY,
                "effective_delistings": [BOND],
                "public_csv_sha256": digest(public / "public.csv"),
                "sources": [{"file": archive.name, "sha256_file": digest(archive)}],
            }
        )
    )
    rows = [""] * 38
    rows[2], rows[6], rows[30] = STOCK[:6], "0", "20301216091000"
    (raw / "tx-0.gz").write_bytes(
        gzip.compress(('v_sz002001="' + "~".join(rows) + '";').encode())
    )
    em = {
        "f5": 0,
        "f12": STOCK[:6],
        "f13": 0,
        "f124": int(datetime(2030, 12, 16, 8, tzinfo=TZ).timestamp()),
    }
    (raw / "em-0.gz").write_bytes(
        gzip.compress(json.dumps({"rc": 0, "data": {"diff": [em]}}).encode())
    )
    return state, public, raw


def evidence(state, public, raw, active=None):
    files = [{"file": p.name, "sha256": digest(p)} for p in raw.glob("*.gz")]
    return collect.inactive_evidence(
        state, DAY, public, PREV, active or {}, {STOCK: "wrong_timestamp"}, raw, files
    )


def test_same_day_delist_is_monitor_only_and_requires_evidence(tmp_path):
    state, public, raw = make_inputs(tmp_path)
    result = evidence(state, public, raw)
    assert result[STOCK]["bonds"] == [BOND]
    assert not evidence(state, public, raw, {"113001.SH": STOCK})
    assert not collect.inactive_evidence(
        state, DAY, public, PREV, {}, {STOCK: "price_difference"}, raw, []
    )
    (state / "market" / DAY / "cb_basic.csv").write_text(
        f"ts_code,delist_date\n{BOND},20301217\n"
    )
    with pytest.raises(ValueError):
        evidence(state, public, raw)


@pytest.mark.parametrize(
    "bad",
    [
        "pending",
        "holding",
        "stock_volume",
        "stale",
        "other_bond",
        "sina_volume",
        "bond_volume",
        "invalid_hash",
    ],
)
def test_one_sided_or_owned_instruments_cannot_be_excluded(tmp_path, bad):
    state, public, raw = make_inputs(tmp_path)
    if bad in {"pending", "holding"}:
        book = state / "forward-v1/days" / PREV
        file = book / ("orders.csv" if bad == "pending" else "holdings.csv")
        file.write_text(f"account,code\nB2-20k,{BOND}\n")
        doc = json.loads((book / "meta.json").read_text())
        doc["hashes"][file.name] = digest(file)
        (book / "meta.json").write_text(json.dumps(doc))
    if bad in {"stock_volume", "stale"}:
        file = raw / "em-0.gz"
        doc = json.loads(gzip.decompress(file.read_bytes()))
        if bad == "stock_volume":
            doc["data"]["diff"][0]["f5"] = 1
        else:
            doc["data"]["diff"][0]["f124"] -= 86400
        file.write_bytes(gzip.compress(json.dumps(doc).encode()))
    if bad == "sina_volume":
        (raw / "sina-1.gz").write_bytes(
            gzip.compress(b'[{"symbol":"sz002001","volume":1}]')
        )
    if bad == "other_bond":
        file = state / "forward-inputs" / PREV / "cb_basic.parquet"
        df = pd.read_parquet(file)
        pd.concat([df, df.assign(ts_code="128002.SZ")]).to_parquet(file)
        file.with_name("manifest.json").write_text(
            json.dumps({"day": PREV, "files": {file.name: digest(file)}})
        )
    if bad == "bond_volume":
        (state / "market" / DAY / "cb_daily.csv").write_text(
            f"ts_code,trade_date,vol\n{BOND},20301216,3\n"
        )
    if bad == "invalid_hash":
        (public / "em-catalog-1.gz").write_bytes(b"corrupted")
    if bad in {"bond_volume", "invalid_hash"}:
        with pytest.raises(ValueError):
            evidence(state, public, raw)
    else:
        assert not evidence(state, public, raw)


def test_review_is_separate_idempotent_and_never_enables_original_fallback(
    tmp_path, monkeypatch
):
    state, public, raw = make_inputs(tmp_path)
    folder = tmp_path / "quant-cb-reserve" / DAY
    folder.mkdir(parents=True)
    capture = tmp_path / "quant-cb-public-quotes" / DAY / "182000-123456"
    capture.parent.mkdir(parents=True)
    public.rename(capture)
    path = folder / "182035-123456-0123456789"
    raw.rename(path)
    source = [{"file": p.name, "sha256": digest(p)} for p in path.glob("*.gz")]
    for name in ("bonds", "equities", "indices"):
        pd.DataFrame(
            {"ts_code": ["000010.SZ" if name == "equities" else "123456.SZ"]}
        ).to_parquet(path / (name + ".parquet"), index=False)
    summary = {
        "date": DAY,
        "ready": False,
        "retrospective": False,
        "indices_ready": True,
        "bonds_ready": True,
        "equities_ready": False,
        "required": 2,
        "equities": 1,
        "suspended": 0,
        "bonds": 1,
        "indices": 1,
    }
    doc = {
        "schema": 1,
        "raw": source,
        "summary": summary,
        "missing": {STOCK: "wrong_timestamp"},
        "issuer_conflicts": [],
        "reference_catalog": PREV,
        "public_manifest_sha256": digest(capture / "manifest.json"),
        "capture": capture.name,
        "universe": sorted([STOCK, "000010.SZ"]),
        "zero_volume": [],
        "files": {p.name: digest(p) for p in path.iterdir()},
    }
    (path / "manifest.json").write_text(json.dumps(doc))
    pointer = {
        **summary,
        "directory": path.name,
        "manifest_sha256": digest(path / "manifest.json"),
    }
    for f in (folder / "closing.json", folder.parent / "latest.json"):
        f.write_text(json.dumps(pointer))
    before = {p: digest(p) for p in [*path.iterdir(), folder / "closing.json"]}
    monkeypatch.setattr(collect, "active_state", lambda _: state)
    monkeypatch.setattr(
        collect,
        "public_source",
        lambda *args: ({}, pd.DataFrame({"ts_code": ["123456.SZ"]})),
    )
    monkeypatch.setattr(
        collect,
        "compare",
        lambda *args: {"verified": 3, "divergences": 0, "reference": "test"},
    )
    first = collect.review_day(tmp_path, DAY)
    second = collect.review_day(tmp_path, DAY)
    assert (
        first == second
        and first["ready"]
        and first["excluded"] == 1
        and first["verified"] == 3
    )
    assert not first["equities_ready"] and first["retrospective"]
    assert {p: digest(p) for p in before} == before
    assert len(list(folder.glob("reviews/*/*.json"))) == 1
    monkeypatch.setattr(
        collect,
        "compare",
        lambda *args: {"verified": 2, "divergences": 1, "reference": "test2"},
    )
    with pytest.raises(ValueError):
        collect.review_day(tmp_path, DAY)
    (path / "equities.parquet").write_bytes(b"changed")
    with pytest.raises(ValueError, match="摘要"):
        collect.review_day(tmp_path, DAY)
