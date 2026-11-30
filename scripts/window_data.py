"""Synchronize and audit the reserved data window in a separate local DuckDB."""

import argparse
import shutil
from pathlib import Path

from quant_cb.audit import audit
from quant_cb.config import load
from quant_cb.store import Store
from quant_cb.sync import sync


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["sync", "import-evidence", "audit"])
    action = parser.parse_args().action
    cfg = load()
    start, end = cfg.backtest.holdout_start, cfg.backtest.holdout_end
    root = Path("data/window_audit")
    src = Path("data/quant_cb.duckdb")
    dest = root / src.name
    if not dest.exists():
        if action != "sync" or not src.is_file():
            raise SystemExit("需要开发期快照；先执行 sync 初始化独立审计库")
        if src.with_suffix(".duckdb.wal").exists():
            raise SystemExit("请先关闭正在写入的开发期数据库")
        root.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_suffix(".init")
        shutil.copyfile(src, tmp)
        tmp.replace(dest)
    store = Store(root, read_only=action == "audit")
    try:
        if action == "sync":
            missing = sync(store, cfg, start, end, audit_window=True)
            if missing:
                raise SystemExit("\n".join(missing))
        elif action == "import-evidence":
            from development_terminal import import_cash_components, import_development
            from window_events import import_events
            from window_gaps import import_gaps
            from window_terminal import import_terminal

            import_events(store)
            import_gaps(store)
            import_terminal(store)
            import_development(store)
            import_cash_components(store)
        else:
            checks = audit(
                store, cfg, Path("docs/window_audit.md"), window=(start, end)
            )
            for key, (passed, detail) in sorted(checks.items()):
                print(key, "PASS" if passed else "BLOCKED", detail)
            if not all(passed for passed, _ in checks.values()):
                raise SystemExit(1)
    finally:
        store.db.close()


if __name__ == "__main__":
    main()
