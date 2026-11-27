"""南方基金 PCF：官网 JSON API。
POST https://www.nffund.com/nfwebApi/trade/subAndRedempList  fundCode=<code>
实测 2026-11-23 返回完整头部 + 成分列表（含一行「申赎现金」需剔除）。
date 参数暂不支持历史（官网按日期查询页存在，API 默认返回最新）。"""
from pipeline import em

API = "https://www.nffund.com/nfwebApi/trade/subAndRedempList"


def _f(v):
    try:
        return float(str(v).replace(",", "").replace("%", "").strip())
    except (TypeError, ValueError):
        return None


def _pct(v):
    f = _f(v)
    return f / 100.0 if f is not None else None


def fetch(code, date):
    import requests
    headers = {"User-Agent": "Mozilla/5.0",
               "Referer": f"https://www.nffund.com/new/personal-financing/detail.html?fundCode={code}"}
    try:
        r = requests.post(API, data={"fundCode": code, "curPage": 1,
                                     "pageSize": 2000},
                          headers=headers, timeout=15)
        j = r.json()
    except Exception:
        import subprocess
        r = subprocess.run(
            ["curl", "-s", "--compressed", "--max-time", "15",
             "-H", f"User-Agent: {headers['User-Agent']}",
             "-H", f"Referer: {headers['Referer']}",
             "-d", f"fundCode={code}&curPage=1&pageSize=2000", API],
            capture_output=True, text=True, timeout=25)
        import json
        j = json.loads(r.stdout)
    if j.get("code") != "ETS-5BP00000" or not j.get("data"):
        return None
    d = j["data"]
    td = str(d.get("TradingDay") or "")
    head = {
        "code": code,
        "date": f"{td[:4]}-{td[4:6]}-{td[6:8]}" if len(td) == 8 else date,
        "cr_unit": _f(d.get("CreationRedemptionUnit")),
        "nav": _f(d.get("NAV")),
        "nav_per_cu": _f(d.get("NAVperCU")),
        "pre_cash": _f(d.get("CashComponent")),
        "est_cash": _f(d.get("EstimateCashComponent")),
        "max_cash_ratio": _f(d.get("MaxCashRatio")),
        "creation_limit": _f(d.get("CreationLimit")) or None,
        "redemption_limit": _f(d.get("RedemptionLimit")) or None,
    }
    comps = []
    for x in d.get("list") or []:
        sc = str(x.get("stockCode") or "").strip()
        if not (sc.isdigit() and len(sc) == 6) or sc == "159900":
            continue
        qty = _f(x.get("stockQuality"))
        if qty is None or qty <= 0:
            continue
        comps.append({
            "stock_code": sc,
            "stock_name": (x.get("stockName") or "").strip(),
            "qty": qty,
            "sub_flag": str(x.get("permit") if x.get("permit") is not None else ""),
            "sub_cash": _f(x.get("subMoney")),
            "prem_rate": _pct(x.get("percent")),
            "disc_rate": None,
        })
    if not comps:
        return None
    return {"head": head, "components": comps}
