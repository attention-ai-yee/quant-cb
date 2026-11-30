"""Extract issuer-disclosed gross cash components with corroborating dated sources."""

import argparse
import re
from collections import defaultdict
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlparse

import pandas as pd
from window_events import gross_prices
from window_terminal import OUT, REGULAR, documents, info_from_database, norm


def gross_quotes(body, kind):
    # A holder-specific "实际赎回价格" can be the first price in a results
    # announcement. Never interpret that individual net quote as pretax.
    amount = r"(?<![\d.])(1\d{2}(?:\.\d+)?)元(?:人民币)?(?:/张)?"
    # A forced redemption notice can also quote the separate end-of-term
    # offer in its issue history. That price is not the current cash event.
    prefix = r"(?<!到期)" if kind == "公告实施强赎" else ""
    price_label = (
        prefix
        + r"(?:赎回(?:价格|价款|金额)|兑付(?:价格|金额|本息金额))[:为]?(?:每张)?(?:人民币)?"
    )
    tagged = re.findall(
        price_label
        + amount
        + r"\((?:税前|含税|(?:债券|票面)?面值(?:加上?|\+)当期应计利息|含当期应计利息)",
        body,
    )
    if tagged:
        return {Decimal(v) for v in tagged}
    intro = re.split(
        r"实际赎回价|实际派发|代扣代缴|扣税后|税后", body[:1600], maxsplit=1
    )[0]
    match = re.search(
        prefix + r"(?:赎回价格|赎回价|兑付本息金额)[:为]?(?:每张)?(?:人民币)?" + amount,
        intro,
    )
    return {Decimal(match[1])} if match else set()


def components(text, kind):
    body = norm(text)
    number = r"(\d+(?:\.\d+)?)"
    candidates = set()
    # Both the gross total and each component are stated in the arithmetic.
    for principal, interest, gross in re.findall(
        r"(?:面值|本金)(?:\([^)]{1,24}\))?\s*\+.{0,22}?应计利息.{0,12}?=\s*"
        + number
        + r"(?:元)?\s*\+\s*"
        + number
        + r"(?:元)?\s*=\s*"
        + number
        + "元",
        body,
    ):
        p, i, g = map(Decimal, (principal, interest, gross))
        if p == 100 and i >= 0 and p + i == g:
            candidates.add((p, i, g))
    stated_interest = {
        Decimal(i)
        for i in re.findall(
            r"(?:每张(?:债券)?(?:的)?(?:应计|当期应计)?利息(?:为|是|[:=])|每张(?:可转债)?(?:应付|应计)?利息金额[:为])"
            + number
            + "元",
            body,
        )
    }
    quotes = gross_quotes(body, kind)
    principal100 = bool(
        re.search(
            r"(?:每张(?:债券)?(?:票面)?面值|每张本金|债券面值(?:为|=|:))[:为人民币]*100(?:\.0+)?元",
            body,
        )
    )
    # A maturity price may include a premium as well as the final coupon.
    # Use it only when both explicitly quoted components reconcile with that total.
    pure_interest = "公告实施强赎" == kind and bool(
        re.search(r"(?:票面|债券)面值(?:加上?|\+)当期应计利息", body)
    )
    if principal100:
        for g in quotes:
            if g >= 100 and (g - 100 in stated_interest or pure_interest):
                candidates.add((Decimal(100), g - 100, g))
    return next(iter(candidates)) if len(candidates) == 1 else None


def main(development=False):
    prefix = "development" if development else "window"
    rows = pd.read_csv(OUT / f"{prefix}_terminal_inventory.csv", dtype=str).fillna("")
    dates = pd.read_csv(OUT / f"{prefix}_terminal_ledger.csv", dtype=str)
    dates = dates[dates.field.eq("cash_date")].sort_values("ann_date")
    if development:
        import duckdb
        from development_terminal_sources import HI, SNAP

        with duckdb.connect(str(SNAP), read_only=True) as db:
            names = db.execute(
                "select ts_code,stk_code,bond_short_name from cb_basic where list_date<=?",
                [HI],
            ).df()
        rows = rows.merge(names[["ts_code", "stk_code"]], on="ts_code", validate="1:1")
        siblings = names.groupby("stk_code").bond_short_name.agg(set).to_dict()
        bounds = {"since": "20181001", "until": HI}
        gross_reference = (
            pd.read_csv(Path("reports/public_sources/exits.csv"), dtype=str)
            .set_index("ts_code")
            .em_price.to_dict()
        )
    else:
        _, _, siblings = info_from_database()
        bounds = {}
        gross_reference = {
            code: row["EXECUTE_PRICE_SH"] for code, row in gross_prices().items()
        }
    records = []
    for row in rows[rows.call_status.isin(REGULAR)].itertuples():
        dated = dates[dates.ts_code.eq(row.ts_code)]
        by_day = defaultdict(lambda: defaultdict(dict))
        for item, sources in documents(
            row, siblings.get(row.stk_code, set()), **bounds
        ):
            day = item["day"].replace("-", "")
            for url, body in sources.items():
                values = components(body, row.call_status)
                if values is not None:
                    by_day[day][values][url] = item["title"]
        previous = accepted_terms = None
        # On development replay the amount may be known before the first dated
        # payment notice. Both facts become usable together at the later notice.
        evidence_days = (
            set(by_day) | set(dated.ann_date) if development else set(by_day)
        )
        for day in sorted(evidence_days):
            observations = by_day.get(day, {})
            accepted = [
                (v, u)
                for v, u in observations.items()
                if len({urlparse(url).hostname for url in u}) >= 2
            ]
            if observations:
                accepted_terms = (
                    accepted[0] if len(accepted) == len(observations) == 1 else None
                )
            if accepted_terms is None:
                continue
            amounts, urls = accepted_terms
            ref = gross_reference.get(row.ts_code)
            if pd.notna(ref) and amounts[2] != Decimal(str(ref)):
                raise ValueError(
                    f"{row.ts_code} 公告本金与利息合计与东方财富税前赎回价不一致，须复核"
                )
            known = dated[dated.ann_date.le(day)]
            if known.empty:
                continue
            pay = known.iloc[-1].value
            if previous == (amounts, pay):
                continue
            previous = (amounts, pay)
            first, second = next(
                (a, b)
                for a in sorted(urls)
                for b in sorted(urls)
                if urlparse(a).hostname != urlparse(b).hostname
            )
            records.append(
                [row.ts_code, day, pay, *amounts, first, second, urls[first]]
            )
    path = OUT / f"{prefix}_cash_components.csv"
    pd.DataFrame(
        records,
        columns=[
            "ts_code",
            "ann_date",
            "pay_date",
            "principal_per_bond",
            "interest_per_bond",
            "gross_per_bond",
            "source",
            "source2",
            "title",
        ],
    ).to_csv(path, index=False)
    print(f"{path}: {len(records)}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--development", action="store_true", help="只核对开发期隔离数据"
    )
    main(parser.parse_args().development)
