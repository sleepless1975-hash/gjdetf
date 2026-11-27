"""建信基金 PCF：官网 Vue SPA 后端 JSON API（逆向自 chunk0 的 fund/etf 服务）。
GET https://www.ccbfund.cn/website/v1/api/fund/etf?fundCode=<code>&date=<yyyy-MM-dd>
响应 data.etf：
  baseInfo: trdDt/fundId/managerName
  curTrdDayInfo: creationLimit/redemptionLimit/estimateCashCmp/
    creationRedemptionUnit/maxCashRatio("50.0%")
  preTrdDayInfo: cashCmp/nAV/nAVperCU
  stockInfoArr: stockCode/stockName/stockNum/stockFlag/stockRatio("34.0%")/
    stockCreationAmount/stockRedemptionAmount（含 159900 申赎现金行需剔除）
交叉验证：data.url 指向官方 PCF 文件
  （/resource/upload/etf/<发布日>/pcf_<code>_<trdDt>.xml）。
实测 2026-11-25（158909，94 行含 1 现金行 + 4 行 qty=0）。"""
import json
import subprocess

import requests

API = "https://www.ccbfund.cn/website/v1/api/fund/etf"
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
    f = _f(v)
    return f or None


def fetch(code, date):
    d = str(date).replace("-", "")
    qdate = f"{d[:4]}-{d[4:6]}-{d[6:8]}" if len(d) == 8 else str(date)
    headers = {"User-Agent": UA, "Referer": "https://www.ccbfund.cn/"}
    params = {"fundCode": code, "date": qdate}
    try:
        r = requests.get(API, params=params, headers=headers, timeout=15)
        j = r.json()
    except Exception:
        r = subprocess.run(
            ["curl", "-sL", "--compressed", "--max-time", "15",
             "-H", f"User-Agent: {UA}", "-H", f"Referer: {headers['Referer']}",
             f"{API}?fundCode={code}&date={qdate}"],
            capture_output=True, text=True, timeout=25)
        j = json.loads(r.stdout)
    data = j.get("data") or {}
    etf = data.get("etf")
    if not etf or not etf.get("baseInfo"):
        return None
    cur = etf.get("curTrdDayInfo") or {}
    pre = etf.get("preTrdDayInfo") or {}
    head = {
        "code": code,
        "date": etf["baseInfo"].get("trdDt") or d,
        "cr_unit": _f(cur.get("creationRedemptionUnit")),
        "nav": _f(pre.get("nAV")),
        "nav_per_cu": _f(pre.get("nAVperCU")),
        "pre_cash": _f(pre.get("cashCmp")),
        "est_cash": _f(cur.get("estimateCashCmp")),
        "max_cash_ratio": _pct(cur.get("maxCashRatio")),
        "creation_limit": _limit(cur.get("creationLimit")),
        "redemption_limit": _limit(cur.get("redemptionLimit")),
    }
    comps = []
    for x in etf.get("stockInfoArr") or []:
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
            "sub_flag": str(x.get("stockFlag") or ""),
            "sub_cash": _f(x.get("stockCreationAmount")),
            "prem_rate": _pct(x.get("stockRatio")),
            "disc_rate": _pct(x.get("redemptionAmount")),
        })
    if not comps:
        return None
    return {"head": head, "components": comps}
