"""Independently reconcile sealed closes with archived, validated public captures."""

import gzip
import hashlib
import json
import re
import sys
from datetime import datetime, time
from pathlib import Path
from tempfile import TemporaryDirectory
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
from quant_cb.config import load
from quant_cb.strategy import instrument_mask

FIELDS = ("open", "high", "low", "close", "pre_close", "vol", "amount")
TOLERANCE = 0.00051
START = "2026-12-01"  # First independent production capture


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def read(path):
    return json.loads(path.read_text(encoding="utf8"))


def complete(m):
    if "status" in m:
        return m["status"] == "complete"
    return (
        m.get("same_session_both_market_indices")
        and not m["errors"]
        and m.get("traded", 0) > 0
        and m["traded"] == m["traded_sina_seven_field_matches"]
        and not m["traded_em_close_differences"]
        and not m["traded_no_em_valuation"]
        and m["em_listed_prefix_universe"]
        and m["em_valuation_prefix_universe"]
    )


def differences(primary, public, scope):
    traded = primary.loc[primary.index.isin(scope) & primary.vol.gt(0), list(FIELDS)]
    quotes = public.loc[public.index.isin(scope) & public.vol.gt(0), list(FIELDS)]
    # Outer alignment catches trades reported by only one of the two sources.
    delta = quotes.subtract(traded)
    matches = np.isfinite(delta).all(axis=1) & delta.abs().le(TOLERANCE).all(axis=1)
    return delta, {
        "scoped_traded": len(traded),
        "public_traded": len(quotes),
        "seven_price_vol_amount_all_agree": int(matches.sum()),
        "missing_public": sorted(traded.index.difference(quotes.index)),
        "missing_primary": sorted(quotes.index.difference(traded.index)),
        "mismatched": delta.index[~matches].tolist(),
        "passed": bool(len(traded) and matches.all()),
    }


def delisting_evidence(manifest, capture, catalog, primary, quotes, day):
    """Reopen only the old inclusive-end case. No relaxation of trade matching."""
    if manifest.get("status") == "partial":
        missing = manifest["errors"].get("uncorroborated-listed")
        clean = {**manifest, "errors": {}}
        del clean["status"]
        if (
            set(manifest["errors"]) != {"uncorroborated-listed"}
            or not missing
            or sorted(missing) != sorted(manifest["em_listed_no_current_tencent_quote"])
            or manifest["exchange_open"] is not True
            or not complete(clean)
        ):
            raise ValueError("partial capture lacks sufficient closing evidence")
    else:
        missing = manifest.get("effective_delistings", [])
    if not missing:
        return []
    evidence = []
    raw = {}
    for record in manifest["sources"]:
        if re.fullmatch(r"em-catalog-\d+\.gz", record["file"]):
            source = json.loads(
                gzip.decompress((capture / record["file"]).read_bytes())
            )
            for r in source["result"]["data"]:
                code = r["SECUCODE"]
                if code in raw:
                    raise ValueError("duplicate public catalog row")
                raw[code] = (r.get("DELIST_DATE") or "")[:10]
    for code in sorted(missing):
        known = catalog.loc[catalog.ts_code.eq(code), "delist_date"]
        if (
            raw.get(code) != day
            or len(known) != 1
            or str(known.iloc[0]).split(".")[0] != day.replace("-", "")
        ):
            raise ValueError(f"{code} delisting not confirmed by both catalogs")
        if code not in quotes.index or any(
            code in df.index
            and pd.notna(df.at[code, "vol"])
            and df.at[code, "vol"] != 0
            for df in (primary, quotes)
        ):
            raise ValueError(f"{code} inconsistent delisting or reported trade")
        evidence.append(
            dict(code=code, public_delist=raw[code], primary_delist=day, traded=False)
        )
    return evidence


def reconcile(root, state, day, manifest):
    batch = state / "forward-inputs" / day
    primary = batch / "cb_daily.parquet"
    basic = state / "market" / day / "cb_basic.csv"
    capture = manifest.parent
    key = {
        "capture": digest(manifest),
        "bars": read(batch / "manifest.json")["files"][primary.name],
        "universe": digest(basic),
    }
    m = read(manifest)
    if not complete(m) or m.get("effective_delistings"):
        key["review"] = "dual-delist-v1"
        key["primary_manifest"] = digest(batch / "manifest.json")
    version = hashlib.sha256(json.dumps(key, sort_keys=True).encode()).hexdigest()
    output = root / "reconciled-v1" / day / capture.name / version
    if (
        m["observation"] != day
        or key["bars"] != digest(primary)
        or digest(capture / "public.csv") != m["public_csv_sha256"]
    ):
        raise ValueError("archive integrity mismatch")
    if any(
        Path(r["file"]).name != r["file"]
        or digest(capture / r["file"]) != r["sha256_file"]
        for r in m["sources"]
    ):
        raise ValueError("archive integrity mismatch")
    if (output / "result.json").is_file():
        result = read(output / "result.json")
        if result["hashes"] != key or result["differences_sha256"] != digest(
            output / "differences.csv"
        ):
            raise ValueError("cached comparison integrity mismatch")
        return result
    ref = pd.read_parquet(primary).set_index("ts_code", verify_integrity=True)
    quotes = pd.read_csv(capture / "public.csv").set_index(
        "code", verify_integrity=True
    )
    if (
        not ref.trade_date.astype(str).eq(day.replace("-", "")).all()
        or not quotes.date.eq(day).all()
    ):
        raise ValueError("quote dates differ from capture date")
    catalog = pd.read_csv(basic)
    unknown = set(quotes.index[quotes.vol.gt(0)]) - set(catalog.ts_code)
    if unknown:
        raise ValueError(
            f"public trades absent from primary catalog: {sorted(unknown)[:10]}"
        )
    evidence = delisting_evidence(m, capture, catalog, ref, quotes, day)
    if not complete(m) and not evidence:
        raise ValueError("unexplained partial capture")
    delta, result = differences(
        ref,
        quotes,
        set(catalog.loc[instrument_mask(catalog, load().universe), "ts_code"]),
    )
    result.update(day=day, hashes=key, capture=capture.name, tolerance=TOLERANCE)
    if evidence:
        result.update(
            original_status=m["status"], delistings=evidence, review="dual-delist-v1"
        )
    # Retain the independently modelled valuations for diagnostics. Their tolerances
    # and model definitions differ from those of the seven authoritative bar fields.
    for field, public_field in {
        "cb_value": "SWAPVALUE",
        "cb_over_rate": "SWAPOR",
        "bond_value": "PUREBONDVALUE",
        "bond_over_rate": "PUREBONDOR",
    }.items():
        if public_field in quotes and field in ref:
            delta[field] = quotes[public_field].reindex(delta.index) - ref[
                field
            ].reindex(delta.index)
    result["fields"] = {}
    for field in delta:
        abs_diff = delta[field].abs().dropna()
        tol = TOLERANCE if field in FIELDS else 0.00501
        result["fields"][field] = {
            "n": len(abs_diff),
            "matches": int(abs_diff.le(tol).sum()),
            "tolerance": tol,
            "median_abs": float(abs_diff.median()) if len(abs_diff) else None,
            "max_abs": float(abs_diff.max()) if len(abs_diff) else None,
        }
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output.parent) as tmp:
        staged = Path(tmp) / "audit"
        staged.mkdir()
        delta.to_csv(staged / "differences.csv")
        result["differences_sha256"] = digest(staged / "differences.csv")
        (staged / "result.json").write_text(
            json.dumps(result, indent=2) + "\n", encoding="utf8"
        )
        staged.rename(output)
    return result


def backlog(root, state, now):
    sys.path.insert(0, "/opt/quant-cb/project")
    from forward_cb.state import active_state

    state = active_state(state)
    today = now.date().isoformat()
    sealed = {p.parent.name for p in (state / "forward-inputs").glob("*/manifest.json")}
    captures = {p.name for p in root.glob("????-??-??") if p.is_dir()}
    faults = []
    for day in sorted(sealed | captures):
        if day < START or day > today:
            continue
        try:
            manifests = sorted((root / day).glob("*/manifest.json"), reverse=True)
            latest = next((p for p in manifests if complete(read(p))), None)
            if (
                latest is None
                and day not in sealed
                and manifests
                and read(manifests[0]).get("status") == "closed"
            ):
                continue
            review = [
                p
                for p in manifests
                if read(p).get("status") == "partial"
                and set(read(p).get("errors", {})) == {"uncorroborated-listed"}
            ]
            if (latest is None and not review) or day not in sealed:
                if day == today and (day not in sealed or now.time() < time(18, 35)):
                    print(f"{day} awaiting sealed inputs or public capture")
                    continue
                raise ValueError("missing complete public capture or sealed primary")
            selected = [latest] if latest is not None else review
            for path in selected:
                result = reconcile(root, state, day, path)
                if not result["passed"]:
                    raise ValueError(
                        f"{len(result['mismatched'])} mismatched instruments"
                    )
            print(
                f"{day} {result['seven_price_vol_amount_all_agree']}/{result['scoped_traded']} matched, {len(selected)} batches"
            )
        except Exception as exc:
            fingerprint = hashlib.sha256(str(exc).encode()).hexdigest()[:10]
            faults.append(f"{day}/{type(exc).__name__}/{fingerprint}")
            print(f"{day} reconciliation failed: {exc}", file=sys.stderr)
    if root.is_dir():
        tmp = root / "latest-faults.tmp"
        tmp.write_text(json.dumps(faults), encoding="utf8")
        tmp.replace(root / "latest-faults.json")
    return int(bool(faults))


if __name__ == "__main__":
    sys.exit(
        backlog(
            Path("/var/lib/quant-cb-public-quotes"),
            Path("/var/lib/quant-cb"),
            datetime.now(ZoneInfo("Asia/Shanghai")),
        )
    )
