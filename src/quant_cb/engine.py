from collections import defaultdict
from dataclasses import dataclass

import numpy as np
import pandas as pd

from .pit import signal_days
from .strategy import event_reasons, fee, rank_pool, targets, universe
from .v1_rules import estimated_price


@dataclass
class Order:
    goal: float  # Absolute position in lots; zero liquidates.
    reason: str
    rank: int
    signal: pd.Timestamp
    maximum: float = float("inf")


@dataclass
class Result:
    nav: pd.DataFrame
    trades: pd.DataFrame
    events: pd.DataFrame
    holdings: pd.DataFrame
    pools: pd.DataFrame
    orders: pd.DataFrame
    cashflows: pd.DataFrame


def executable(row, buy, cfg):
    e = cfg.execution
    if row is None or row.after_delist or not row.vol > 0 or not row.open > 0:
        return False
    if row.listed_days == 1:
        return True
    if not row.pre_close > 0:
        return False
    if buy:
        return row.open < row.pre_close * (1 + e.price_limit_pct) - 1e-9
    return (
        not e.sell_fails_at_limit_down
        or row.open > row.pre_close * (1 - e.price_limit_pct) + 1e-9
    )


def simulate(market, cfg, score="A", mode="real", style="v1", pool_cache=None):
    if (
        score not in {"A", "B"}
        or mode not in {"real", "frictionless"}
        or style not in {"v1", "B2", "price", "premium", "nocredit"}
    ):
        raise ValueError("未知回测设置")
    cfg.guard(market.sessions[-1].date())
    cfg = cfg.for_mode(mode, style)
    e, s = cfg.execution, cfg.strategy
    fractional = mode == "frictionless" or style == "B2"
    days = market.sessions[
        (market.sessions >= pd.Timestamp(cfg.backtest.dev_start))
        & (market.sessions <= pd.Timestamp(cfg.backtest.dev_end))
    ]
    if days.empty:
        raise ValueError("开发期没有交易日")
    signals = signal_days(days, s.rebalance_freq)
    positions, marks, pending, urgent = {}, {}, {}, {}
    industry_of, issuer_of = {}, {}
    weights = None
    cash = e.capital_yuan
    nav, trades, events, holdings, pools, orders, flows = [], [], [], [], [], [], []
    coupons = defaultdict(list)
    payable = defaultdict(list)
    for entry in market.coupons.itertuples():
        coupons[entry.record_date].append(entry)
    for d in days:
        day = market.slice(d)
        # Only opening fields enter the execution step.
        rows = {r.Index: r for r in day.itertuples()}
        open_marks = {
            c: (
                rows[c].open
                if c in rows and rows[c].open > 0 and rows[c].vol > 0
                else p
            )
            for c, p in marks.items()
        }
        if weights is not None:
            equity = cash + sum(
                q * e.lot_bonds * open_marks[c] for c, q in positions.items()
            )
            for c, w in weights.items():
                if c in pending:
                    pending[c].goal = min(
                        pending[c].maximum, equity * w / (open_marks[c] * e.lot_bonds)
                    )
            weights = None

        def fill(c, delta, order, rows=rows, d=d):
            nonlocal cash
            px = rows[c].open * (1 + (e.slippage if delta > 0 else -e.slippage))
            value = abs(delta) * e.lot_bonds * px
            charge = fee(value, cfg, c)
            cash -= delta * e.lot_bonds * px + charge
            new = positions.get(c, 0) + delta
            if new > 1e-10:
                positions[c] = new
            else:
                positions.pop(c, None)
                urgent.pop(c, None)
            trades.append(
                {
                    "day": d,
                    "signal": order.signal,
                    "code": c,
                    "side": "buy" if delta > 0 else "sell",
                    "lots": abs(delta),
                    "price": px,
                    "amount": value,
                    "fee": charge,
                    "reason": order.reason,
                }
            )

        fee_funded_sells = []
        for c, o in list(pending.items()):
            delta = o.goal - positions.get(c, 0)
            if delta < -1e-10 and executable(rows.get(c), False, cfg):
                proceeds = -delta * e.lot_bonds * rows[c].open * (1 - e.slippage)
                shortfall = fee(proceeds, cfg, c) - proceeds
                if shortfall > 0:
                    fee_funded_sells.append((c, delta, o, shortfall))
                else:
                    fill(c, delta, o)
                    pending.pop(c)
            elif abs(delta) <= 1e-10:
                pending.pop(c)
        # A fractional sale can cost more than its proceeds. Settle cash-raising
        # sales first, then retry unaffordable sell orders at subsequent opens.
        for c, delta, o, shortfall in fee_funded_sells:
            if cash >= shortfall:
                fill(c, delta, o)
                pending.pop(c)
            else:
                events.append({"day": d, "code": c, "reason": "sell_fee_shortfall"})
        buys = sorted(
            ((c, o) for c, o in pending.items() if o.goal > positions.get(c, 0)),
            key=lambda x: (x[1].rank, x[0]),
        )
        # For the divisible B2 basket reserve fees, then scale purchases proportionally.
        scale = 1.0
        if fractional and buys:
            tradable = [(c, o) for c, o in buys if executable(rows.get(c), True, cfg)]
            costs = {
                c: (o.goal - positions.get(c, 0))
                * e.lot_bonds
                * rows[c].open
                * (1 + e.slippage)
                for c, o in tradable
            }
            if sum(v + fee(v, cfg, c) for c, v in costs.items()) > cash:
                lo, hi = 0.0, 1.0
                for _ in range(48):
                    mid = (lo + hi) / 2
                    if (
                        sum(v * mid + fee(v * mid, cfg, c) for c, v in costs.items())
                        <= cash
                    ):
                        lo = mid
                    else:
                        hi = mid
                scale = lo
        exhaust_budget = False
        for c, o in buys:
            if not executable(rows.get(c), True, cfg):
                continue
            # A locked sell may still occupy a slot at the actual open.
            if (
                c not in positions
                and style != "B2"
                and (
                    len(positions) >= s.n_target
                    or sum(industry_of.get(h) == industry_of.get(c) for h in positions)
                    >= s.max_bonds_per_industry
                    or sum(issuer_of.get(h) == issuer_of.get(c) for h in positions)
                    >= s.max_bonds_per_issuer
                )
            ):
                continue
            delta = (o.goal - positions.get(c, 0)) * scale
            gross = delta * e.lot_bonds * rows[c].open * (1 + e.slippage)
            if not fractional and gross + fee(gross, cfg, c) > cash + 1e-8:
                exhaust_budget = True
            if exhaust_budget:
                events.append({"day": d, "code": c, "reason": "cash_shortfall"})
            elif delta > 1e-10 and gross + fee(gross, cfg, c) <= cash + 1e-8:
                fill(c, delta, o)
            pending.pop(c)
        for c, r in rows.items():
            if r.close > 0 and r.vol > 0:
                marks[c] = r.close
        for cp in coupons.get(d, []):
            qty = positions.get(cp.ts_code, 0) * e.lot_bonds
            if qty:
                payable[cp.pay_date].append(
                    (cp.ts_code, qty * cp.gross * (1 - e.coupon_tax_rate))
                )
        for c, credit in payable.pop(d, []):
            cash += credit
            flows.append({"day": d, "code": c, "kind": "coupon", "amount": credit})
        for c, q in list(positions.items()):
            r = rows.get(c)
            if r is None:
                raise ValueError(f"{d.date()} 持仓 {c} 离开标的池，缺少终止结算记录")
            if r.redemption or r.terminal or r.delist_today:
                known_redemption = r.call_status in cfg.risk_events.exit_on_call_status
                if (
                    known_redemption
                    and not r.redemption
                    and pd.notna(r.redemption_day)
                    and pd.Timestamp(r.redemption_day) > d
                ):
                    continue
                if (
                    r.redemption
                    or (r.terminal and r.terminal_kind == "redemption")
                    or (r.delist_today and known_redemption)
                ):
                    px = r.redeem_price
                    date_proxy = pd.isna(r.redemption_day)
                    price_proxy = pd.isna(px) or px <= 0
                    if price_proxy:
                        clause, par = market.settlement_terms[c]
                        accrual_end = (
                            d if date_proxy else pd.Timestamp(r.redemption_day)
                        )
                        px = estimated_price(
                            clause, par, accrual_end, e.coupon_tax_rate
                        )
                    if date_proxy or price_proxy:
                        event_order = urgent.get(c)
                        if event_order:
                            sessions = (
                                market.panel.xs(c, level="code")
                                .loc[event_order.signal : d]
                                .iloc[1:]
                            )
                            failed = [
                                ("无成交" if not row.vol > 0 else "开盘不可卖")
                                for row in sessions.itertuples()
                                if not executable(row, False, cfg)
                            ]
                            diagnosis = (
                                f"{event_order.reason} 于 {event_order.signal.date()} 发出，"
                                f"其后无成交 {failed.count('无成交')} 日，开盘价格不可卖 {failed.count('开盘不可卖')} 日"
                            )
                        else:
                            diagnosis = "结算前未产生可执行的事件卖单"
                        events.append(
                            {
                                "day": d,
                                "code": c,
                                "reason": f"估算结算 日期={int(date_proxy)} 金额={int(price_proxy)} {diagnosis}",
                            }
                        )
                    kind = "redemption_failure"
                else:
                    px = marks[c] * e.recovery_rate_on_default
                    kind = "default"
                credit = q * e.lot_bonds * px
                cash += credit
                flows.append({"day": d, "code": c, "kind": kind, "amount": credit})
                events.append({"day": d, "code": c, "reason": kind})
                positions.pop(c)
                pending.pop(c, None)
                urgent.pop(c, None)
        if e.cash_rate:
            cash *= (1 + e.cash_rate) ** (1 / 252)
        equity = cash + sum(q * e.lot_bonds * marks[c] for c, q in positions.items())
        nav.append(
            {
                "day": d,
                "nav": equity,
                "cash": cash,
                "count": len(positions),
                "cash_share": cash / equity if equity else np.nan,
            }
        )
        for c, q in positions.items():
            r = rows[c]
            holdings.append(
                {
                    "day": d,
                    "code": c,
                    "lots": q,
                    "mark": marks[c],
                    "value": q * e.lot_bonds * marks[c],
                    "stale": not (r.vol > 0 and r.close > 0),
                    "industry": r.industry,
                    "rating": r.rating,
                    "years_left": r.years_left,
                    "premium": r.premium,
                    "remain_yi": r.remain_yi,
                }
            )
        for c in sorted(set(positions) | set(pending)):
            if c not in rows:
                pending.pop(c, None)
                continue
            if (
                rows[c].f11_new_only
                and c in pending
                and pending[c].goal > positions.get(c, 0)
            ):
                pending.pop(c)
            reasons = event_reasons(rows[c], cfg, style == "nocredit")
            if reasons:
                pending.pop(c, None)
                if c in positions and c not in urgent:
                    urgent[c] = Order(0, reasons, 0, d)
                    events.append({"day": d, "code": c, "reason": reasons})
        if d in signals:
            key = (
                d,
                cfg.universe.model_dump_json(),
                cfg.risk_events.model_dump_json(),
                tuple(sorted(s.quantile_weights.items())),
                style == "nocredit",
            )
            if pool_cache is None or key not in pool_cache:
                pool = universe(day, cfg, style == "nocredit")
                if pool_cache is not None:
                    pool_cache[key] = pool
            else:
                pool = pool_cache[key]
            pools.append(pool.assign(day=d).reset_index())
            keep_only = (
                pool.index.isin(positions) & pool.f11_new_only & pool.reasons.eq("F11")
            )
            selection = (
                rank_pool(pool.assign(eligible=pool.eligible | keep_only), cfg)
                if keep_only.any()
                else pool
            )
            ranked = selection[selection.eligible & ~selection.index.isin(urgent)]
            column = {"price": "close", "premium": "premium"}.get(
                style, "rank_" + score
            )
            ranked = ranked.sort_values(column, kind="stable")
            industry_of.update(day.industry.to_dict())
            issuer_of.update(day.issuer.to_dict())
            plan = targets(
                ranked, positions, cash, cfg, marks, fractional, style == "B2"
            )
            for c in pool.index[keep_only]:
                if c in plan and not fractional:
                    plan[c] = min(plan[c], positions[c])
            if style != "B2" and len(plan) < s.n_target:
                events.append(
                    {
                        "day": d,
                        "code": None,
                        "reason": f"target_shortfall:{len(plan)}/{s.n_target}",
                    }
                )
            ranks = {c: i for i, c in enumerate(ranked.index, 1)}
            pending = {}
            for c in sorted(positions.keys() - plan.keys()):
                reason = pool.at[c, "reasons"] or f"rank>{s.k_exit}"
                pending[c] = Order(0, reason, 0, d)
            for c, goal in plan.items():
                if fractional or goal != positions.get(c, 0):
                    pending[c] = Order(
                        goal,
                        "rebalance",
                        ranks[c],
                        d,
                        positions.get(c, 0)
                        if pool.at[c, "f11_new_only"]
                        else float("inf"),
                    )
            if fractional:
                weights = plan
        pending.update(urgent)
        for c, o in pending.items():
            orders.append(
                {
                    "day": d,
                    "signal": o.signal,
                    "code": c,
                    "target": o.goal,
                    "unit": "weight" if weights and c in weights else "lots",
                    "reason": o.reason,
                    "rank": o.rank,
                }
            )
    return Result(
        pd.DataFrame(nav),
        pd.DataFrame(
            trades,
            columns=[
                "day",
                "signal",
                "code",
                "side",
                "lots",
                "price",
                "amount",
                "fee",
                "reason",
            ],
        ),
        pd.DataFrame(events, columns=["day", "code", "reason"]),
        pd.DataFrame(
            holdings,
            columns=[
                "day",
                "code",
                "lots",
                "mark",
                "value",
                "stale",
                "industry",
                "rating",
                "years_left",
                "premium",
                "remain_yi",
            ],
        ),
        pd.concat(pools, ignore_index=True),
        pd.DataFrame(
            orders,
            columns=["day", "signal", "code", "target", "unit", "reason", "rank"],
        ),
        pd.DataFrame(flows, columns=["day", "code", "kind", "amount"]),
    )
