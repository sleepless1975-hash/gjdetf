"""鹏华基金 PCF：官网 Vue SPA 后端 JSON API（逆向自 declaratRedemptList 组件 chunk）。
POST https://www.phfund.com.cn/web/fundDetail/getEtfPcfDiclsRecord
JSON body: {"fundCode": <code>, "pageNo": 1, "pageSize": 2000}
响应 data：头部（diclsDate/minPurRedemUnit/ltrdUnitNav/ltrdNetAssetValue/
ltrdCashDiff/estiCashDiff/cashSubstRateUplimit/dayAggrPurAmtUplimit/
dayAggrRedemAmtUplimit）+ pcfStockRlnList 成分（含 159900 申赎现金行需剔除）。
cashSubstFlag: 0禁止 1允许 2必须 3深市退补 4深市必须 5非沪深退补 6非沪深必须。
交叉验证：data.filePath 指向官方深交所格式 PCF XML
（/common/resource/etf/etfupload/<code>/<year>/pcf_<code>_<date>.xml），
2026-11-25 实测 XML 57 个 Component 与 API 57 行一致。"""
import json
import subprocess

import requests

API = "https://www.phfund.com.cn/web/fundDetail/getEtfPcfDiclsRecord"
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
    """申赎上限：0/0.00 表示没有限制。"""
    f = _f(v)
    return f or None


def fetch(code, date):
    body = {"fundCode": code, "pageNo": 1, "pageSize": 2000}
    headers = {"User-Agent": UA, "Content-Type": "application/json",
               "Referer": f"https://www.phfund.com.cn/web/FUND_{code}"}
    try:
        r = requests.post(API, json=body, headers=headers, timeout=15)
        j = r.json()
    except Exception:
        r = subprocess.run(
            ["curl", "-s", "--compressed", "--max-time", "15",
             "-H", f"User-Agent: {UA}", "-H", "Content-Type: application/json",
             "-H", f"Referer: {headers['Referer']}",
             "--data", json.dumps(body), API],
            capture_output=True, text=True, timeout=25)
        j = json.loads(r.stdout)
    d = j.get("data")
    if not d or not d.get("pcfStockRlnList"):
        return None
    head = {
        "code": code,
        "date": d.get("diclsDate") or date,
        "cr_unit": _f(d.get("minPurRedemUnit")),
        "nav": _f(d.get("ltrdUnitNav")),
        "nav_per_cu": _f(d.get("ltrdNetAssetValue")),
        "pre_cash": _f(d.get("ltrdCashDiff")),
        "est_cash": _f(d.get("estiCashDiff")),
        "max_cash_ratio": _pct(d.get("cashSubstRateUplimit")),
        "creation_limit": _limit(d.get("dayAggrPurAmtUplimit")),
        "redemption_limit": _limit(d.get("dayAggrRedemAmtUplimit")),
    }
    comps = []
    for x in d["pcfStockRlnList"]:
        sc = str(x.get("secCode") or "").strip()
        if not (sc.isdigit() and len(sc) == 6) or sc == "159900":
            continue  # 159900 = 申赎现金行
        qty = _f(x.get("stockVolume"))
        if qty is None or qty <= 0:
            continue
        comps.append({
            "stock_code": sc,
            "stock_name": (x.get("secName") or "").strip(),
            "qty": qty,
            "sub_flag": str(x.get("cashSubstFlag") or ""),
            "sub_cash": _f(x.get("substAmount")),
            "prem_rate": _pct(x.get("purCashSubstRate")),
            "disc_rate": _pct(x.get("redemDctRate")),
        })
    if not comps:
        return None
    return {"head": head, "components": comps}
