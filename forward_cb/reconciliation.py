"""Independent opening reconciliation from archived instructions, positions and bars."""

import json
from collections import Counter
from types import SimpleNamespace

import numpy as np
import pandas as pd

from quant_cb.engine import executable
from quant_cb.strategy import event_reasons, fee
from scripts.forward_rules import account_config


def benchmark_points(state, first, day, index):
    inputs = state / "forward-inputs"

    def prior(d):
        prev = json.loads((inputs / d / "manifest.json").read_text(encoding="utf8"))[
            "previous"
        ]
        if pd.Timestamp(prev) >= pd.Timestamp(d):
            raise ValueError(f"{d} B1 基期错误")
        return prev

    def quote(d):
        frame = pd.read_parquet(inputs / d / "index_daily.parquet")
        frame = frame[frame.ts_code.eq(index)]
        if (
            len(frame) != 1
            or not np.isfinite(frame.close.iloc[0])
            or frame.close.iloc[0] <= 0
            or (
                "trade_date" in frame
                and str(frame.trade_date.iloc[0]) != d.replace("-", "")
            )
        ):
            raise ValueError(f"{d} 缺少核验 B1 所需的指数点位")
        return frame.iloc[0]

    base = prior(first)
    today = quote(day)
    yesterday = prior(day)
    anchor = quote(base).close
    previous = anchor if yesterday == base else quote(yesterday).close
    return today.close / anchor, float(today.pre_close - previous), yesterday


def valid_holdings(holdings, panel, cfg):
    s = cfg.strategy
    if len(holdings) > s.n_target or holdings.code.duplicated().any():
        return False
    if not holdings.lots.isin(range(1, s.max_lots_per_bond + 1)).all():
        return False
    for col, maximum in (
        ("industry", s.max_bonds_per_industry),
        ("issuer", s.max_bonds_per_issuer),
    ):
        if len(holdings):
            keys = panel.loc[holdings.code, col]
            if keys.isna().any() or keys.value_counts().max() > maximum:
                return False
    return True


def reconcile_opening(
    name,
    cfg,
    capital,
    kind,
    cash,
    past,
    instructions,
    trades,
    pending,
    events,
    current,
    previous,
    session,
    meta,
    settled,
):
    """Derive expected quantities before looking at fills, including blocked and carried orders."""
    cfg = account_config(cfg, kind, capital)
    e, s = cfg.execution, cfg.strategy
    b2 = kind == "B2"
    errors = []
    expected = {}
    outcomes = {}
    pos = past.lots.to_dict()
    missed = bool(meta.get("missed_open"))
    if any(df.code.duplicated().any() for df in (instructions, trades, pending)):
        errors.append("duplicate")
    if not trades.empty and not trades.day.eq(str(session.date())).all():
        errors.append("trade_day")
    orders = {o.code: o for o in instructions.itertuples()}
    next_orders = {o.code: o for o in pending.itertuples()}
    by_code = {
        c: SimpleNamespace(**current.loc[c].to_dict())
        for c in orders
        if c in current.index
    }

    def opening_mark(c):
        row = by_code.get(c)
        if row is None and c in current.index:
            row = current.loc[c]
        if row is not None and row.vol > 0 and row.open > 0:
            return row.open
        return past.mark.get(
            c, previous.at[c, "close"] if c in previous.index else np.nan
        )

    def allowed(c, buy):
        return not missed and executable(by_code.get(c), buy, cfg)

    weights = [o.target for o in orders.values() if o.unit == "weight"]
    if weights and (
        not b2 or not np.allclose(weights, 1 / len(weights), atol=1e-12, rtol=0)
    ):
        errors.append("equal_weights")
    equity = (
        cash + sum(q * e.lot_bonds * opening_mark(c) for c, q in pos.items())
        if weights
        else cash
    )
    goals = {}
    for c, o in orders.items():
        if (
            o.unit not in {"weight", "lots"}
            or not np.isfinite(o.target)
            or o.target < 0
            or pd.isna(o.signal)
            or pd.Timestamp(o.signal) >= session
            or (
                not b2
                and (o.unit != "lots" or o.target % 1 or o.target > s.max_lots_per_bond)
            )
            or (str(o.reason).startswith("E") and o.target != 0)
        ):
            errors.append(c + ":order")
        goal = o.target
        if o.unit == "weight" and not missed:
            mark = opening_mark(c)
            if not np.isfinite(mark) or mark <= 0:
                errors.append(c + ":mark")
                continue
            goal = equity * o.target / (e.lot_bonds * mark)
            if c in previous.index and previous.at[c, "f11_new_only"]:
                goal = min(goal, pos.get(c, 0))
        goals[c] = goal
        delta = goal - pos.get(c, 0)
        if missed:
            outcomes[c] = "signal_unavailable_at_open"
        elif abs(delta) <= 1e-10:
            outcomes[c] = "at_target"
        elif not allowed(c, delta > 0):
            outcomes[c] = "blocked"
        elif delta < 0:
            proceeds = -delta * e.lot_bonds * by_code[c].open * (1 - e.slippage)
            cash += proceeds - fee(proceeds, cfg, c)
            expected[c] = delta
            outcomes[c] = "sold"
            if goal <= 1e-10:
                pos.pop(c, None)
            else:
                pos[c] = goal

    buys = sorted(
        (c for c in goals if c not in outcomes), key=lambda c: (orders[c].rank, c)
    )

    def cost(c, q):
        gross = q * e.lot_bonds * by_code[c].open * (1 + e.slippage)
        return gross + fee(gross, cfg, c)

    scale = 1.0
    if b2:
        full = sum(cost(c, goals[c] - pos.get(c, 0)) for c in buys)
        if full > 0:
            scale = min(1.0, max(0, cash / full))
    exhausted = False
    for c in buys:
        if not b2 and c not in pos:
            if len(pos) >= s.n_target or any(
                sum(previous.at[p, col] == previous.at[c, col] for p in pos) >= bound
                for col, bound in (
                    ("issuer", s.max_bonds_per_issuer),
                    ("industry", s.max_bonds_per_industry),
                )
            ):
                outcomes[c] = "capacity"
                continue
        q = scale * (goals[c] - pos.get(c, 0))
        debit = cost(c, q)
        if not b2 and (exhausted or debit > cash + 1e-8):
            exhausted = True
            outcomes[c] = "cash_shortfall"
        elif q > 1e-10 and debit <= cash + 1e-8:
            cash -= debit
            pos[c] = pos.get(c, 0) + q
            expected[c] = q
            outcomes[c] = "scaled" if scale < 1 else "bought"
        else:
            outcomes[c] = "unfunded"

    actual = {t.code: t for t in trades.itertuples()}
    for c in sorted(set(actual) | set(expected)):
        t = actual.get(c)
        if t is None or c not in expected:
            errors.append(c + (":missing" if t is None else ":unexpected"))
        elif (
            t.signal != orders[c].signal
            or t.reason != orders[c].reason
            or t.side != ("buy" if expected[c] > 0 else "sell")
            or not np.isclose(abs(expected[c]), t.lots, rtol=1e-10, atol=1e-9)
        ):
            errors.append(c + ":direction_or_size")

    for reason in ("cash_shortfall", "signal_unavailable_at_open"):
        if Counter(events.loc[events.reason.eq(reason), "code"]) != Counter(
            c for c, why in outcomes.items() if why == reason
        ):
            errors.append(reason + ":events")

    rebalance = meta["month_end"] if kind != "C1-W" else meta["week_end"]
    for c, reason in tuple(outcomes.items()):
        nxt = next_orders.get(c)
        same = nxt is not None and nxt.signal == orders[c].signal
        if reason not in {"blocked", "capacity", "signal_unavailable_at_open"}:
            if same:
                errors.append(c + ":stale")
            continue
        if c in settled or c not in by_code:
            outcomes[c] += "/removed"
            if same:
                errors.append(c + ":removed")
            continue
        row = by_code[c]
        risk = event_reasons(row, cfg)
        urgent = str(orders[c].reason).startswith("E")
        if not urgent and (
            risk
            or rebalance
            or (getattr(row, "f11_new_only", False) and goals[c] > pos.get(c, 0))
        ):
            outcomes[c] += "/replaced" if nxt else "/cancelled"
            if same:
                errors.append(c + ":stale")
        elif (
            not same
            or nxt.reason != orders[c].reason
            or nxt.rank != orders[c].rank
            or nxt.unit
            != ("weight" if missed and orders[c].unit == "weight" else "lots")
            or not np.isclose(nxt.target, goals[c], rtol=1e-10, atol=1e-9)
        ):
            errors.append(c + ":carry")
        else:
            outcomes[c] += "/carry"
    return errors, outcomes
