"""东方财富免费行情接口封装（push2 / push2his），带重试与超时。
server.py 与 daily_update.py 共用。

2026-11-16：东财开始按 TLS/HTTP 指纹拦截 python-requests（连接被直接 reset），
curl/浏览器指纹正常。_get 因此改为双通道：requests 优先，连接类异常回落到
curl 子进程。"""
import json
import re
import subprocess
import time
from urllib.parse import urlencode

import requests

PUSH2 = "https://push2.eastmoney.com/api/qt"
PUSH2HIS = "https://push2his.eastmoney.com/api/qt"
HEADERS = {"Referer": "https://quote.eastmoney.com/", "User-Agent": "Mozilla/5.0"}
TIMEOUT = 8


def _get_via_curl(url, params, headers=None):
    """curl 子进程通道：浏览器级 TLS 指纹，绕过对 python-requests 的封锁。"""
    h = headers or HEADERS
    full = url + "?" + urlencode(params)
    r = subprocess.run(
        ["curl", "-s", "--max-time", str(TIMEOUT), "-H",
         f"Referer: {h['Referer']}", "-H", f"User-Agent: {h['User-Agent']}",
         full],
        capture_output=True, text=True, timeout=TIMEOUT + 5)
    if r.returncode != 0 or not r.stdout:
        raise RuntimeError(f"curl 失败 rc={r.returncode}")
    return json.loads(r.stdout)


def _get(url, params, tries=3, headers=None):
    h = headers or HEADERS
    last = None
    use_curl = False  # requests 一旦被断连，本轮之后直接走 curl
    for i in range(tries):
        try:
            if use_curl:
                j = _get_via_curl(url, params, h)
            else:
                r = requests.get(url, params=params, headers=h, timeout=TIMEOUT)
                r.raise_for_status()
                j = r.json()
            if j is not None:
                return j
        except (requests.exceptions.ConnectionError,) as e:
            # 指纹封锁的典型特征：连接被 reset。立即且永久切换到 curl 通道
            use_curl = True
            last = e
        except Exception as e:  # noqa: BLE001
            last = e
        time.sleep(0.3 * (i + 1))
    raise RuntimeError(f"请求失败 {url}: {last}")


def _get_official(url, params, headers):
    """交易所官方接口专用：requests → curl 全异常兜底（官方站证书链/反爬各异）。"""
    try:
        return _get(url, params, headers=headers)
    except Exception:
        return _get_via_curl(url, params, headers)


# ---------- 交易所官方按日份额（信息披露口径，消除行情快照 T+1~T+2 滞后） ----------
SSE_HEADERS = {"Referer": "https://www.sse.com.cn/", "User-Agent": "Mozilla/5.0"}
SZSE_HEADERS = {"Referer": "https://www.szse.cn/", "User-Agent": "Mozilla/5.0"}


def sse_etf_shares(day):
    """上交所官方 ETF 份额（按日归档，清算后权威）。day: YYYY-MM-DD。
    全天沪市全部 ETF 一次返回，返回 {code: 份额(份)}（官方 TOT_VOL 单位为万份）。"""
    j = _get_official("https://query.sse.com.cn/commonQuery.do", {
        "sqlId": "COMMON_SSE_ZQPZ_ETFZL_XXPL_ETFGM_SEARCH_L",
        "STAT_DATE": day, "isPagination": "true",
        "pageHelp.pageSize": 10000, "pageHelp.pageNo": 1,
        "pageHelp.beginPage": 1, "pageHelp.cacheSize": 1, "pageHelp.endPage": 1,
    }, SSE_HEADERS)
    return {x["SEC_CODE"]: float(x["TOT_VOL"]) * 1e4
            for x in ((j.get("pageHelp") or {}).get("data") or [])}


def szse_fund_shares(code, start, end):
    """深交所官方基金份额（按日归档；官方注明 T+1 早间更新的 T 日规模为准）。
    start/end: YYYY-MM-DD（单次区间上限约 180 天）。返回 {date: 份额(份)}。"""
    out = {}
    pn = 1
    while True:
        try:
            j = _get_official("https://www.szse.cn/api/report/ShowReport/data", {
                "SHOWTYPE": "JSON", "CATALOGID": "scsj_fund_jjgm", "jjlb": "ETF",
                "txtDm": code, "txtStart": start, "txtEnd": end,
                "TABKEY": "tab1", "PAGENO": pn, "random": 0.7,
            }, SZSE_HEADERS)
        except Exception:
            j = _get_official("https://fund.szse.cn/api/report/ShowReport/data", {
                "SHOWTYPE": "JSON", "CATALOGID": "scsj_fund_jjgm", "jjlb": "ETF",
                "txtDm": code, "txtStart": start, "txtEnd": end,
                "TABKEY": "tab1", "PAGENO": pn, "random": 0.7,
            }, SZSE_HEADERS)
        page = (j or [{}])[0]
        meta = page.get("metadata") or {}
        for x in page.get("data") or []:
            out[x["size_date"]] = float(
                str(x["current_size"]).replace(",", "")) * 1e4
        if pn >= int(meta.get("pagecount") or 1):
            break
        pn += 1
    return out


def secid(m, code):
    return f"{m}.{code}"


def snapshot(secids):
    """批量快照。返回 {secid: {code,name,price,pct,amount(元),preclose}}
    注意：ulist/clist 的 f84 字段口径与 stock/get 不一致（已实测），份额用 fund_shares()。
    东财失败时依次回落腾讯（含 shares）、新浪 hq（无 shares）。"""
    out = {}
    try:
        # ulist 批量接口，一次最多 ~100 个
        for i in range(0, len(secids), 80):
            chunk = secids[i:i + 80]
            j = _get(f"{PUSH2}/ulist.np/get", {
                "secids": ",".join(chunk), "fltt": 2, "invt": 2,
                "fields": "f12,f13,f14,f2,f3,f6,f18,f124",
            })
            for x in ((j.get("data") or {}).get("diff") or []):
                ts = x.get("f124")
                out[f"{x['f13']}.{x['f12']}"] = {
                    "code": x["f12"], "name": x.get("f14"),
                    "price": x.get("f2"), "pct": x.get("f3"),
                    "amount": x.get("f6"), "preclose": x.get("f18"),
                    # f124 = 行情更新时间戳，用于补判「今天是否交易日」
                    "date": time.strftime("%Y-%m-%d", time.gmtime(ts + 8 * 3600)) if ts else None,
                }
        if out:
            return out
    except Exception:
        pass
    try:
        out = tencent_quotes(secids)
        if out:
            return out
    except Exception:
        pass
    return _sina_snapshot(secids)


def fund_shares(secid_):
    """单标的总份额（份）：stock/get 的 f84，已用「份额×价格=总市值」校准。
    东财失败时回落腾讯快照份额字段（同口径，腾讯侧已自校准）。"""
    try:
        j = _get(f"{PUSH2}/stock/get", {"secid": secid_, "fields": "f57,f58,f84"})
        v = (j.get("data") or {}).get("f84")
        if v:
            return v
    except Exception:
        pass
    try:
        return (tencent_quotes([secid_]).get(secid_) or {}).get("shares")
    except Exception:
        return None


def _get_text(url, referer="https://fund.eastmoney.com/", encoding=None):
    """双通道文本抓取（pingzhongdata / 新浪 jsonp / 腾讯 qt 等非 JSON 接口用）。
    encoding 显式指定字符集（如腾讯 GBK），否则按响应猜测。"""
    headers = {"Referer": referer, "User-Agent": "Mozilla/5.0"}
    try:
        r = requests.get(url, headers=headers, timeout=15)
        r.raise_for_status()
        if encoding:
            return r.content.decode(encoding, errors="replace")
        r.encoding = r.apparent_encoding or "utf-8"
        return r.text
    except requests.exceptions.ConnectionError:
        r = subprocess.run(
            ["curl", "-s", "--max-time", "15", "-H", f"Referer: {referer}",
             "-H", "User-Agent: Mozilla/5.0", url],
            capture_output=True, timeout=20)
        if r.returncode != 0 or not r.stdout:
            raise RuntimeError(f"curl 失败 rc={r.returncode}")
        return r.stdout.decode(encoding or "gbk", errors="replace")


# ---------- 腾讯备用通道（东财指纹封锁时兜底，2026-11-17 加入） ----------
TENCENT_QT = "https://qt.gtimg.cn/q="


def _tencent_sym(secid_):
    m, code = secid_.split(".")
    return ("sh" if m == "1" else "sz") + code


def tencent_quotes(secids):
    """腾讯快照（qt.gtimg.cn，GBK 文本）。返回 {secid: {code,name,price,
    preclose,pct,amount(元),volume(手),shares(份),date}}。
    份额字段（第 73 位）无官方文档，已实测与东财 f84 同口径，
    解析时用「份额×价格≈总市值」自校准，口径漂移时弃用份额字段。"""
    out = {}
    for i in range(0, len(secids), 49):
        syms = ",".join(_tencent_sym(s) for s in secids[i:i + 49])
        txt = _get_text(f"{TENCENT_QT}{syms}",
                        referer="https://gu.qq.com/", encoding="gbk")
        for line in txt.split(";"):
            m = re.match(r'\s*v_((?:sh|sz)\w+)="([^"]*)"', line.strip())
            if not m or not m.group(2):
                continue
            sym, q = m.group(1), _parse_tencent(m.group(2))
            if q:
                out[("1." if sym.startswith("sh") else "0.") + sym[2:]] = q
    return out


def _parse_tencent(body):
    f = body.split("~")
    if len(f) < 73 or not f[3]:
        return None
    try:
        price = float(f[3])
        preclose = float(f[4]) if f[4] else None
        comp = f[35].split("/")
        if len(comp) == 3 and comp[2]:
            amount = float(comp[2])          # 价格/成交量/成交额(元) 复合字段
        elif f[37]:
            amount = float(f[37]) * 1e4      # 成交额（万）→ 元
        else:
            amount = None
        volume = float(f[36]) if f[36] else None   # 手
        shares = float(f[72]) if f[72] else None
        mcap = float(f[44]) if f[44] else None     # 总市值（亿）
        if shares and mcap and price \
                and abs(shares * price / (mcap * 1e8) - 1) > 0.03:
            shares = None
    except (ValueError, IndexError):
        return None
    t = f[30] if len(f) > 30 else ""
    return {
        "code": f[2], "name": f[1], "price": price, "preclose": preclose,
        "pct": round((price / preclose - 1) * 100, 2) if preclose else None,
        "amount": amount, "volume": volume, "shares": shares,
        "date": f"{t[:4]}-{t[4:6]}-{t[6:8]}" if len(t) >= 8 else None,
    }


# ---------- 新浪备用通道（东财指纹封锁时兜底，2026-11-16 加入） ----------
SINA_KLINE = ("https://quotes.sina.cn/cn/api/jsonp_v2.php/x/"
              "CN_MarketDataService.getKLineData")


def _sina_sym(secid_):
    m, code = secid_.split(".")
    return ("sh" if m == "1" else "sz") + code


def _sina_kline(secid_, scale, datalen):
    """新浪 K 线。返回 [{day, close, volume(股), amount(元)}]，时间升序。"""
    url = (f"{SINA_KLINE}?symbol={_sina_sym(secid_)}&scale={scale}"
           f"&ma=no&datalen={datalen}")
    txt = _get_text(url, referer="https://finance.sina.com.cn")
    i, j = txt.find("("), txt.rfind(")")
    if i < 0 or j <= i:
        raise RuntimeError("新浪返回解析失败")
    data = json.loads(txt[i + 1:j])
    # scale=240 的日 K 没有 amount 字段，降级模式下金额留 None（上游恢复后重跑会补回）
    return [{"day": p["day"], "close": float(p["close"]),
             "volume": float(p["volume"]),
             "amount": float(p["amount"]) if p.get("amount") else None}
            for p in data]


def _sina_snapshot(secids):
    """新浪 hq 快照兜底。返回与 snapshot() 相同的 dict 结构（无 shares）。"""
    syms = ",".join(_sina_sym(s) for s in secids)
    txt = _get_text(f"https://hq.sinajs.cn/list={syms}",
                    referer="https://finance.sina.com.cn")
    out = {}
    for line in txt.splitlines():
        m = re.match(r'var hq_str_((?:sh|sz)\w+)="([^"]*)"', line.strip())
        if not m or not m.group(2):
            continue
        sym, body = m.group(1), m.group(2)
        f = body.split(",")
        if len(f) < 32:
            continue
        code = sym[2:]
        market = "1" if sym.startswith("sh") else "0"
        price, preclose = float(f[3]), float(f[2])
        out[f"{market}.{code}"] = {
            "code": code, "name": f[0],
            "price": price, "preclose": preclose,
            "pct": round((price / preclose - 1) * 100, 2) if preclose else None,
            "amount": float(f[9]),  # 元
            "date": f[30],          # 快照所属交易日 YYYY-MM-DD
        }
    return out


def fund_nav_history(code):
    """ETF 单位净值全历史：fund.eastmoney.com/pingzhongdata/{code}.js 的
    Data_netWorthTrend。返回 {date: nav}（date 为北京时间日历日）。"""
    txt = _get_text(f"https://fund.eastmoney.com/pingzhongdata/{code}.js")
    key = "Data_netWorthTrend"
    i = txt.find(key)
    if i < 0:
        raise RuntimeError(f"{code} 无净值数据")
    start = txt.find("[", i)
    depth = 0
    for j in range(start, len(txt)):
        ch = txt[j]
        if ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
            if depth == 0:
                arr = json.loads(txt[start:j + 1])
                break
    else:
        raise RuntimeError(f"{code} 净值数组解析失败")
    out = {}
    for p in arr:
        d = time.strftime("%Y-%m-%d", time.gmtime(p["x"] / 1000 + 8 * 3600))
        out[d] = p["y"]
    return out


def minute_trends(secid_, ndays=1):
    """分钟走势。返回 [{day:'YYYY-MM-DD HH:MM', close, volume(手), amount(元)}]
    东财口径已校准：f56=成交量(手)，f57=成交额(元)（全日求和与快照 f6 一致）。
    东财失败时回落新浪（datalen 上限约 1023 根 ≈ 4 个交易日；新浪 volume 单位是股，
    这里统一换算成手）。"""
    try:
        j = _get(f"{PUSH2HIS}/stock/trends2/get", {
            "secid": secid_, "iscr": 0, "ndays": ndays,
            "fields1": "f1,f2,f3,f4,f5", "fields2": "f51,f53,f56,f57",
        })
        data = j.get("data") or {}
        rows = []
        for t in data.get("trends") or []:
            p = t.split(",")
            rows.append({"day": p[0], "close": float(p[1]),
                         "volume": float(p[2]), "amount": float(p[3])})
        if rows:
            return rows
    except Exception:
        pass
    rows = _sina_kline(secid_, scale=1, datalen=1023)
    if ndays == 1 and rows:
        last_day = rows[-1]["day"][:10]
        rows = [r for r in rows if r["day"][:10] == last_day]
    return [{"day": r["day"], "close": r["close"],
             "volume": r["volume"] / 100.0, "amount": r["amount"] or 0.0}
            for r in rows]


def daily_kline(secid_, beg, end, klt=101):
    """日 K。返回 [{date, open, close, high, low, volume(手), amount(元)}]
    东财失败时回落新浪 scale=240（新浪 volume 为股，换算成手）。"""
    try:
        j = _get(f"{PUSH2HIS}/stock/kline/get", {
            "secid": secid_, "klt": klt, "fqt": 1, "beg": beg, "end": end,
            "fields1": "f1,f2,f3", "fields2": "f51,f52,f53,f54,f55,f56,f57",
        })
        data = j.get("data") or {}
        rows = []
        for k in data.get("klines") or []:
            p = k.split(",")
            rows.append({
                "date": p[0], "open": float(p[1]), "close": float(p[2]),
                "high": float(p[3]), "low": float(p[4]),
                "volume": float(p[5]), "amount": float(p[6]),
            })
        if rows:
            return rows
    except Exception:
        pass
    import datetime as _dt
    n = max(10, (_dt.date.today() - _dt.date(
        int(beg[:4]), int(beg[4:6]), int(beg[6:]))).days + 10)
    rows = _sina_kline(secid_, scale=240, datalen=min(n, 1023))
    return [{
        "date": r["day"][:10], "open": r["close"], "close": r["close"],
        "high": r["close"], "low": r["close"],
        "volume": r["volume"] / 100.0, "amount": r["amount"],
    } for r in rows if beg <= r["day"][:10].replace("-", "") <= end]


def all_etf_spot():
    """全市场 ETF 快照（clist，b:MK0021/22/23/24 覆盖沪深 ETF）。
    注意：pz 上限实际是 100（传 500 也只返回 100 行），按 100 分页。"""
    out = []
    pn = 1
    while True:
        j = _get(f"{PUSH2}/clist/get", {
            "pn": pn, "pz": 100, "po": 1, "np": 1, "fltt": 2, "invt": 2,
            "fid": "f3", "fs": "b:MK0021,b:MK0022,b:MK0023,b:MK0024",
            "fields": "f12,f13,f14,f2,f3,f5,f6",
        })
        data = j.get("data") or {}
        diff = data.get("diff") or []
        if isinstance(diff, dict):
            diff = list(diff.values())
        out.extend(diff)
        total = data.get("total") or 0
        if pn * 100 >= total or not diff:
            break
        pn += 1
    return out
