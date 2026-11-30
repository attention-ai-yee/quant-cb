"""Map failed market-wide searches to development signal pools and retry issuer dates."""

import json
import re
from bisect import bisect_right
from concurrent.futures import ThreadPoolExecutor

import pandas as pd
from akshare_history import CACHE, REPORT, fetch
from reconcile_notices import title_key
from structured_bonds import ROOT

from quant_cb.announcements import COLUMNS
from quant_cb.config import load
from quant_cb.pit import build, signal_days
from quant_cb.store import Store
from quant_cb.strategy import universe


def main():
    cfg = load()
    store = Store()
    try:
        market = build(store, cfg, cfg.backtest.dev_end)
    finally:
        store.db.close()
    signals = sorted(
        signal_days(
            market.sessions[market.sessions >= pd.Timestamp(cfg.backtest.dev_start)],
            cfg.strategy.rebalance_freq,
        )
    )
    pools = {}
    for d in signals:
        day = universe(market.slice(d), cfg)
        pools[d] = day[day.eligible].issuer.to_dict()
    failures = json.loads((CACHE / "retrieval.json").read_text(encoding="utf8"))[
        "failures"
    ]
    notices = pd.read_csv(REPORT / "notices.csv", dtype=str).fillna("")
    notices["day"] = notices.ann_date.str.replace("-", "")
    details, windows, scopes = [], [], []
    jobs = set()
    for problem in failures:
        _, word, lo, hi = problem["query"]
        covered = set()
        for i, d in enumerate(signals):
            if d > pd.Timestamp(hi) or (
                i + 1 < len(signals) and signals[i + 1] <= pd.Timestamp(lo)
            ):
                continue
            for code in pools[d]:
                scopes.append((word, lo, hi, d.strftime("%Y%m%d"), code))
                covered.add(code)
        matches = notices[
            notices.day.between(lo, hi) & notices.title.str.contains(word)
        ].drop_duplicates(["ts_code", "day", "title"])
        count = 0
        for r in matches.itertuples():
            i = bisect_right(signals, pd.Timestamp(r.day)) - 1
            signal = signals[i] if i >= 0 else None
            issuer = pools[signal].get(r.ts_code) if signal is not None else None
            computed = word == "赎回条件" or bool(
                re.search("可能|预计|即将|已经?满足|已经?触发", r.title)
            )
            relevant = not computed and not re.search(
                "法律意见|核查意见|独立董事|募集资金|理财|议案|回售|结果|公告的公告",
                r.title,
            )
            job = ("issuer", issuer[:6], r.day, r.day) if issuer and relevant else None
            if job:
                count += 1
                jobs.add(job)
            details.append(
                {
                    "keyword": word,
                    "since": lo,
                    "until": hi,
                    "ts_code": r.ts_code,
                    "ann_date": r.day,
                    "title": r.title,
                    "signal_day": signal.strftime("%Y%m%d")
                    if signal is not None
                    else "",
                    "in_pool": bool(issuer),
                    "action": "按券日复查"
                    if job
                    else "行情替代"
                    if computed
                    else "池外或无关文件",
                    "em_url": r.em_url,
                    "cn_url": r.cn_url,
                    "job": job,
                }
            )
        windows.append(
            {
                "keyword": word,
                "since": lo,
                "until": hi,
                "eligible_bonds": len(covered),
                "candidate_titles": len(matches),
                "retry_titles": count,
                "original_error": problem["error"],
            }
        )
    pd.DataFrame(windows).to_csv(
        REPORT / "v1_failed_windows.csv", index=False, encoding="utf-8-sig"
    )
    pd.DataFrame(
        scopes, columns=["keyword", "since", "until", "signal_day", "ts_code"]
    ).to_csv(REPORT / "v1_window_pools.csv", index=False, encoding="utf-8-sig")

    def retry(job):
        try:
            fetch(job)
            path = CACHE / "issuer" / f"{job[1]}_{job[2]}_{job[3]}.json"
            return job, json.loads(path.read_text(encoding="utf8"))["items"], ""
        except (OSError, ValueError, KeyError, IndexError) as e:
            return job, [], str(e)[:200]

    with ThreadPoolExecutor(3) as pool:
        results = {
            job: (items, err) for job, items, err in pool.map(retry, sorted(jobs))
        }
    for r in details:
        job = r.pop("job")
        if not job:
            continue
        items, err = results[job]
        r["error"] = err
        expected = r["em_url"].rsplit("/", 1)[-1]
        key = title_key(r["title"], "")
        r["matched"] = any(
            x["day"] == r["ann_date"]
            and (x["url"].endswith(expected) or title_key(x["title"], "") == key)
            for x in items
        )
    decisions = []
    exits = pd.read_csv(REPORT / "exits.csv", dtype=str).set_index("ts_code")
    for r in details:
        code = r["ts_code"]
        if (
            not r.get("matched")
            or code not in exits.index
            or exits.at[code, "jsl_reason"] != "强赎"
        ):
            continue
        name = exits.at[code, "name"]
        path = ROOT / "sina_issuer_terms" / (code + ".json")
        if (
            not path.exists()
            or name not in r["title"]
            or not re.search("关于提前赎回", r["title"])
        ):
            continue
        for doc in json.loads(path.read_text(encoding="utf8"))["items"]:
            body = re.sub(r"\s+", "", doc["body"])
            if (
                doc["date"].replace("-", "") != r["ann_date"]
                or name not in doc["title"]
            ):
                continue
            if any(
                name in s
                and "董事会" in s
                and re.search("决定行使.{0,20}提前赎回权", s)
                for s in body.split("。")
            ):
                decisions.append(
                    {
                        "ts_code": code,
                        "ann_date": r["ann_date"],
                        "is_call": "公告实施强赎",
                        "source_url": doc["url"],
                        "second_url": r["em_url"],
                    }
                )
    pd.DataFrame(
        decisions, columns=COLUMNS["cb_call"] + ["source_url", "second_url"]
    ).drop_duplicates(["ts_code", "ann_date"]).to_csv(
        REPORT / "v1_retry_decisions.csv", index=False, encoding="utf-8-sig"
    )
    pd.DataFrame(details).to_csv(
        REPORT / "v1_targeted_retries.csv", index=False, encoding="utf-8-sig"
    )
    # An issuer-index match identifies the document. Only an explicit decision
    # for the named bond with a second source is eligible for the call ledger.
    store = Store()
    try:
        hi = cfg.backtest.dev_end.strftime("%Y%m%d")
        store.put(
            "v1_retry_summary",
            pd.DataFrame(
                [
                    {
                        "asof": hi,
                        "windows": len(windows),
                        "issuer_dates": len(jobs),
                        "failed": sum(bool(err) for _, err in results.values()),
                        "decisions": len(
                            {(r["ts_code"], r["ann_date"]) for r in decisions}
                        ),
                    }
                ]
            ),
            {"source": "开发期调仓合格池与失败查询交集"},
            "",
            hi,
        )
    finally:
        store.db.close()
    print(
        f"{len(windows)} windows, {len(jobs)} issuer dates, {sum(bool(e) for _, e in results.values())} query errors"
    )


if __name__ == "__main__":
    main()
