"""富国基金 PCF：官网 JSON API（逆向自 fundDetail 页 FundEtfTable 组件）。
GET /ws-business-server/fund/getFundSz?productCode=<code>       头部
GET /ws-business-server/fund/getFundSgSzCfg?productCode=<code>&pageNum=1&pageSize=9999  成分
实测 2026-11-25 返回当日清单（158901，239 行，含 qty=0 纯现金替代行需剔除）。
注意：/etf/stockAddInfo 系列接口需登录（code 920），不可用；上述两个公开。"""
import json
import subprocess

import requests

BASE = "https://www.fullgoal.com.cn/ws-business-server"
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"


def _get(path, params):
    url = BASE + path
    headers = {"User-Agent": UA,
               "Referer": "https://www.fullgoal.com.cn/fundDetail/index.html"}
    qs = "&".join(f"{k}={v}" for k, v in params.items())
    try:
        r = requests.get(url, params=params, headers=headers, timeout=15)
        return r.json()
    except Exception:
        r = subprocess.run(
            ["curl", "-s", "--compressed", "--max-time", "15",
             "-H", f"User-Agent: {UA}", "-H", f"Referer: {headers['Referer']}",
             f"{url}?{qs}"],
            capture_output=True, text=True, timeout=25)
        return json.loads(r.stdout)


def _f(v):
    try:
        return float(str(v).replace(",", "").replace("%", "").strip())
    except (TypeError, ValueError):
        return None


def _pct(v):
    f = _f(v)
    return f / 100.0 if f is not None else None


def fetch(code, date):
    hj = _get("/fund/getFundSz", {"productCode": code})
    if hj.get("code") != 0 or not hj.get("data"):
        return None
    h = hj["data"]
    head = {
        "code": code,
        "date": h.get("tradeDate") or h.get("annDate") or date,
        "cr_unit": _f(h.get("minShdy")),
        "nav": _f(h.get("shareValue")),
        "nav_per_cu": _f(h.get("minShnav")),
        "pre_cash": _f(h.get("cashBalance")),
        "est_cash": _f(h.get("ygcashBalance")),
        "max_cash_ratio": _f(h.get("maxCashtd")),
        "creation_limit": _f(h.get("dtsgjjMaxfe")),
        "redemption_limit": _f(h.get("dtshjjMaxfe")),
    }
    comps = []
    cj = _get("/fund/getFundSgSzCfg",
              {"productCode": code, "pageNum": 1, "pageSize": 9999})
    rows = ((cj.get("data") or {}).get("list")) or []
    for x in rows:
        sc = str(x.get("stockCode") or "").strip()
        if not (sc.isdigit() and len(sc) == 6):
            continue
        qty = _f(x.get("num"))
        if qty is None or qty <= 0:
            continue  # 纯现金替代行（num=0）不占持仓
        comps.append({
            "stock_code": sc,
            "stock_name": (x.get("stockName") or "").strip(),
            "qty": qty,
            "sub_flag": str(x.get("cashBs") or ""),
            "sub_cash": _f(x.get("sgtdAmount")),
            "prem_rate": _pct(x.get("sgXjtd")),
            "disc_rate": _pct(x.get("shXjtd")),
        })
    if not comps:
        return None
    return {"head": head, "components": comps}
