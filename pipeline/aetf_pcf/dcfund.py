"""大成基金 PCF：官网 thinkive 框架统一网关（逆向自产品详情页模块）。
POST https://www.dcfund.com.cn/servlet/json  funcNo=742020
必须带 X-Requested-With: XMLHttpRequest + Referer，否则被框架拦截。
参数 product_code=<code>&query_type=1(申赎清单)&exchange_type=1(沪深交所)。
响应 dataEtf[0]=头部、reslit=成分（c_marketno 101=沪市 102=深市，
含一行 159900「申赎现金」f_amount=0 需剔除）。
实测 2026-11-25 返回当日清单（158902，89 行）。"""
import json
import subprocess

import requests

API = "https://www.dcfund.com.cn/servlet/json"
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"


def _f(v):
    try:
        return float(str(v).replace(",", "").replace("%", "").strip())
    except (TypeError, ValueError):
        return None


def _pct(v):
    f = _f(v)
    return f / 100.0 if f is not None else None


def _limit(value, text):
    """申赎上限：text 为「不设上限」或值为 0 时返回 None。"""
    if text and "不设上限" in str(text):
        return None
    f = _f(value)
    return f or None


def fetch(code, date):
    form = {"funcNo": "742020", "product_code": code, "query_type": "1",
            "exchange_type": "1", "d_date": "", "start_date": "",
            "end_date": "", "curtPageNo": 1, "numPerPage": 2000}
    headers = {"User-Agent": UA, "X-Requested-With": "XMLHttpRequest",
               "Referer": ("https://www.dcfund.com.cn/main/fund/productdetail/"
                           f"index.shtml?product_code={code}")}
    try:
        r = requests.post(API, data=form, headers=headers, timeout=15)
        j = r.json()
    except Exception:
        body = "&".join(f"{k}={v}" for k, v in form.items())
        r = subprocess.run(
            ["curl", "-s", "--compressed", "--max-time", "15",
             "-H", f"User-Agent: {UA}",
             "-H", "X-Requested-With: XMLHttpRequest",
             "-H", f"Referer: {headers['Referer']}",
             "-H", "Content-Type: application/x-www-form-urlencoded; charset=UTF-8",
             "--data", body, API],
            capture_output=True, text=True, timeout=25)
        j = json.loads(r.stdout)
    etfs = j.get("dataEtf") or []
    if not etfs:
        return None
    h = etfs[0]
    head = {
        "code": code,
        "date": h.get("d_date") or date,
        "cr_unit": _f(h.get("f_unit")),
        "nav": _f(h.get("f_nav")),
        "nav_per_cu": _f(h.get("f_navpercu")),
        "pre_cash": _f(h.get("f_cash_component")),
        "est_cash": _f(h.get("f_cash")),
        "max_cash_ratio": _f(h.get("f_max_cash_ratio")),
        "creation_limit": _limit(h.get("daily_total_b_up_limit"),
                                 h.get("daily_total_b_up_limit_text")),
        "redemption_limit": _limit(h.get("daily_total_s_up_limit"),
                                   h.get("daily_total_s_up_limit_text")),
    }
    comps = []
    for x in j.get("reslit") or []:
        sc = str(x.get("c_stockcode") or "").strip()
        if not (sc.isdigit() and len(sc) == 6) or sc == "159900":
            continue  # 159900 = 申赎现金行
        qty = _f(x.get("f_amount"))
        if qty is None or qty <= 0:
            continue
        comps.append({
            "stock_code": sc,
            "stock_name": (x.get("c_stockname") or "").strip(),
            "qty": qty,
            "sub_flag": str(x.get("c_flag") or ""),
            "sub_cash": _f(x.get("f_cash")),
            "prem_rate": _pct(x.get("f_buyratio")),
            "disc_rate": _pct(x.get("f_sellratio")),
        })
    if not comps:
        return None
    return {"head": head, "components": comps}
