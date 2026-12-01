"""Frozen phase-two candidate settings, calendar and close-time allocation."""

import hashlib
import json
from collections import Counter
from functools import lru_cache

import numpy as np
import pandas as pd

from quant_cb.strategy import fee, targets


def candidate_spec(cfg, kind, capital):
    if kind not in {"C1", "C1-W", "C2", "C3", "B2"} or capital not in (20000, 40000):
        raise ValueError("Unexpected forward portfolio")
    n = 15 if capital == 20000 else 30
    return {
        "candidate": kind,
        "capital": capital,
        "target": n,
        "exit": 2 * n,
        "industry_limit": n // 5,
        "issuer_limit": 1,
        "max_lots": 2,
        "frequency": "weekly" if kind == "C1-W" else "monthly",
        "c2_seed": 20261201 if kind == "C2" else None,
        "c3_reject_percent": 30 if kind == "C3" else None,
        "v1_config": cfg.digest(),
        "design_version": "1.1",
    }


def spec_digest(cfg, kind, capital):
    spec = candidate_spec(cfg, kind, capital)
    return hashlib.sha256(
        json.dumps(spec, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def account_config(cfg, kind, capital):
    spec = candidate_spec(cfg, kind, capital)
    result = cfg.model_copy(deep=True)
    result.execution.capital_yuan = capital
    result.strategy.n_target = spec["target"]
    result.strategy.k_exit = spec["exit"]
    result.strategy.max_bonds_per_industry = spec["industry_limit"]
    return result.for_mode("real", kind)


@lru_cache(maxsize=2048)
def fixed_score(seed, code):
    return int.from_bytes(
        hashlib.sha256(f"{seed}:{code}".encode("ascii")).digest()[:8], "big"
    )


def calendar_signals(calendar, start, end):
    """Only a known following exchange session proves a period has ended."""
    cal = pd.DatetimeIndex(calendar).normalize()
    if (
        cal.empty
        or not cal.is_monotonic_increasing
        or not cal.is_unique
        or cal[-1] <= end
    ):
        raise ValueError(
            "Complete sorted exchange calendar including the next session required"
        )
    signals = {}
    for key, freq in (("weekly", "W-FRI"), ("monthly", "M")):
        periods = cal.to_period(freq)
        last = cal[:-1][periods[:-1] != periods[1:]]
        signals[key] = set(last[(last >= start) & (last <= end)])
    return signals


def c2_plan(ranked, holdings, cash, cfg, marks):
    """Retain within current strata, then admit new bonds with forward-only spill."""
    s, e = cfg.strategy, cfg.execution
    quota = s.n_target // 5
    selected = {}
    industries, issuers, used = Counter(), Counter(), Counter()

    def room(c):
        industry, issuer = ranked.at[c, "industry"], ranked.at[c, "issuer"]
        return (
            pd.notna(industry)
            and pd.notna(issuer)
            and industries[industry] < s.max_bonds_per_industry
            and issuers[issuer] < s.max_bonds_per_issuer
        )

    def add(c, lots):
        selected[c] = lots
        industries[ranked.at[c, "industry"]] += 1
        issuers[ranked.at[c, "issuer"]] += 1
        used[ranked.at[c, "stratum"]] += 1

    def lot_cost(c):
        gross = e.lot_bonds * marks[c] * (1 + e.slippage)
        return gross + fee(gross, cfg, c)

    for c in ranked.index:
        g = ranked.at[c, "stratum"]
        if (
            c in holdings
            and ranked.at[c, "within"] <= 2 * quota
            and used[g] < quota
            and room(c)
        ):
            add(c, holdings[c])
    for c, lots in holdings.items():
        if c not in selected:
            proceeds = lots * e.lot_bonds * marks[c] * (1 - e.slippage)
            cash += proceeds - fee(proceeds, cfg, c)
    spill = 0
    for g in range(5):
        capacity = quota + spill
        for c in ranked.index[ranked.stratum == g]:
            if used[g] >= capacity:
                break
            if c in holdings or ranked.at[c, "f11_new_only"] or not room(c):
                continue
            cost = lot_cost(c)
            if cash >= cost:
                add(c, 1)
                cash -= cost
        spill = capacity - used[g]
    for c in ranked.index:
        if c not in selected or ranked.at[c, "f11_new_only"]:
            continue
        cost = lot_cost(c)
        while selected[c] < s.max_lots_per_bond and cash >= cost:
            selected[c] += 1
            cash -= cost
    return selected


def ranked_pool(pool, kind, predictions=None):
    """The filter/quintile denominator is the new-buy universe, before account exclusions."""
    ranked = (
        pool.loc[pool.eligible | (pool.f11_new_only & pool.reasons.eq("F11"))]
        .sort_index()
        .copy()
    )
    eligible = ranked[ranked.eligible]
    if kind == "C3" and len(eligible):
        scores = predictions.reindex(eligible.index)
        if not np.isfinite(scores).all():
            raise ValueError("Incomplete forward model scores")
        rejected = scores.sort_values(kind="stable").index[: len(scores) * 30 // 100]
        ranked = ranked.drop(rejected)
    if kind == "C2":
        ordered = eligible.premium.sort_values(kind="stable")
        strata = (
            pd.Series(np.arange(len(ordered)), index=ordered.index)
            * 5
            // max(1, len(ordered))
        )
        ranked["stratum"] = strata.reindex(ranked.index)
        keep = ~ranked.eligible
        # Held-only F11 rows can retain a slot at their insertion rank, without
        # changing the five strata or eligibility of fresh purchases.
        if keep.any():
            n = len(ordered)
            ranked.loc[keep, "stratum"] = np.minimum(
                4, 5 * np.searchsorted(ordered, ranked.loc[keep, "premium"]) / max(n, 1)
            ).astype(int)
        ranked["lottery"] = [fixed_score(20261201, c) for c in ranked.index]
        ranked = ranked.sort_values(["stratum", "lottery"], kind="stable")
        ranked["within"] = (
            ranked.groupby("stratum").eligible.cumsum() + ~ranked.eligible
        )
    else:
        ranked = ranked.sort_values(["close", "bond_over_rate"], kind="stable")
    return ranked


def plan_orders(ranked, kind, positions, cash, cfg, marks, urgent):
    keep = ranked.eligible | ranked.index.isin(positions)
    view = ranked.loc[keep & ~ranked.index.isin(urgent)]
    if kind == "C2":
        plan = c2_plan(view, positions, cash, cfg, marks)
    else:
        plan = targets(view, positions, cash, cfg, marks, kind == "B2", kind == "B2")
    return view, plan
