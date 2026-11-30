import pandas as pd
import pytest

from quant_cb.store import Store


def test_trade_missing_from_supplier_is_visible_only_from_its_date(tmp_path):
    store = Store(tmp_path)
    row = {"ts_code": "123456.SZ", "trade_date": "20231229", "open": 123.45}
    try:
        store.put("cb_daily", pd.DataFrame([row]), {}, "", "20231229")
        new = dict(row, trade_date="20240102", open=123.678)
        store.put("cb_daily_supplement", pd.DataFrame([new]), {}, "", "20240102")
        assert store.read("cb_daily", "20231229").open.tolist() == [123.45]
        assert store.read("cb_daily", "20240102", "20240102").open.tolist() == [123.678]
        store.put("cb_daily", pd.DataFrame([new]), {}, "", "20240102")
        with pytest.raises(ValueError, match="须复核"):
            store.read("cb_daily", "20240102")
    finally:
        store.db.close()
