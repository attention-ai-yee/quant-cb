"""Single-clock paper accounts and fixed-seed controls on a point-in-time market."""

import hashlib
import json
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from tempfile import NamedTemporaryFile
from pathlib import Path

import numpy as np
import pandas as pd
from forward_rules import (
    account_config,
    calendar_signals,
    fixed_score,
    plan_orders,
    ranked_pool,
)
from research_random import Inputs, Settings, replay, summarize

from quant_cb.engine import Order, Result, executable
from quant_cb.holdout_report import _benchmark
from quant_cb.settlement import SettlementDataError
from forward_cb.terminal import checked_settlement as terminal_settlement
from quant_cb.strategy import event_reasons, fee, universe


class Account:
    def __init__(self, cfg, kind, capital):
        self.cfg = account_config(cfg, kind, capital)
        self.kind = kind
        self.cash = float(capital)
        self.positions = {}
        self.pending = {}
        self.urgent = {}
        self.industries = {}
        self.issuers = {}
        self.weights = {}
        self.payable = defaultdict(list)
        self.settlements = []
        self.records = {
            k: []
            for k in ("nav", "trades", "orders", "events", "cashflows", "holdings")
        }

    def fill(self, day, code, delta, opening, order):
        e = self.cfg.execution
        px = opening * (1 + np.sign(delta) * e.slippage)
        amount = abs(delta) * e.lot_bonds * px
        charge = fee(amount, self.cfg, code)
        self.cash -= delta * e.lot_bonds * px + charge
        qty = self.positions.get(code, 0) + delta
        if qty > 1e-10:
            self.positions[code] = qty
        else:
            self.positions.pop(code, None)
            self.urgent.pop(code, None)
        self.records["trades"].append(
            (
                day,
                order.signal,
                code,
                "buy" if delta > 0 else "sell",
                abs(delta),
                px,
                amount,
                charge,
                abs(px - opening) * abs(delta) * e.lot_bonds,
                order.reason,
            )
        )

    def opening(self, day, rows, marks):
        e = self.cfg.execution
        if self.weights:

            def mark(c):
                row = rows.get(c)
                return (
                    row.open
                    if row is not None and row.open > 0 and row.vol > 0
                    else marks[c]
                )

            equity = self.cash + sum(
                q * e.lot_bonds * mark(c) for c, q in self.positions.items()
            )
            for c, w in self.weights.items():
                if c in self.pending:
                    self.pending[c].goal = min(
                        self.pending[c].maximum, equity * w / (e.lot_bonds * mark(c))
                    )
            self.weights = {}
        for c, o in list(self.pending.items()):
            delta = o.goal - self.positions.get(c, 0)
            if abs(delta) <= 1e-10:
                self.pending.pop(c)
            elif delta < 0 and executable(rows.get(c), False, self.cfg):
                self.fill(day, c, delta, rows[c].open, o)
                self.pending.pop(c)
        buys = sorted(
            (
                (c, o)
                for c, o in self.pending.items()
                if o.goal > self.positions.get(c, 0)
            ),
            key=lambda t: (t[1].rank, t[0]),
        )
        scale = 1.0
        if self.kind == "B2":
            # B2 commissions are exactly proportional, so its fully funded
            # fraction is the ratio of cash to the cost of all executable buys.
            cost = 0.0
            for c, o in buys:
                if executable(rows.get(c), True, self.cfg):
                    gross = (
                        (o.goal - self.positions.get(c, 0))
                        * e.lot_bonds
                        * rows[c].open
                        * (1 + e.slippage)
                    )
                    cost += gross + fee(gross, self.cfg, c)
            if cost > self.cash and cost > 0:
                scale = max(0, self.cash / cost)
        exhausted = False
        for c, o in buys:
            if not executable(rows.get(c), True, self.cfg):
                continue
            s = self.cfg.strategy
            if (
                self.kind != "B2"
                and c not in self.positions
                and (
                    len(self.positions) >= s.n_target
                    or sum(
                        self.industries.get(i) == self.industries.get(c)
                        for i in self.positions
                    )
                    >= s.max_bonds_per_industry
                    or sum(
                        self.issuers.get(i) == self.issuers.get(c)
                        for i in self.positions
                    )
                    >= s.max_bonds_per_issuer
                )
            ):
                continue
            delta = (o.goal - self.positions.get(c, 0)) * scale
            gross = delta * e.lot_bonds * rows[c].open * (1 + e.slippage)
            if self.kind != "B2" and gross + fee(gross, self.cfg, c) > self.cash + 1e-8:
                exhausted = True
            if exhausted:
                self.records["events"].append((day, c, "cash_shortfall"))
            elif delta > 1e-10 and gross + fee(gross, self.cfg, c) <= self.cash + 1e-8:
                self.fill(day, c, delta, rows[c].open, o)
            self.pending.pop(c)

    def closing(self, day, rows, marks, coupons, market, risks):
        e = self.cfg.execution
        for cp in coupons:
            count = self.positions.get(cp.ts_code, 0) * e.lot_bonds
            if count:
                self.payable[cp.pay_date].append(
                    (cp.ts_code, count * cp.gross * (1 - e.coupon_tax_rate))
                )
        for c, credit in self.payable.pop(day, []):
            self.cash += credit
            self.records["cashflows"].append((day, c, "coupon", credit, False, False))
        for c, q in list(self.positions.items()):
            if c not in rows:
                raise ValueError(f"{day} {c}: holding vanished without settlement")
            outcome = terminal_settlement(
                market, self.cfg, rows[c], c, day, q * e.lot_bonds, marks[c]
            )
            if outcome is not None:
                credit = q * e.lot_bonds * outcome.price
                self.settlements.append(
                    dict(
                        day=str(day.date()),
                        code=c,
                        kind=outcome.kind,
                        bonds=float(q * e.lot_bonds),
                        price=float(outcome.price),
                        credit=float(credit),
                        date_proxy=bool(outcome.date_proxy),
                        estimated=outcome.components is not None,
                        interest_tax_rate=e.coupon_tax_rate
                        if outcome.components is not None
                        else None,
                        components=outcome.components,
                    )
                )
                self.cash += credit
                self.records["cashflows"].append(
                    (
                        day,
                        c,
                        outcome.kind,
                        credit,
                        bool(outcome.date_proxy),
                        outcome.components is not None,
                    )
                )
                self.records["events"].append((day, c, outcome.kind))
                self.positions.pop(c)
                self.pending.pop(c, None)
                self.urgent.pop(c, None)
        equity = self.cash + sum(
            q * e.lot_bonds * marks[c] for c, q in self.positions.items()
        )
        self.records["nav"].append(
            (day, equity, self.cash, len(self.positions), self.cash / equity)
        )
        for c, q in self.positions.items():
            self.records["holdings"].append(
                (day, c, q, marks[c], q * e.lot_bonds * marks[c])
            )
        # A set's iteration order changes between processes. The order of
        # simultaneous risk exits must be reproducible across daily replays.
        for c in sorted(set(self.positions) | set(self.pending)):
            order = self.pending.get(c)
            if c not in rows or (
                rows[c].f11_new_only and order and order.goal > self.positions.get(c, 0)
            ):
                self.pending.pop(c, None)
            reason = risks.get(c)
            if reason:
                self.pending.pop(c, None)
                if c in self.positions and c not in self.urgent:
                    self.urgent[c] = Order(0, reason, 0, day)
                    self.records["events"].append((day, c, reason))

    def orders(self, day, pool, ranked, marks):
        fractional = self.kind == "B2"
        if ranked is not None:
            self.industries.update(pool.industry.to_dict())
            self.issuers.update(pool.issuer.to_dict())
            view, plan = plan_orders(
                ranked,
                self.kind,
                self.positions,
                self.cash,
                self.cfg,
                marks,
                self.urgent,
            )
            ranks = {c: i for i, c in enumerate(view.index, 1)}
            self.pending = {}
            for c in sorted(self.positions.keys() - plan.keys()):
                reason = pool.at[c, "reasons"] or "selection_exit"
                self.pending[c] = Order(0, reason, 0, day)
            for c, goal in plan.items():
                maximum = (
                    self.positions.get(c, 0)
                    if pool.at[c, "f11_new_only"]
                    else float("inf")
                )
                if not fractional:
                    goal = min(goal, maximum)
                if fractional or goal != self.positions.get(c, 0):
                    self.pending[c] = Order(goal, "rebalance", ranks[c], day, maximum)
            self.weights = plan if fractional else {}
        self.pending.update(self.urgent)
        for c, o in self.pending.items():
            unit = "weight" if c in self.weights else "lots"
            self.records["orders"].append(
                (day, o.signal, c, o.goal, unit, o.reason, o.rank)
            )

    def result(self):
        columns = {
            "nav": "day nav cash count cash_share",
            "trades": "day signal code side lots price amount fee slippage reason",
            "orders": "day signal code target unit reason rank",
            "holdings": "day code lots mark value",
            "events": "day code reason",
            "cashflows": "day code kind amount date_estimated amount_estimated",
        }
        return Result(
            **{
                k: pd.DataFrame(v, columns=columns[k].split())
                for k, v in self.records.items()
            },
            pools=pd.DataFrame(),
        )


def settlement_quantity_checks(inputs, tiers):
    """Construct a cash-per-bond sensitivity check only for a size-dependent claim."""
    checks = []
    for day, code, maximum in tiers:
        # The frozen path kernel publishes account NAV but not positions. On the
        # settlement day only, raise this bond's unit payment by exactly ¥1.
        # The same day's NAV difference is exactly the number of bonds held.
        vals = {
            name: v[: day + 1]
            for name, v in inputs._asdict().items()
            if name not in {"rates", "coupons"}
        }
        vals["settle"] = vals["settle"].copy()
        vals["settle"][day, code] += 1
        vals["coupons"] = inputs.coupons[inputs.coupons[:, 2] <= day]
        checks.append((day, code, maximum, inputs._replace(**vals)))
    return checks


def fixed_rankings(codes, cache=None):
    """Only the deterministic permutation is reusable. Never cache a NAV or an order."""
    if cache is not None:
        key = hashlib.sha256(json.dumps(["sha256-v1", codes]).encode()).hexdigest()
        path = cache / (key + ".ranks")
        if path.is_file():
            buf = path.read_bytes()
            if (
                len(buf) == 32 + 8000 * len(codes)
                and hashlib.sha256(key.encode() + buf[32:]).digest() == buf[:32]
            ):
                return (
                    np.frombuffer(buf, dtype="<i8", offset=32)
                    .reshape(1000, len(codes))
                    .copy()
                )
    orders = np.array(
        [
            sorted(range(len(codes)), key=lambda i: fixed_score(seed, codes[i]))
            for seed in range(1, 1001)
        ],
        dtype="int64",
    )
    if cache is not None:
        cache.mkdir(parents=True, exist_ok=True)
        buf = orders.astype("<i8", copy=False).tobytes()
        with NamedTemporaryFile(dir=cache, delete=False) as out:
            out.write(hashlib.sha256(key.encode() + buf).digest())
            out.write(buf)
        Path(out.name).replace(path)
    return orders


def controls(data, cfg, workers=4):
    codes = data["codes"]
    orders = fixed_rankings(codes, data.get("cache_dir"))
    groups = []
    for capital in (20000, 40000):
        for freq in ("weekly", "monthly"):
            setup = account_config(cfg, "C1-W" if freq == "weekly" else "C1", capital)
            e, s = setup.execution, setup.strategy
            settings = Settings(
                capital,
                e.lot_bonds,
                e.slippage,
                e.min_commission_yuan,
                e.coupon_tax_rate,
                s.n_target,
                s.k_exit,
                s.max_bonds_per_industry,
                s.max_bonds_per_issuer,
                s.max_lots_per_bond,
            )
            x = Inputs(
                data["open"],
                data["close"],
                data["buy"],
                data["sell"],
                data["exists"],
                data["event"],
                data["blocked"],
                data["settle"],
                data[freq],
                data["eligible"],
                data["keep_only"],
                data["industry"],
                data["issuer"],
                data["coupons"],
                data["rates"],
            )

            checks = settlement_quantity_checks(x, data["settlement_tiers"])

            def one(
                i, x=x, settings=settings, capital=capital, freq=freq, checks=checks
            ):
                ranking = orders[i : i + 1]
                nav, _, _ = replay(x, settings, ranking)
                for day, code, maximum, sensitivity in checks:
                    adjusted, _, _ = replay(sensitivity, settings, ranking)
                    if adjusted[-1] - nav[day] > maximum + 1e-6:
                        raise SettlementDataError(
                            codes[code], "随机账户重整债权超过全额现金档"
                        )
                annual, dd = summarize(nav, capital)
                return capital, freq, i + 1, nav[-1], annual, dd

            def batch(start, compute=one):
                return [compute(i) for i in range(start, start + 25)]

            with ThreadPoolExecutor(max_workers=workers) as pool:
                for block in pool.map(batch, range(0, 1000, 25)):
                    groups.extend(block)
    return pd.DataFrame(
        groups, columns=["capital", "frequency", "seed", "nav", "cagr", "max_drawdown"]
    )


def run_all(
    market,
    cfg,
    start,
    end,
    calendar,
    predictions=None,
    *,
    random_workers=4,
    include_c3=True,
    first_signal=None,
    ledger_since=None,
    missed_openings=frozenset(),
    cache_dir=None,
):
    """Replay from inception, optionally retaining only recent daily ledger rows."""
    start, end = pd.Timestamp(start), pd.Timestamp(end)
    ledger_since = start if ledger_since is None else pd.Timestamp(ledger_since)
    first_signal = pd.Timestamp(first_signal if first_signal is not None else start)
    days = market.sessions[(market.sessions >= start) & (market.sessions <= end)]
    if len(days) == 0 or days[0] != start or days[-1] != end:
        raise ValueError("Missing opening or ending exchange session")
    schedule = calendar_signals(calendar, first_signal, end)
    if first_signal not in schedule["weekly"]:
        raise ValueError("First signal must be the last exchange session of its week")
    schedule["monthly"].add(first_signal)
    kinds = ["C1", "C1-W", "C2", "B2"] + (["C3"] if include_c3 else [])
    engines = {
        (kind, capital): Account(cfg, kind, capital)
        for kind in kinds
        for capital in (20000, 40000)
    }
    coupon_days = defaultdict(list)
    for row in market.coupons.itertuples():
        coupon_days[row.record_date].append(row)
    codes = sorted(market.panel.index.get_level_values("code").unique())
    code_index = {c: i for i, c in enumerate(codes)}
    shape = len(days), len(codes)
    data = {
        k: np.zeros(shape, dtype=bool)
        for k in ("buy", "sell", "exists", "event", "blocked", "eligible", "keep_only")
    }
    data.update({k: np.full(shape, np.nan) for k in ("open", "close", "settle")})
    data.update({k: np.full(shape, -1, dtype=np.int32) for k in ("industry", "issuer")})
    labels = {"industry": {}, "issuer": {}}
    calendar_positions = {d: i for i, d in enumerate(days)}
    coupons = []
    settlement_tiers = []
    marks = {}
    pools = []
    for i, d in enumerate(days):
        frame = market.slice(d)
        rows = {r.Index: r for r in frame.itertuples()}
        available = d not in missed_openings
        for account in engines.values():
            if available:
                account.opening(d, rows, marks)
            else:
                for code in sorted(account.pending):
                    account.records["events"].append(
                        (d, code, "signal_unavailable_at_open")
                    )
        live = frame[(frame.vol > 0) & (frame.close > 0)].close
        marks.update(live.to_dict())
        cols = [code_index[c] for c in frame.index]
        data["exists"][i, cols] = True
        data["open"][i, cols] = frame.open
        data["close"][i, cols] = live.reindex(frame.index)
        data["blocked"][i, cols] = frame.f11_new_only
        risks = {}
        for j, r in zip(cols, rows.values()):
            data["buy"][i, j] = available and executable(r, True, cfg)
            data["sell"][i, j] = available and executable(r, False, cfg)
            reason = event_reasons(r, cfg)
            if reason:
                risks[r.Index] = reason
                data["event"][i, j] = True
            if (
                r.terminal_kind == "restructuring"
                or r.redemption
                or r.terminal
                or r.delist_today
            ):
                try:
                    outcome = terminal_settlement(
                        market,
                        cfg,
                        r,
                        r.Index,
                        d,
                        2 * cfg.execution.lot_bonds,
                        marks.get(r.Index, np.nan),
                    )
                except SettlementDataError:
                    # One lot can fit in a restructuring cash tier even when
                    # the allowed two-lot maximum exceeds the published cap.
                    data["settle"][i, j] = -np.inf
                    if r.terminal_kind == "restructuring":
                        try:
                            one_lot = terminal_settlement(
                                market,
                                cfg,
                                r,
                                r.Index,
                                d,
                                cfg.execution.lot_bonds,
                                marks.get(r.Index, np.nan),
                            )
                        except SettlementDataError:
                            pass
                        else:
                            if one_lot is not None:
                                data["settle"][i, j] = one_lot.price
                                settlement_tiers.append((i, j, cfg.execution.lot_bonds))
                else:
                    if outcome is not None:
                        data["settle"][i, j] = outcome.price
        for cp in coupon_days[d]:
            if cp.ts_code in code_index and cp.pay_date in calendar_positions:
                coupons.append(
                    (
                        i,
                        code_index[cp.ts_code],
                        calendar_positions[cp.pay_date],
                        cp.gross,
                    )
                )
        for account in engines.values():
            account.closing(d, rows, marks, coupon_days[d], market, risks)
        weekly = d in schedule["weekly"]
        monthly = d in schedule["monthly"]
        pool = None
        ranks = {}
        if weekly or monthly:
            pool = universe(frame, cfg)
            cols = [code_index[c] for c in pool.index]
            data["eligible"][i, cols] = pool.eligible
            data["keep_only"][i, cols] = pool.f11_new_only & pool.reasons.eq("F11")
            for field, mapping in labels.items():
                data[field][i, cols] = [
                    mapping.setdefault(v, len(mapping)) if pd.notna(v) else -1
                    for v in pool[field]
                ]
            if weekly and d >= ledger_since:
                pools.append(
                    pool.loc[pool.eligible, ["close", "premium", "score_A"]]
                    .assign(day=d)
                    .rename_axis("code")
                    .reset_index()
                )
            for kind in kinds:
                if weekly if kind == "C1-W" else monthly:
                    score = (
                        predictions.xs(d, level="day")
                        if kind == "C3" and pool.eligible.any()
                        else None
                    )
                    ranks[kind] = ranked_pool(pool, kind, score)
        for (kind, _), account in engines.items():
            account.orders(d, pool, ranks.get(kind), marks)
            if d < ledger_since:
                # These rows have already been sealed. Positions, cash, pending
                # orders and coupons still carry into the next reconstructed day.
                for records in account.records.values():
                    records.clear()
    data.update(
        codes=codes,
        cache_dir=cache_dir,
        coupons=np.array(coupons, dtype=float).reshape(-1, 4),
        settlement_tiers=settlement_tiers,
        rates=np.array([cfg.execution.commission_rate[c[-2:]] for c in codes]),
        weekly=np.array(days.isin(schedule["weekly"])),
        monthly=np.array(days.isin(schedule["monthly"])),
    )
    accounts = {f"{k}-{c // 1000}k": a.result() for (k, c), a in engines.items()}
    for c in (20000, 40000):
        b1 = Account(cfg, "B2", c).result()
        nav, _ = _benchmark(market, account_config(cfg, "B2", c), days)
        b1.nav = pd.DataFrame(
            {"day": days, "nav": nav.values, "cash": 0.0, "count": 0, "cash_share": 0.0}
        )
        b1.nav = b1.nav.loc[b1.nav.day >= ledger_since].reset_index(drop=True)
        accounts[f"B1-{c // 1000}k"] = b1
    return {
        "accounts": accounts,
        "settlements": [
            dict(row, account=f"{k}-{c // 1000}k")
            for (k, c), a in engines.items()
            for row in a.settlements
        ],
        "random": controls(data, cfg, random_workers),
        "weekly_pool": pd.concat(pools, ignore_index=True)
        if pools
        else pd.DataFrame(columns=["code", "close", "premium", "score_A", "day"]),
    }
