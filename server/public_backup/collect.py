"""Independent closing archive. Do not feed these observations to a signed account."""
import csv
import gzip
import hashlib
import json
import os
import re
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

TZ = ZoneInfo("Asia/Shanghai")
ROOT = Path("/var/lib/quant-cb-public-quotes")
EM = "https://datacenter-web.eastmoney.com/api/data/v1/get"
SINA = "https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/Market_Center."
TENCENT = "https://qt.gtimg.cn/q="
CODE = re.compile(r"(?:(?:110|111|113|118)\d{3}\.SH|(?:123|127|128)\d{3}\.SZ)")
F = ("open", "high", "low", "close", "pre_close", "vol", "amount")
INDEX = ("sh000001", "sz399001", "sh000832", "sh000985")
VALS = "DATE,SECUCODE,FCLOSE,SWAPVALUE,SWAPOR,PUREBONDVALUE,PUREBONDOR"
TERMS = "SECUCODE,LISTING_DATE,DELIST_DATE,SECURITY_NAME_ABBR,CONVERT_STOCK_CODE,TRANSFER_START_DATE,TRANSFER_END_DATE,INITIAL_TRANSFER_PRICE,RATING,REDEEM_CLAUSE"

def now():
    return datetime.now(TZ)

def write(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False)+"\n",encoding="utf-8")

def ascode(s):
    return s[2:]+"."+s[:2].upper()

def dfcode(code):
    return code[-2:].lower()+code[:6]

def parse_tx(raw):
    out={}
    for key, data in re.findall(r'v_((?:sz|sh)\d{6})="([^"]*)";',raw):
        a=data.split("~")
        if len(a)<38 or a[2] != key[2:]:
            continue
        out[ascode(key)]=a
    return out

def parse_sina_quotes(raw):
    found = {}
    for symbol,text in re.findall(r'var hq_str_((?:sz|sh)\d{6})="([^"]*)";', raw):
        a=text.split(",")
        if len(a)>=32:
            found[ascode(symbol)]=a
    return found

def same_session(a,day):
    stamp=a[30]
    return bool(re.fullmatch(r"\d{14}",stamp) and stamp[:8]==day.replace("-","") and stamp[8:] >= "150000")

class Capture:
    def __init__(self, directory, day):
        self.directory = directory
        self.day = day
        self.raw = []
        self.errors = {}
        self.sina_catalog = {}
        self.http = requests.Session()
        self.http.headers["User-Agent"]="quant-cb-public-archive/1.0"
    def get(self, name, url, params=None):
        for attempt in range(3):
            try:
                response = self.http.get(url, params=params, timeout=(5, 15), headers={"Referer":"https://finance.sina.com.cn/"} if url.startswith("https://hq.sinajs.cn/list=") else {})
                response.raise_for_status()
                break
            except requests.RequestException:
                if attempt == 2:
                    raise
                time.sleep(1+attempt)
        content = response.content
        target = self.directory / (name + ".gz")
        target.write_bytes(gzip.compress(content,mtime=0))
        self.raw.append({"file":target.name,"url":response.url,"retrieved_at":now().isoformat(),
                         "bytes_uncompressed":len(content), "sha256_uncompressed":hashlib.sha256(content).hexdigest(),
                         "sha256_file":hashlib.sha256(target.read_bytes()).hexdigest()})
        return content
    def query(self, name, fn, fallback):
        try:
            return fn()
        except (requests.RequestException, KeyError, IndexError, ValueError, TypeError, ArithmeticError) as error:
            self.errors[name] = f"{type(error).__name__}: {str(error)[:200]}"
            return fallback
    def em(self, name, report, columns, extra):
        rows=[]
        params={"reportName":report, "columns":columns,"pageSize":500,"sortColumns":"SECUCODE","sortTypes":1, **extra}
        count=None
        for i in range(1,101):
            resp=json.loads(self.get(f"em-{name}-{i}",EM,{**params,"pageNumber":i}))
            result=resp.get("result")
            if not result:
                raise ValueError(f"{report}: missing daily result")
            count=result["count"] if count is None else count
            if result["count"]!=count:
                raise ValueError("pagination count changed")
            rows.extend(result["data"])
            if i>=result["pages"]:
                break
        if len(rows)!=count or len({r["SECUCODE"] for r in rows})!=count:
            raise ValueError("incomplete pagination")
        if name=="valuation" and any(r["DATE"][:10]!=self.day for r in rows):
            raise ValueError("valuation as-of mismatch")
        return {r["SECUCODE"]:r for r in rows if CODE.fullmatch(r["SECUCODE"])}
    def sina_pages(self, *, reverse=False):
        endpoint = "getHQNodeData" if reverse else "getHQNodeDataSimple"
        label = "sina-verify" if reverse else "sina"
        rows = {}
        for page in range(1, 101):
            params = {"node": "hskzz_z", "num": 80, "page": page, "asc": int(not reverse),
                      "sort": "symbol", "_s_r_a": "page"}
            raw = self.get(f"{label}-{page}", SINA + endpoint, params)
            batch = json.loads(raw.decode("gb18030"))
            if batch is None or batch == []:
                symbols = list(rows)
                if symbols != sorted(symbols, reverse=reverse):
                    raise ValueError(f"{endpoint} returned unsorted symbols")
                return rows
            if not isinstance(batch, list) or len(batch) > params["num"]:
                raise ValueError(f"{endpoint} returned an invalid page")
            for item in batch:
                symbol = item["symbol"]
                if not isinstance(symbol, str) or not re.fullmatch(r"[a-z]{2}[0-9]{6}", symbol) or symbol in rows:
                    raise ValueError(f"{endpoint} returned an invalid or duplicate symbol")
                rows[symbol] = item
        raise ValueError(f"{endpoint} never returned a terminal page")

    def sina(self):
        reported = int(json.loads(self.get("sina-count", SINA + "getHQNodeStockCount", {"node": "hskzz_z"})))
        rows = self.sina_pages()
        self.sina_catalog.update(reported=reported, enumerated=len(rows))
        if reported <= 0 or len(rows) < reported:
            raise ValueError(f"Sina list returned {len(rows)} symbols for reported count {reported}")
        if len(rows) > reported:
            verified = self.sina_pages(reverse=True)
            self.sina_catalog["verified_by_reverse_list"] = len(verified)
            if verified.keys() != rows.keys():
                raise ValueError("Sina simple and full listings disagree on symbols")
        return {ascode(symbol): row for symbol, row in rows.items() if CODE.fullmatch(ascode(symbol))}
    def collect(self):
        anchor=self.query("market-index",lambda:parse_tx(self.get("market-indices",TENCENT+",".join(INDEX)).decode("gb18030")),{})
        anchor_dates={k:v[30] for k,v in anchor.items()}
        active_session=all(k in anchor and same_session(anchor[k],self.day) for k in ("000001.SH","399001.SZ"))
        # No date on a Sina snapshot; only corroborated same-day Tencent rows are merged below.
        sina=self.query("sina",self.sina,{})
        valuation=self.query("em-valuation",lambda:self.em("valuation","RPTA_WEB_KZZ_LS",VALS,{"filter":"(DATE='"+self.day+"')"}),{})
        basic=self.query("em-catalog",lambda:self.em("catalog","RPT_BOND_CB_LIST",TERMS,{}),{})
        listed={c for c,r in basic.items() if r['LISTING_DATE'] and r['LISTING_DATE'][:10]<=self.day and
                (not r['DELIST_DATE'] or r['DELIST_DATE'][:10]>=self.day)}
        ids=sorted(set(sina)|set(valuation)|listed)
        tx={}
        dated_sina={}
        for j in range(0,len(ids),60):
            query=",".join(dfcode(c) for c in ids[j:j+60])
            tx.update(self.query(f"tencent-{j//60}",lambda:parse_tx(self.get(f"tencent-{j//60}",TENCENT+query).decode("gb18030")),{}))
            dated_sina.update(self.query(f"sina-quoted-{j//60}",lambda:parse_sina_quotes(self.get(f"sina-quoted-{j//60}","https://hq.sinajs.cn/list="+query).decode("gb18030")),{}))
        rows=[]
        for c in ids:
            a=tx.get(c)
            current=bool(a and same_session(a,self.day))
            row={"code":c,"date":self.day,"in_sina":c in sina,"in_em_listed":c in listed,
                 "tencent_time":a[30] if a else "","same_day_tencent":current}
            sq=dated_sina.get(c)
            fresh_sina=bool(sq and sq[30]==self.day and sq[31]>="15:00:00")
            row["sina_quote_time"]=sq[30]+" "+sq[31] if sq else ""
            row["same_day_sina"]=fresh_sina
            if current:
                vals=[float(a[i]) for i in [5,33,34,3,4,6]]
                # Tencent field 57 is in CNY 10,000. Field 35 also carries amount rounded to yuan.
                if len(a)>57 and a[57]:
                    vals.append(float(a[57]))
                elif len(a[35].split("/"))==3:
                    vals.append(float(a[35].split("/")[2])/10000)
                else:
                    vals.append(None)
                row.update(zip(F,vals))
                row["quote_source"]="Tencent"
                row["vol_source"]="Tencent whole lots"
                row["tencent_whole_lots"]=row["vol"]
            if fresh_sina:
                # The dated Sina quote reports individual bonds, including fractional lots on SZ.
                sv=[float(sq[i]) for i in [1,4,5,3,2,8,9]]
                sv[-2]/=10
                sv[-1]/=10000
                if current:
                    tol=[.00051]*5+[.500001,.00051]
                    row["sina_matching_fields"]=sum(x is not None and abs(x-y)<=t for x,y,t in zip(vals,sv,tol))
                    if row["sina_matching_fields"]==7:
                        row["vol"]=sv[-2]
                        row["vol_source"]="Sina individual bonds / 10, Tencent agrees within half a lot"
                else:
                    row.update(zip(F,sv))
                    row["quote_source"]="Sina dated"
                    row["vol_source"]="Sina individual bonds / 10"
            if c in valuation:
                er=valuation[c]
                row.update({k:er.get(k) for k in ['FCLOSE','SWAPVALUE','SWAPOR','PUREBONDVALUE','PUREBONDOR']})
            rows.append(row)
        fields=['code','date','in_sina','in_em_listed','tencent_time','same_day_tencent','sina_quote_time','same_day_sina','quote_source','vol_source','tencent_whole_lots',*F,'sina_matching_fields','FCLOSE','SWAPVALUE','SWAPOR','PUREBONDVALUE','PUREBONDOR']
        fn=self.directory/"public.csv"
        with fn.open("w",encoding="utf-8",newline="") as f:
            writer=csv.DictWriter(f,fieldnames=fields); writer.writeheader();writer.writerows(rows)
        no_today=[r['code'] for r in rows if r["in_em_listed"] and not r["same_day_tencent"]]
        fresh_trades=[r for r in rows if r.get("vol",0)>0]
        mismatches={r['code']:r['sina_matching_fields'] for r in fresh_trades if 'sina_matching_fields' in r and r['sina_matching_fields']<7}
        summary={"observation":self.day,"mode":"raw shadow only; no input to forward accounts","archive_time":now().isoformat(),
                 "same_session_both_market_indices":active_session,"index_timestamps":anchor_dates,
                 "em_listed_prefix_universe":len(listed),"sina_prefix_universe":len(sina),"em_valuation_prefix_universe":len(valuation),
                 "union_prefix_universe":len(ids),"universe_rule":"daily union of live public catalogs for SH 110/111/113/118 and SZ 123/127/128; includes any private issues with matching prefixes",
                 "tencent_same_day_quotes":sum(r["same_day_tencent"] for r in rows),"traded":len(fresh_trades),"sina_same_day_quotes":sum(r["same_day_sina"] for r in rows),
                 "em_listed_no_current_tencent_quote":no_today,"traded_em_close_differences":{r['code']:r['close']-r['FCLOSE'] for r in fresh_trades if r.get('FCLOSE') is not None and abs(r['close']-r['FCLOSE'])>.00051},
                 "traded_no_em_valuation":[r['code'] for r in fresh_trades if r.get('SWAPVALUE') is None],
                 "sina_tx_rounding_tolerances":{"volume_lots":0.500001,"other_fields":0.00051},"traded_sina_seven_field_matches":sum(r.get("sina_matching_fields")==7 for r in fresh_trades),"traded_sina_mismatches":mismatches,
                 "public_csv_sha256":hashlib.sha256(fn.read_bytes()).hexdigest(),
                 "amount_units":"Tencent 10,000 CNY; Sina amount CNY / 10000. Tencent volume lots; Sina bonds / 10.",
                 "valuation_units":"FCLOSE/SWAPVALUE/PUREBONDVALUE per 100 CNY face. SWAPOR/PUREBONDOR percentage points. Public modeled bond floor is not equivalent to Tushare.",
                 "sina_catalog":self.sina_catalog,"errors":self.errors,"sources":self.raw}
        write(self.directory/"manifest.json",summary)
        if active_session:
            return (not self.errors and bool(fresh_trades and valuation and listed)
                    and summary["traded_sina_seven_field_matches"] == len(fresh_trades)
                    and not summary["traded_em_close_differences"]
                    and not summary["traded_no_em_valuation"])
        # Both benchmark clocks from a prior day typically indicate a closure. Do not declare a valid trading day.
        return bool(anchor.get('000001.SH') and anchor.get('399001.SZ') and
                    anchor['000001.SH'][30][:8]==anchor['399001.SZ'][30][:8]<self.day.replace("-","") and not valuation)

def main():
    stamp=now()
    if stamp.hour<15:
        print("Awaiting market close.");return 0
    day=stamp.date().isoformat()
    parent=ROOT/day
    parent.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(dir=parent) as temp:
        dest=Path(temp)/"capture";dest.mkdir()
        ok=Capture(dest,day).collect()
        label=stamp.strftime("%H%M%S-%f")
        dest.rename(parent/label)
    print(f"Public-only archive {day}/{label}; acquisition {'ok' if ok else 'partial; review manifest'}")
    return 0 if ok else 1

if __name__=="__main__":
    sys.exit(main())
