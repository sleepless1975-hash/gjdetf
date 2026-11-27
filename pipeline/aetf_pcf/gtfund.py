"""国泰基金 PCF：官网 cochin API 网关（逆向自 dist/js/common.js 的 common/cochin 模块）。
POST https://e.gtfund.com/Etrade/Public/cochin/info.etf
JSON body: {"api":"info.etf","params":{"code":<code>,"date":<ISO 日期>}}
注意：CDN WAF 对首次请求返回 307 + Set-Cookie: C3VK=<凭证>（Max-Age=300），
必须带 cookie 原样重发同一 POST 才返回 200（requests.Session 自动处理）。
响应：
  info: [["交易日","20261125","TradingDay"],...]
  t-1.properties: CashComponent/NAVperCU/NAV
  t.properties: EstimateCashComponent/MaxCashRatio("50%")/CreationLimit(0=无限制)/
    RedemptionLimit/CreationRedemptionUnit
  securities.rows: [代码,代码源,简称,替代标志(允许/必须/禁止),数量,溢价比例%,
    折价比例%,申购替代金额,赎回替代金额]，含 159900 申赎现金行需剔除。
服务端偶发 hashcash PoW 质询（x-cochin-hashcash），实测 2026-11-25 未触发。
"""
import json
import subprocess

import requests

URL = "https://e.gtfund.com/Etrade/Public/cochin/info.etf"
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"
REFERER = "https://e.gtfund.com/Etrade/Jijin/view/id/158907"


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


def _props(pairs):
    return {p[2]: p[1] for p in pairs or [] if len(p) >= 3}


def fetch(code, date):
    d = str(date).replace("-", "")
    iso = f"{d[:4]}-{d[4:6]}-{d[6:8]}T00:00:00.000Z" if len(d) == 8 else str(date)
    body = {"api": "info.etf", "params": {"code": code, "date": iso}}
    headers = {"User-Agent": UA, "Content-Type": "application/json; charset=utf-8",
               "Referer": REFERER}
    try:
        s = requests.Session()
        r = s.post(URL, json=body, headers=headers, timeout=15,
                   allow_redirects=False)
        if r.status_code in (301, 302, 303, 307, 308):
            # WAF 质询：已种下 C3VK cookie，原样重发
            r = s.post(URL, json=body, headers=headers, timeout=15,
                       allow_redirects=False)
        j = r.json()
    except Exception:
        # curl 双通道：-c/-b 带 cookie jar，手动两跳
        cmd = ["curl", "-s", "--compressed", "--max-time", "15",
               "-c", "/tmp/gtfund_ck.txt", "-b", "/tmp/gtfund_ck.txt",
               "-H", f"User-Agent: {UA}",
               "-H", "Content-Type: application/json; charset=utf-8",
               "-H", f"Referer: {REFERER}",
               "--data", json.dumps(body), URL]
        subprocess.run(cmd, capture_output=True, text=True, timeout=25)
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=25)
        j = json.loads(r.stdout)
    info = _props(j.get("info"))
    if not info.get("TradingDay"):
        return None
    t1 = _props((j.get("t-1") or {}).get("properties"))
    t = _props((j.get("t") or {}).get("properties"))
    head = {
        "code": code,
        "date": info["TradingDay"],
        "cr_unit": _f(t.get("CreationRedemptionUnit")),
        "nav": _f(t1.get("NAV")),
        "nav_per_cu": _f(t1.get("NAVperCU")),
        "pre_cash": _f(t1.get("CashComponent")),
        "est_cash": _f(t.get("EstimateCashComponent")),
        "max_cash_ratio": _pct(t.get("MaxCashRatio")),
        "creation_limit": _limit(t.get("CreationLimit")),
        "redemption_limit": _limit(t.get("RedemptionLimit")),
    }
    comps = []
    for row in (j.get("securities") or {}).get("rows") or []:
        sc = str(row[0] or "").strip()
        if not (sc.isdigit() and len(sc) == 6) or sc == "159900":
            continue  # 159900 = 申赎现金行
        qty = _f(row[4] if len(row) > 4 else None)
        if qty is None or qty <= 0:
            continue
        comps.append({
            "stock_code": sc,
            "stock_name": str(row[2] or "").strip(),
            "qty": qty,
            "sub_flag": str(row[3] or ""),
            "sub_cash": _f(row[7] if len(row) > 7 else None),
            "prem_rate": _pct(row[5] if len(row) > 5 else None),
            "disc_rate": _pct(row[6] if len(row) > 6 else None),
        })
    if not comps:
        return None
    return {"head": head, "components": comps}
