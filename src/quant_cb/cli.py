from pathlib import Path
from typing import Annotated

import typer

from .config import load

app = typer.Typer(
    help="可转债量化 · v1 开发期研究",
    no_args_is_help=True,
    pretty_exceptions_show_locals=False,
)
data = typer.Typer(help="数据同步、公告导入和审计", no_args_is_help=True)
app.add_typer(data, name="data")


@data.command("probe")
def data_probe(output: Path = Path("docs/api_samples.md")):
    """实测 Tushare 权限、字段和样例。"""
    from .provider import probe

    probe(output)
    typer.echo(output)


@data.command("sync")
def data_sync(
    since: str | None = None,
    until: str | None = None,
    refresh: bool = False,
    db_dir: Path = Path("data"),
):
    """同步开发期数据，成功请求可断点续传。"""
    from .store import Store
    from .sync import sync

    cfg = load()
    start = cfg.guard(since or cfg.backtest.data_start)
    end = cfg.guard(until or cfg.backtest.dev_end)
    store = Store(db_dir)
    try:
        missing = sync(store, cfg, start, end, refresh)
    finally:
        store.db.close()
    if missing:
        raise ValueError("可用接口已同步；缺少数据源：\n" + "\n".join(missing))
    typer.echo("同步完成")


@data.command("import-announcements")
def import_announcements(
    kind: str,
    file: Path,
    since: str = typer.Option(...),
    until: str = typer.Option(...),
    source: str = typer.Option(...),
    db_dir: Path = Path("data"),
    partial: bool = False,
):
    """导入指定期间全市场完整覆盖的公告台账。"""
    from .announcements import import_ledger
    from .store import Store

    store = Store(db_dir)
    try:
        n = import_ledger(
            store, load(), kind, file, since, until, source, partial=partial
        )
    finally:
        store.db.close()
    typer.echo(f"已导入 {n} 行")


@data.command("coupon-schedule")
def coupon_schedule(
    output: Path = Path("data/coupon_schedule.csv"), db_dir: Path = Path("data")
):
    """由票息条款推算待核对的登记和支付日。"""
    from .announcements import coupon_schedule
    from .corrections import revised_coupons
    from .store import Store

    store = Store(db_dir)
    end = load().backtest.dev_end.strftime("%Y%m%d")
    try:
        cal = store.read("trade_cal", end)
        frame = coupon_schedule(
            store.read("cb_basic", end), cal.loc[cal.is_open == "1", "cal_date"]
        )
        frame = revised_coupons(frame, end)
    finally:
        store.db.close()
    output.parent.mkdir(parents=True, exist_ok=True)
    frame.to_csv(output, index=False)
    typer.echo(f"{len(frame)} 行待与发行人公告核对：{output}")


def checked(store, cfg, output):
    from .audit import audit

    checks = audit(store, cfg, output)
    blocked = [k for k, (ok, _) in checks.items() if not ok]
    typer.echo(
        "  ".join(
            f"{k}={'PASS' if ok else 'BLOCKED'}"
            for k, (ok, _) in sorted(checks.items())
        )
    )
    if blocked:
        raise ValueError(f"数据审计未通过 {', '.join(sorted(blocked))}，详见 {output}")


@data.command("audit")
def data_audit(db_dir: Path = Path("data"), output: Path = Path("docs/data_audit.md")):
    from .store import Store

    store = Store(db_dir)
    try:
        checked(store, load(), output)
    finally:
        store.db.close()


def read_market(cfg, db_dir, until, require_audit):
    from .pit import build
    from .store import Store

    cfg.guard(until)
    store = Store(db_dir)
    try:
        if require_audit:
            checked(store, cfg, Path("docs/data_audit.md"))
        elif "cb_call" not in store.tables():
            typer.echo("缺少赎回公告；当前标的池仅供数据排查，F11 未核实。", err=True)
        return build(store, cfg, until, single_day=not require_audit)
    finally:
        store.db.close()


@app.command("universe")
def show_universe(
    date_: str = typer.Option(..., "--date"),
    db_dir: Path = Path("data"),
    output: Path | None = None,
):
    """列出信号日的各项数值、剔除原因及双低名次。"""
    from .strategy import universe

    c = load()
    day = c.guard(date_)
    m = read_market(c, db_dir, day, False)
    if day not in set(m.sessions.date):
        raise ValueError("所选日期非交易日或行情尚未同步")
    pool = universe(m.slice(day), c)
    if output:
        output.parent.mkdir(parents=True, exist_ok=True)
        pool.to_csv(output, encoding="utf-8-sig")
        typer.echo(output)
    else:
        typer.echo(pool.to_csv())


def dev_only(period):
    if period != "dev":
        raise ValueError("开发入口仅接受 --period dev，正式验证须使用 holdout 命令")


@app.command()
def backtest(
    period: str = "dev",
    mode: str = "real",
    score: str = "A",
    variant: str = "default",
    db_dir: Path = Path("data"),
    out: Path = Path("runs"),
):
    from .engine import simulate
    from .report import save
    from .research import variant_config

    dev_only(period)
    cfg = variant_config(load(), variant)
    market = read_market(cfg, db_dir, cfg.backtest.dev_end, True)
    result = simulate(market, cfg, score, mode)
    path, _ = save(result, market, cfg, score, mode, "v1", variant, out)
    typer.echo(path / "report.md")


def compare(period, db_dir, out, full):
    from .research import development

    dev_only(period)
    cfg = load()
    m = read_market(cfg, db_dir, cfg.backtest.dev_end, True)
    path, result = development(m, cfg, out, full)
    typer.echo(f"D0 选中 {result['selected']}，报告 {path.with_suffix('.md')}")


@app.command()
def holdout(
    prereg: Annotated[Path, typer.Option("--prereg")],
    confirm_holdout: Annotated[bool, typer.Option("--confirm-holdout")] = False,
):
    """核对已签署的登记并一次性封存 v1 留出期结果。"""
    from .holdout import run_holdout

    try:
        message = run_holdout(confirm_holdout, prereg)
    except ValueError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from None
    typer.echo(message)


@app.command("holdout-report")
def holdout_report():
    """从已封存的账本导出原报告，无须重新计算。"""
    from .holdout import export_completed

    try:
        path = export_completed()
    except ValueError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from None
    typer.echo(path)


@app.command("model-dev")
def model_dev(reference: Annotated[Path, typer.Option("--reference")]):
    """按冻结 M5 规格检验开发期三折，五项全部通过才生成最终模型。"""
    from .model_v2 import evaluate_development

    result = evaluate_development(reference, Path("runs/m5-development"))
    typer.echo(
        "M5 五项全部通过" if result["admitted"] else "M5 未全部通过，留出期只验 v1"
    )


@app.command()
def select(period: str = "dev", db_dir: Path = Path("data"), out: Path = Path("runs")):
    """用 real 模式对 A、B 执行 D0。"""
    compare(period, db_dir, out, False)


@app.command()
def sensitivity(
    period: str = "dev", db_dir: Path = Path("data"), out: Path = Path("runs")
):
    """生成开发期对照组、压力测试、S1–S9 以及 D1–D7 报告。"""
    compare(period, db_dir, out, True)


@app.command()
def report(run: str = typer.Option(...), out: Path = Path("runs")):
    from .report import write_report

    if Path(run).name != run or not (out / run / "meta.json").is_file():
        raise ValueError("未找到运行登记目录")
    write_report(out / run)
    typer.echo(out / run / "report.md")


@app.command()
def demo(
    out: Path = Path("runs/demo"),
    full: bool = False,
    mode: str = "real",
    score: str = "A",
):
    """在独立的合成数据上验证流程，可离线运行。"""
    from .demo import demo_market
    from .engine import simulate
    from .report import save
    from .research import development

    cfg = load()
    m = demo_market(cfg)
    if full:
        path, _ = development(m, cfg, out)
        typer.echo(path.with_suffix(".md"))
    else:
        r = simulate(m, cfg, score, mode)
        path, _ = save(r, m, cfg, score, mode, "v1", "default", out)
        typer.echo(path / "report.md")


def main():
    try:
        app()
    except (ValueError, FileNotFoundError) as exc:
        typer.echo(f"错误：{exc}", err=True)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
