"""Versioned corrections supported by exchange data or issuer disclosures."""

from functools import lru_cache
from pathlib import Path

import numpy as np
import pandas as pd


@lru_cache
def quote_corrections():
    return pd.read_csv(Path("config/verified_corrections.csv"), dtype={"date": str})


def corrected_bars(frame):
    for row in quote_corrections().itertuples():
        if row.table != "cb_daily" or row.field != "amount":
            raise ValueError("未知的行情更正类型")
        if round(row.verified_value, row.second_decimals) != row.second_value:
            raise ValueError("两处来源的成交额不一致")
        select = frame.trade_date.eq(row.date) & frame.ts_code.eq(row.ts_code)
        if select.any():
            seen = frame.loc[select, row.field]
            if not (
                np.isclose(seen, row.provider_value, rtol=0, atol=1e-8)
                | np.isclose(seen, row.verified_value, rtol=0, atol=1e-8)
            ).all():
                raise ValueError(f"{row.ts_code} {row.date} 供应商再次修订，须复核")
            frame.loc[select, row.field] = row.verified_value
    return frame


def revised_coupons(frame, until):
    revisions = pd.read_csv("config/coupon_revisions.csv", dtype=str)
    for r in revisions[revisions.ann_date <= until].itertuples():
        match = frame.ts_code.eq(r.ts_code) & frame.pay_date.eq(r.original_pay_date)
        if match.any():
            frame.loc[match, ["ann_date", "record_date", "pay_date", "gross"]] = [
                r.ann_date,
                r.record_date,
                r.pay_date,
                float(r.gross),
            ]
    return frame
