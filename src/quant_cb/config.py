from datetime import date
from hashlib import sha256
from pathlib import Path
from typing import Literal

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    NonNegativeFloat,
    PositiveInt,
    model_validator,
)


class Settings(BaseModel):
    model_config = ConfigDict(
        extra="forbid", validate_assignment=True, allow_inf_nan=False
    )


class Selection(Settings):
    min_cagr_gain_b_over_a: float
    max_drawdown_worse_b_vs_a: float


class Strategy(Settings):
    name: str
    score_candidates: dict[str, str]
    score_selected: Literal["A", "B"] | None
    quantile_weights: dict[str, float]
    selection_rule: Selection
    n_target: PositiveInt
    k_exit: PositiveInt
    max_lots_per_bond: PositiveInt
    rebalance_freq: Literal["weekly", "biweekly"]
    max_bonds_per_industry: PositiveInt
    max_bonds_per_issuer: PositiveInt
    industry_classification: str


class Universe(Settings):
    sh_prefixes: list[str]
    sz_prefixes: list[str]
    include_star: bool
    min_listed_days: PositiveInt
    price_min: float
    price_max: float
    min_remain_size_yi: float
    min_avg_amount_20d_wan: float
    min_stock_price: float
    min_rating: str
    rating_order: list[str]
    min_years_to_maturity: float
    near_maturity_years: float
    near_maturity_min_price: float
    block_new_on_call_status: list[str]
    clear_on_call_status: list[str]


class Risk(Settings):
    exit_on_call_status: list[str]
    exit_stock_price_below: float
    exit_rating_below: str
    exit_stock_name_patterns: list[str]


class Execution(Settings):
    capital_yuan: float = Field(gt=0)
    lot_bonds: PositiveInt
    fill_price: Literal["next_open"]
    slippage: float = Field(ge=0, lt=1)
    commission_rate: NonNegativeFloat | dict[Literal["SH", "SZ"], NonNegativeFloat]
    min_commission_yuan: NonNegativeFloat
    coupon_tax_rate: float = Field(ge=0, le=1)
    cash_rate: NonNegativeFloat
    recovery_rate_on_default: float = Field(ge=0, le=1)
    price_limit_pct: float = Field(gt=0, lt=1)
    sell_fails_at_limit_down: bool


class Period(Settings):
    data_start: date
    dev_start: date
    dev_end: date
    holdout_start: date
    holdout_end: date
    benchmark_index: str
    exposure_equity_index: str
    modes: list[str]


class Config(Settings):
    version: str
    announcement_lag_days: int = Field(default=1, ge=0)
    strategy: Strategy
    universe: Universe
    risk_events: Risk
    execution: Execution
    backtest: Period
    stress: dict[str, float]
    dev_criteria: dict[str, float]
    holdout_criteria: dict[str, float]
    live: dict[str, float]
    model_v2: dict

    @model_validator(mode="after")
    def check(self):
        rates = self.execution.commission_rate
        if isinstance(rates, dict) and set(rates) != {"SH", "SZ"}:
            raise ValueError("佣金配置须包含沪深两市")
        p, u, s = self.backtest, self.universe, self.strategy
        if (
            not p.data_start
            <= p.dev_start
            < p.dev_end
            < p.holdout_start
            <= p.holdout_end
        ):
            raise ValueError("配置日期顺序错误")
        if (
            u.price_min >= u.price_max
            or u.min_rating not in u.rating_order
            or self.risk_events.exit_rating_below not in u.rating_order
        ):
            raise ValueError("价格区间或评级配置无效")
        if set(s.score_candidates) != {"A", "B"} or len(set(u.rating_order)) != len(
            u.rating_order
        ):
            raise ValueError("需要两个预登记候选和无重复的评级顺序")
        w = s.quantile_weights
        if (
            set(w) != {"price", "premium"}
            or min(w.values()) < 0
            or abs(sum(w.values()) - 1) > 1e-12
        ):
            raise ValueError("分位数权重无效")
        return self

    def digest(self):
        return sha256(self.model_dump_json().encode()).hexdigest()

    def for_mode(self, mode, style="v1"):
        if mode not in self.backtest.modes:
            raise ValueError(f"配置未启用模式 {mode}")
        if mode != "frictionless" and style != "B2":
            return self
        effective = self.model_copy(deep=True)
        if mode == "frictionless":
            effective.execution.slippage = 0.0
            effective.execution.commission_rate = 0.0
        effective.execution.min_commission_yuan = 0.0
        return effective

    def guard(self, value):
        day = date.fromisoformat(str(value))
        if day > self.backtest.dev_end:
            raise ValueError(f"开发期入口仅允许截至 {self.backtest.dev_end} 的数据")
        return day


def load(path=Path("config/strategy_v1.yaml")):
    return Config.model_validate(yaml.safe_load(Path(path).read_text(encoding="utf8")))
