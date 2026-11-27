"""华宝基金 PCF：官网 API 网关（逆向自 static/js/common/common.js 签名拦截器）。
流程：
1. POST https://api.fsfund.com/v2/account/account/common/getSignKey {"netNo":"web"}
   → 动态签名密钥（服务端 10 分钟轮换）。
2. 业务参数 + netNo=web + timestamp(ms)，过滤空值后按 key 排序拼
   "k=v&k=v&" + "key=<签名密钥>"，MD5 得 signature，随 JSON body 提交，
   另加请求头 netNo: web。
3. POST /v2/webzk/queryController/getFundEtfday   {fundCode, startDate}
   → 头部（indexKey/indexValue 键值对：CashComponent/NAVperCU/NAV/
     EstimateCashComponent/MaxCashRatio/CreationRedemptionUnit/…）
   POST /v2/webzk/queryController/getFundShareInfo {fundCode, startDate}
   → 成分（stockCode/stockShort/number/tdbz/sgyjbl/shzjbl/sgtdje/shtdje/scid）。
实测 2026-11-25（158906）。"""
import hashlib
import json
import subprocess
import time

import requests

BASE = "https://api.fsfund.com/v2"
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"
REFERER = "https://www.fsfund.com/fund/158906/fundDetail.shtml"

_sign_key = {"value": None, "ts": 0.0}


def _post(url, body):
    headers = {"User-Agent": UA, "Content-Type": "application/json",
               "netNo": "web", "Referer": REFERER}
    try:
        r = requests.post(url, json=body, headers=headers, timeout=15)
        return r.json()
    except Exception:
        r = subprocess.run(
            ["curl", "-s", "--compressed", "--max-time", "15",
             "-H", f"User-Agent: {UA}", "-H", "Content-Type: application/json",
             "-H", "netNo: web", "-H", f"Referer: {REFERER}",
             "--data", json.dumps(body), url],
            capture_output=True, text=True, timeout=25)
        return json.loads(r.stdout)


def _get_sign_key():
    # 密钥 10 分钟轮换，缓存 5 分钟（与前端一致）
    if _sign_key["value"] and time.time() - _sign_key["ts"] < 300:
        return _sign_key["value"]
    j = _post(BASE + "/account/account/common/getSignKey", {"netNo": "web"})
    if j.get("code") != "0000" or not j.get("data"):
        return None
    _sign_key.update(value=j["data"], ts=time.time())
    return _sign_key["value"]


def _signed_post(path, params):
    key = _get_sign_key()
    if not key:
        return None
    p = {k: str(v) for k, v in params.items()
         if v is not None and str(v) not in ("", "null")}
    p["netNo"] = "web"
    p["timestamp"] = str(int(time.time() * 1000))
    sign_str = "".join(f"{k}={p[k]}&" for k in sorted(p)) + "key=" + key
    p["signature"] = hashlib.md5(sign_str.encode("utf-8")).hexdigest()
    return _post(BASE + "/webzk/queryController/" + path, p)


def _f(v):
    try:
        return float(str(v).replace(",", "").replace("%", "").strip())
    except (TypeError, ValueError):
        return None


def _limit(v):
    f = _f(v)
    return f or None


def fetch(code, date):
    # startDate 传空取最新清单（传具体日期 yyyy-MM-dd 实测返回空 data）
    hj = _signed_post("getFundEtfday", {"fundCode": code, "startDate": ""})
    if not hj or hj.get("code") != "0000" or not hj.get("data"):
        return None
    kv = {x.get("indexKey"): x.get("indexValue")
          for x in hj["data"] if x.get("indexKey")}
    ann = str(kv.get("latestAnnDate") or kv.get("TradingDay") or "").replace("-", "")
    head = {
        "code": code,
        "date": ann or str(date).replace("-", ""),
        "cr_unit": _f(kv.get("CreationRedemptionUnit")),
        "nav": _f(kv.get("NAV")),
        "nav_per_cu": _f(kv.get("NAVperCU")),
        "pre_cash": _f(kv.get("CashComponent")),
        "est_cash": _f(kv.get("EstimateCashComponent")),
        "max_cash_ratio": _f(kv.get("MaxCashRatio")),
        "creation_limit": _limit(kv.get("CreationLimit")),
        "redemption_limit": _limit(kv.get("RedemptionLimit")),
    }
    cj = _signed_post("getFundShareInfo", {"fundCode": code, "startDate": ""})
    if not cj or cj.get("code") != "0000":
        return None
    comps = []
    for x in cj.get("data") or []:
        sc = str(x.get("stockCode") or "").strip()
        if not (sc.isdigit() and len(sc) == 6) or sc == "159900":
            continue  # 159900 = 申赎现金行
        qty = _f(x.get("number"))
        if qty is None or qty <= 0:
            continue
        comps.append({
            "stock_code": sc,
            "stock_name": (x.get("stockShort") or "").strip(),
            "qty": qty,
            "sub_flag": str(x.get("tdbz") or ""),
            "sub_cash": _f(x.get("sgtdje")),
            "prem_rate": _f(x.get("sgyjbl")),
            "disc_rate": _f(x.get("shzjbl")),
        })
    if not comps:
        return None
    return {"head": head, "components": comps}
