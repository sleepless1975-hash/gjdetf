"""工银瑞信 PCF：官网静态 JSON（Vue SPA 的 GETFROMJSON 数据源，无需登录）。
GET https://www.icbccs.com.cn/gyrx-file/json/getRedeem/{fundCode}.json
（www.icbccs.com.cn 307 跳转 www.icbcubs.com.cn，需跟随重定向）
响应 data.shenTradingDayInfoFormalVO=深市头部，
otherBeforeInfoFormalVO=T-1 现金差额/净值，
stocksFormalVOS=成分（含 159900 申赎现金行需剔除）。
crePremRate/flowRate 为百分数字符串（"34.00%"）。
实测 2026-11-25 返回当日清单（158905，43 行=42 股+1 现金，
与 totalRecordNum=43 自洽）。"""
import json
import subprocess

import requests

URL = "https://www.icbccs.com.cn/gyrx-file/json/getRedeem/{code}.json"
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"


def _f(v):
    try:
        return float(str(v).replace(",", "").replace("%", "").strip())
    except (TypeError, ValueError):
        return None


def _pct(v):
    f = _f(v)
    return f / 100.0 if f is not None else None


def _limit(v):
    """申赎上限：0 表示没有限制。"""
    f = _f(v)
    return f or None


def fetch(code, date):
    url = URL.format(code=code)
    headers = {"User-Agent": UA, "Referer": "https://www.icbccs.com.cn/"}
    try:
        r = requests.get(url, headers=headers, timeout=15)
        j = r.json()
    except Exception:
        r = subprocess.run(
            ["curl", "-sL", "--compressed", "--max-time", "15",
             "-H", f"User-Agent: {UA}", "-H", f"Referer: {headers['Referer']}",
             url],
            capture_output=True, text=True, timeout=25)
        j = json.loads(r.stdout)
    d = j.get("data")
    if not d or not d.get("shenTradingDayInfoFormalVO"):
        return None
    h = d["shenTradingDayInfoFormalVO"]
    pre = d.get("otherBeforeInfoFormalVO") or {}
    head = {
        "code": code,
        "date": (h.get("tradingDay") or date).replace("-", ""),
        "cr_unit": _f(h.get("creationRedemptionUnit")),
        "nav": _f(pre.get("navValue")),
        "nav_per_cu": _f(pre.get("navPercu")),
        "pre_cash": _f(pre.get("cashComponent")),
        "est_cash": _f(h.get("estimateCashComponent")),
        "max_cash_ratio": _pct(h.get("maxCashRatio")),
        "creation_limit": _limit(h.get("creationLimit")),
        "redemption_limit": _limit(h.get("redemptionLimit")),
    }
    comps = []
    for x in d.get("stocksFormalVOS") or []:
        sc = str(x.get("stockCode") or "").strip()
        if not (sc.isdigit() and len(sc) == 6) or sc == "159900":
            continue  # 159900 = 申赎现金行
        qty = _f(x.get("stockNum"))
        if qty is None or qty <= 0:
            continue
        comps.append({
            "stock_code": sc,
            "stock_name": (x.get("stockName") or "").strip(),
            "qty": qty,
            "sub_flag": str(x.get("insteadFlag") or ""),
            "sub_cash": _f(x.get("subscriptionReplacementAmount")),
            "prem_rate": _pct(x.get("crePremRate")),
            "disc_rate": _pct(x.get("redDscRate")),
        })
    if not comps:
        return None
    return {"head": head, "components": comps}
