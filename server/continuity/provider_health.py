"""Probe real entitlements separately from the official close and warn before the estimated expiry."""
import json
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
from quant_cb.provider import PROBES

STATE = Path(os.getenv("STATE_DIRECTORY", "/var/lib/quant-cb-provider-health"))
TZ = ZoneInfo("Asia/Shanghai")
REQUIRED = ("trade_cal", "cb_basic", "cb_daily", "daily", "adj_factor", "index_daily",
            "cb_rating", "cb_share", "namechange", "suspend_d", "index_member_all")

def atomic(path, data):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf8")
    tmp.replace(path)

def probe(api, credential="TUSHARE_TOKEN"):
    params, fields = PROBES[api]
    token = os.environ.get(credential)
    if not token:
        return api, "凭据缺失"
    for attempt in range(2):
        try:
            reply = requests.post("https://api.tushare.pro", json={"api_name":api, "token":token,
                                  "params":{**params, "limit":1}, "fields":fields},
                                  timeout=(5,12), allow_redirects=False)
            if reply.status_code != 200:
                problem = f"HTTP {reply.status_code}"
            else:
                obj = reply.json()
                if obj["code"] != 0:
                    msg = str(obj.get("msg",""))
                    if any(word in msg for word in ("权限", "积分", "token", "凭证")):
                        return api, "权限或凭据异常"
                    problem = f"接口错误 {obj['code']}" if type(obj["code"]) is int else "接口错误"
                elif not obj["data"]["fields"] or not obj["data"]["items"]:
                    problem = "已知样本为空"
                elif not set(filter(None,fields.split(","))).issubset(obj["data"]["fields"]):
                    problem = "样本缺字段"
                else:
                    return api, "正常"
        except (ValueError, KeyError, TypeError, requests.RequestException) as err:
            problem = type(err).__name__
        if attempt == 0:
            time.sleep(2)
    return api, problem

def send(text):
    secret=(Path(os.environ["CREDENTIALS_DIRECTORY"])/"webhook").read_text().strip()
    if not re.fullmatch(r"https://open[.]feishu[.]cn/open-apis/bot/v2/hook/[0-9a-fA-F-]{36}",secret):
        raise RuntimeError("invalid Feishu configuration")
    try:
        response=requests.post(secret,json={"msg_type":"text","content":{"text":text}},timeout=12,allow_redirects=False)
        data=response.json()
        code=data.get("code",data.get("StatusCode"))
        if response.status_code != 200 or type(code) is not int or code != 0:
            raise RuntimeError("Feishu rejected notification")
    except (ValueError,requests.RequestException):
        raise RuntimeError("Feishu transport or response error") from None
    print("Feishu accepted provider-health notification (code=0)",flush=True)

def run():
    now=datetime.now(TZ)
    day=now.date()
    with ThreadPoolExecutor(max_workers=2) as pool:
        checks=dict(pool.map(probe, REQUIRED))
        alternate = {}
        if os.environ.get("TUSHARE_BACKUP_TOKEN") and os.environ["TUSHARE_BACKUP_TOKEN"] != os.environ.get("TUSHARE_TOKEN"):
            alternate = dict(pool.map(lambda api: probe(api, "TUSHARE_BACKUP_TOKEN"), REQUIRED))
    failed={k:v for k,v in checks.items() if v!="正常"}
    history=STATE/"checks"
    history.mkdir(exist_ok=True)
    missing = [k for k in failed if alternate.get(k) != "正常"]
    atomic(history/(now.strftime("%Y%m%dT%H%M%S%f")+".json"),{
        "at":now.isoformat(),"checks":checks,"alternate":alternate, "uncovered":missing,
        "estimated_expiry":os.environ["TUSHARE_ESTIMATED_EXPIRY"],
    })
    path=STATE/"delivery.json"
    state=json.loads(path.read_text()) if path.exists() else {}
    messages=[]
    if failed and (state.get("failures")!=failed or state.get("day")!=day.isoformat()
                   or state.get("uncovered")!=missing):
        messages.append("【可转债 · 数据源预警】Tushare 已知样本检查异常："+"，".join(f"{k}（{v}）" for k,v in failed.items())+
                        "。主备均不可读的接口为 " + ("、".join(missing) or "无") + "。请核实当日数据完整性。")
    elif not failed and state.get("failures"):
        messages.append("【可转债 · 数据源恢复】Tushare 11 个必需接口均已恢复读取。请查看当日日报确认缺口是否补齐。")
    deadline=date.fromisoformat(os.environ["TUSHARE_ESTIMATED_EXPIRY"])
    days=(deadline-day).days
    threshold=next((n for n in (0,1,3,7,14) if days<=n),None)
    marker=f"{deadline}/{threshold}"
    if threshold is not None and marker!=state.get("reminder"):
        when="今天" if days==0 else (f"还有 {days} 天" if days>0 else f"已过 {abs(days)} 天")
        messages.append(f"【可转债 · Tushare 到期提醒】按 Ian 提供的预计日期 {deadline}（待个人中心确认），{when}。"+
                        f"本次检查 {len(REQUIRED)-len(failed)}/11 个必需接口可读。请核对到期后有效积分及权限，避免收盘数据中断。")
    if messages:
        send("\n\n".join(messages))
    atomic(path, {"day":str(day),"failures":failed,"uncovered":missing,
                  "reminder":marker if threshold is not None else None})
    print(f"Probed {len(checks)} endpoints, failed={len(failed)}, estimated_expiry={deadline}, days={days}",flush=True)

if __name__=="__main__":
    try:
        run()
    except Exception as exc:
        print(f"Provider health check failed: {type(exc).__name__}",file=sys.stderr)
        sys.exit(1)
