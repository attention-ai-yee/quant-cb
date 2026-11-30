"""v1 eligibility, ranking, event detection and close-time order construction."""

import re
from collections import Counter

import numpy as np
import pandas as pd

PRIVATE_ISSUE = re.compile("定向(?:可转|发行)|非公开发行|向特定对象发行")


def instrument_mask(basic, u):
    code = basic.ts_code
    sh = (
        code.str.startswith(tuple(u.sh_prefixes))
        & code.str.endswith(".SH")
        & basic.exchange.isin(["SH", "SSE"])
    )
    sz = (
        code.str.startswith(tuple(u.sz_prefixes))
        & code.str.endswith(".SZ")
        & basic.exchange.isin(["SZ", "SZSE"])
    )
    return (
        (sh | sz)
        & basic.cb_type.eq("CB")
        & ~basic.bond_full_name.str.contains(PRIVATE_ISSUE, na=False)
        & (u.include_star | ~code.str.startswith("118"))
    )


def parity(stock_price, conversion_price):
    return 100 * stock_price / conversion_price


def present_value(flows, rate):
    return sum(amount / (1 + rate) ** year for year, amount in enumerate(flows, 1))


def yield_to_maturity(flows, price):
    if price <= 0 or not flows or min(flows) < 0 or max(flows) == 0:
        raise ValueError("价格和现金流必须有效")
    low, high = -0.999, 1.0
    while present_value(flows, high) > price:
        high *= 2
    for _ in range(100):
        mid = (low + high) / 2
        if present_value(flows, mid) > price:
            low = mid
        else:
            high = mid
    return (low + high) / 2


def rank_pool(frame, cfg):
    frame = frame.sort_index().copy()
    ok = frame[frame.eligible]
    frame["score_A"] = ok.close + ok.premium
    w = cfg.strategy.quantile_weights
    frame["score_B"] = sum(
        w[key] * (1 - (ok[col].rank() - 1) / max(len(ok) - 1, 1))
        for key, col in [("price", "close"), ("premium", "premium")]
    )
    for score in ("A", "B"):
        frame["rank_" + score] = frame["score_" + score].rank(
            method="first", ascending=score == "A"
        )
    return frame


def universe(day, cfg, nocredit=False):
    u = cfg.universe
    code = day.index.to_series()
    sh = (
        code.str.startswith(tuple(u.sh_prefixes))
        & code.str.endswith(".SH")
        & day.exchange.isin(["SH", "SSE"])
    )
    sz = (
        code.str.startswith(tuple(u.sz_prefixes))
        & code.str.endswith(".SZ")
        & day.exchange.isin(["SZ", "SZSE"])
    )
    ratings = {v: i for i, v in enumerate(u.rating_order)}
    known_calls = u.block_new_on_call_status + u.clear_on_call_status
    rules = {
        "scope": (sh | sz)
        & day.public_issue
        & day.cb_type.eq("CB")
        & (u.include_star | ~code.str.startswith("118")),
        "F1": day.listed_days >= u.min_listed_days,
        "F2": (day.vol > 0) & (day.stock_vol > 0) & ~day.suspended_stock,
        "F3": day.close.between(u.price_min, u.price_max),
        "F4": day.remain_yi >= u.min_remain_size_yi,
        "F5": day.avg_amount >= u.min_avg_amount_20d_wan,
        "F6": day.stock_name.notna()
        & ~day.stock_name.astype(str).map(
            lambda n: any(
                p in n.upper() for p in cfg.risk_events.exit_stock_name_patterns
            )
        ),
        "F7": day.stock_price >= u.min_stock_price,
        "F8": day.rating.map(ratings) <= ratings[u.min_rating],
        "F9": day.years_left >= u.min_years_to_maturity,
        "F10": (day.years_left >= u.near_maturity_years)
        | (day.close >= u.near_maturity_min_price),
        "F11": day.call_coverage
        & ~day.f11_new_only
        & (
            day.call_status.isna()
            | (
                day.call_status.isin(known_calls)
                & ~day.call_status.isin(u.block_new_on_call_status)
            )
        ),
        "score_data": np.isfinite(day.premium),
        "E6": ~day.stop_notice & ~day.delist_today,
    }
    if nocredit:
        for k in ("F6", "F7", "F8", "F10"):
            del rules[k]
    df = day.copy()
    df["reasons"] = ""
    for name, passed in rules.items():
        df.loc[~passed.fillna(False), "reasons"] += name + "|"
    df["reasons"] = df.reasons.str.rstrip("|")
    df["eligible"] = df.reasons.eq("")
    return rank_pool(df, cfg)


def event_reasons(row, cfg, nocredit=False):
    e, u = cfg.risk_events, cfg.universe
    out = []
    if row.call_status in e.exit_on_call_status:
        out.append("E2" if row.call_status == "公告到期赎回" else "E1")
    if row.years_left < u.min_years_to_maturity and "E2" not in out:
        out.append("E2")
    if not nocredit:
        if any(p in str(row.stock_name).upper() for p in e.exit_stock_name_patterns):
            out.append("E3")
        if row.stock_price < e.exit_stock_price_below:
            out.append("E4")
        if row.rating in u.rating_order and u.rating_order.index(
            row.rating
        ) > u.rating_order.index(e.exit_rating_below):
            out.append("E5")
    if row.stop_notice:
        out.append("E6")
    return "|".join(out)


def fee(amount, cfg, code):
    e = cfg.execution
    rate = e.commission_rate
    if isinstance(rate, dict):
        rate = rate[code.rsplit(".", 1)[-1]]
    return max(amount * rate, e.min_commission_yuan) if amount else 0.0


def choose(cagr_a, dd_a, cagr_b, dd_b, cfg):
    rule = cfg.strategy.selection_rule
    return (
        "B"
        if (
            cagr_b + 1e-12 >= cagr_a + rule.min_cagr_gain_b_over_a
            and abs(dd_b) <= abs(dd_a) + rule.max_drawdown_worse_b_vs_a + 1e-12
        )
        else "A"
    )


def targets(ranked, holdings, cash, cfg, marks=None, fractional=False, all_equal=False):
    """Real-mode units are lots. Price estimates use only signal-close marks."""
    s, e = cfg.strategy, cfg.execution
    if marks is None:
        marks = ranked.close.to_dict()
    keep = set(ranked.index[: s.k_exit]) & holdings.keys()
    selected = {c: q for c, q in holdings.items() if c in keep}
    industries = Counter(ranked.at[c, "industry"] for c in selected)
    issuers = Counter(ranked.at[c, "issuer"] for c in selected)
    for code, qty in holdings.items():
        if code not in selected:
            net = qty * e.lot_bonds * marks[code] * (1 - e.slippage)
            cash += net - fee(net, cfg, code)

    def cost(code, n):
        gross = n * e.lot_bonds * marks[code] * (1 + e.slippage)
        return gross + fee(gross, cfg, code)

    if all_equal:
        selected = dict.fromkeys(ranked.index, 0)
    else:
        for code, row in ranked.iterrows():
            if len(selected) >= s.n_target:
                break
            if code in holdings or pd.isna(row.industry) or pd.isna(row.issuer):
                continue
            if (
                industries[row.industry] >= s.max_bonds_per_industry
                or issuers[row.issuer] >= s.max_bonds_per_issuer
            ):
                continue
            if fractional or cash >= cost(code, 1):
                selected[code] = 1
                cash -= cost(code, 1)
                industries[row.industry] += 1
                issuers[row.issuer] += 1
    if fractional:
        return dict.fromkeys(selected, 1 / len(selected)) if selected else {}
    for c in ranked.index:
        if c not in selected or (
            "f11_new_only" in ranked and ranked.at[c, "f11_new_only"]
        ):
            continue
        while selected[c] < s.max_lots_per_bond and cash >= cost(c, 1):
            selected[c] += 1
            cash -= cost(c, 1)
    return selected
