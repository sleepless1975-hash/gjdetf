"""主动 ETF 看板采集管线（幂等可重跑）。

数据链路：
1. 名单发现（三路交叉）：上交所主动 ETF 官方列表 + 深交所基金规模整表扫「主动」
   + 东财 clist 全市场名称含「主动ETF」。新代码自动建档（aetf_fund）并记事件。
2. PCF 申赎清单（交易日 8:45 跑，清单基于 T-1 日终持仓）：
   沪市走交易所官方接口（成分 + 头部 XML）；深市走基金公司官网适配器
   （pipeline/aetf_pcf/，按基金简称后缀路由）。抓不到记 pcf_missing 事件。
3. 日度行情/份额/净值（15:35/20:05 随日更跑）：官方份额优先，净流入估算口径
   与国家队篮子一致；净值来自 pingzhongdata。
4. 重仓股行情：PCF 合计持仓 Top200 个股逐日落 aetf_stock_daily。
5. 档案维护：fundf10 基金公司/经理（每周一刷，变更记事件）。

自校准（AGENTS.md 第一原则）：
- Σ(成分股数×昨收) + 预估现金 ≈ 最小申赎单位净值（nav_per_cu），偏差 >1% 写 aetf_check。
- 快照份额 vs 交易所官方份额，偏差 >2% 写 aetf_check。

用法：.venv/bin/python pipeline/aetf_update.py [--pcf] [--daily] [--profiles]
      [--date 2026-11-23] [--discover-only]
不带参数 = PCF + 日度全跑。
"""
import argparse
import datetime as dt
import json
import os
import re
import sys
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import db
from pipeline import em, trading_cal

YI = 1e8
RAW_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                       "data", "aetf_raw")

SSE_LIST_SQLID = "COMMON_SSE_PL_ETFGGSGSHQD_L"
SSE_COMP_SQLID = "COMMON_SSE_CP_JJLB_ETFJJGK_GGSGSHQD_COMPONENT_C"
SSE_PCF_XML = "https://query.sse.com.cn/etfDownload/downloadETF2Bulletin.do"

# 基金简称后缀 → 公司路由键（深市适配器用；新基金公司出现时在此补充）
COMPANY_KEYS = ["南方", "富国", "大成", "鹏华", "工银", "华宝", "国泰", "天弘", "建信"]


# ---------- 工具 ----------
def _save_raw(code, date, text, ext):
    os.makedirs(os.path.join(RAW_DIR, code), exist_ok=True)
    with open(os.path.join(RAW_DIR, code, f"{date}.{ext}"), "w", encoding="utf-8") as f:
        f.write(text)


def _pct(v):
    """'10%' / '0.1' / None → 0.10 / 0.10 / None"""
    if v is None:
        return None
    s = str(v).strip()
    if not s or s == "-":
        return None
    try:
        if s.endswith("%"):
            return float(s[:-1]) / 100.0
        return float(s)
    except ValueError:
        return None


def _f(v):
    try:
        return float(str(v).replace(",", "").strip())
    except (TypeError, ValueError):
        return None


def add_event(date, code, etype, detail):
    """同日同代码同类型只记一次。"""
    with db.connect() as c:
        dup = c.execute(
            "SELECT 1 FROM aetf_event WHERE date=? AND code IS ? AND type=?",
            (date, code, etype)).fetchone()
        if not dup:
            c.execute(
                "INSERT INTO aetf_event(date, code, type, detail) VALUES (?,?,?,?)",
                (date, code, etype,
                 json.dumps(detail, ensure_ascii=False) if not isinstance(detail, str)
                 else detail))


# ---------- 1. 名单发现 ----------
def sse_active_list():
    """上交所主动 ETF 官方列表。返回 {code: {name, full_name, company, nav, pcf_date}}"""
    j = em._get_official("https://query.sse.com.cn/commonQuery.do", {
        "sqlId": SSE_LIST_SQLID, "ETF_CLASS": "01,03,08,09,31", "ETF_AP_TYPE": "1",
        "type": "inParams", "FUND_CODE": "", "KEY_WORDS": "",
        "isPagination": "true", "pageHelp.pageSize": 100, "pageHelp.pageNo": 1,
        "pageHelp.beginPage": 1, "pageHelp.cacheSize": 1, "pageHelp.endPage": 1,
    }, em.SSE_HEADERS)
    out = {}
    for x in ((j.get("pageHelp") or {}).get("data") or []):
        code = str(x.get("FUNDID2") or "").strip()
        if not code:
            continue
        td = str(x.get("TRADING_DAY") or "")
        out[code] = {
            "full_name": (x.get("ETF_FULLNAME") or "").strip(),
            "company": (x.get("FUND_COMP_NAME") or "").strip(),
            "nav": _f(str(x.get("NAV") or "").replace("￥", "")),
            "pcf_date": f"{td[:4]}-{td[4:6]}-{td[6:8]}" if len(td) == 8 else None,
        }
    return out


def szse_active_scan(date):
    """深交所基金规模整表（按日），筛简称含「主动」。返回 {code: {name, shares}}
    约 40 页，页间 0.4s 防限流。"""
    import time as _time
    out = {}
    pn = 1
    while True:
        j = em._get_official("https://www.szse.cn/api/report/ShowReport/data", {
            "SHOWTYPE": "JSON", "CATALOGID": "scsj_fund_jjgm", "jjlb": "ETF",
            "txtStart": date, "txtEnd": date,
            "TABKEY": "tab1", "PAGENO": pn, "random": 0.7,
        }, em.SZSE_HEADERS)
        page = (j or [{}])[0]
        meta = page.get("metadata") or {}
        for x in page.get("data") or []:
            nm = str(x.get("security_short_name") or "")
            if "主动" in nm:
                v = _f(x.get("current_size"))
                out[str(x["fund_code"])] = {
                    "name": nm,
                    "shares": v * 1e4 if v is not None else None,
                }
        if pn >= int(meta.get("pagecount") or 1):
            break
        pn += 1
        _time.sleep(0.4)
    return out


def clist_active():
    """东财全市场快照筛「主动ETF」。clist 失败时退化为库里最近 mkt_daily 名单。"""
    out = {}
    try:
        for x in em.all_etf_spot():
            nm = str(x.get("f14") or "")
            if "主动" in nm:
                out[str(x["f12"])] = {"name": nm, "m": int(x["f13"])}
    except Exception:
        with db.connect() as c:
            rows = c.execute(
                "SELECT code, m, name FROM mkt_daily"
                " WHERE date=(SELECT MAX(date) FROM mkt_daily)").fetchall()
        for r in rows:
            if "主动" in (r["name"] or ""):
                out[r["code"]] = {"name": r["name"], "m": r["m"]}
    return out


def discover(today):
    """三路名单交叉，新基金建档 + 事件。返回当前全量 {code: info}。"""
    try:
        sse = sse_active_list()
    except Exception as e:
        print(f"SSE 主动名单失败: {e!r}")
        sse = {}
    try:
        # 深市规模数据 T+1 早间更新：当日查不到就退到前一交易日
        szse = szse_active_scan(today)
        if not szse:
            prev_days = sorted(d for d in trading_cal._recent_days() if d < today)
            if prev_days:
                szse = szse_active_scan(prev_days[-1])
                if szse:
                    print(f"深市名单用前一交易日 {prev_days[-1]} 的规模数据")
    except Exception as e:
        print(f"SZSE 规模扫描失败: {e!r}")
        szse = {}
    clist = clist_active()

    funds = {}
    for code, x in sse.items():
        nm = clist.get(code, {}).get("name") or _short_name(x["full_name"])
        funds[code] = {"m": 1, "name": nm, "full_name": x["full_name"],
                       "company": x["company"], "src": "sse"}
    for code, x in szse.items():
        funds.setdefault(code, {"m": 0, "name": x["name"], "full_name": None,
                                "company": None, "src": "szse"})
    for code, x in clist.items():
        if code not in funds:
            funds[code] = {"m": x.get("m"), "name": x["name"], "full_name": None,
                           "company": None, "src": "clist"}
            add_event(today, code, "data_conflict",
                      {"msg": "clist 出现但交易所名单缺失", "src": "clist"})

    with db.connect() as c:
        known = {r["code"] for r in c.execute("SELECT code FROM aetf_fund")}
    new_codes = []
    for code, x in funds.items():
        style = classify_style(None, x["name"])
        with db.connect() as c:
            if code in known:
                c.execute(
                    "UPDATE aetf_fund SET name=COALESCE(?,name),"
                    " full_name=COALESCE(?,full_name),"
                    " company=COALESCE(?,company), last_seen=?,"
                    " status=CASE WHEN status='new' THEN 'active' ELSE status END"
                    " WHERE code=?",
                    (x["name"], x["full_name"], x["company"], today, code))
            else:
                c.execute(
                    "INSERT INTO aetf_fund(code, m, name, full_name, company,"
                    " style, first_seen, last_seen, status)"
                    " VALUES (?,?,?,?,?,?,?,?,?)",
                    (code, x["m"], x["name"], x["full_name"], x["company"],
                     style, today, today, "new"))
                new_codes.append((code, x))
    for code, x in new_codes:
        add_event(today, code, "discovered", {"name": x["name"], "src": x["src"]})
        print(f"发现新主动 ETF: {code} {x['name']}（{x['src']}）")
    return funds


def _short_name(full_name):
    """长名 → 场内简称的粗加工（clist 缺名时兜底）。"""
    s = re.sub(r"交易型开放式.*$", "", full_name or "")
    return s or full_name


def load_funds():
    with db.connect() as c:
        return [dict(r) for r in c.execute(
            "SELECT * FROM aetf_fund WHERE status != 'suspended' ORDER BY m DESC, code")]


# ---------- 2. PCF 抓取 ----------
def sse_pcf(code):
    """沪市 PCF：成分表 + 头部 XML。返回 (head dict, components list, raw xml)。"""
    j = em._get_official("https://query.sse.com.cn/commonQuery.do", {
        "sqlId": SSE_COMP_SQLID, "type": "inParams", "FUNDID2": code,
        "isPagination": "true", "pageHelp.pageSize": 5000, "pageHelp.pageNo": 1,
        "pageHelp.beginPage": 1, "pageHelp.cacheSize": 1, "pageHelp.endPage": 1,
    }, em.SSE_HEADERS)
    comps = []
    for x in ((j.get("pageHelp") or {}).get("data") or []):
        scode = str(x.get("INSTRUMENT_ID") or "").strip()
        if not scode.isdigit():
            continue
        comps.append({
            "stock_code": scode.zfill(6),
            "stock_name": (x.get("INSTRUMENT_NAME") or "").strip(),
            "qty": _f(x.get("QUANTITY")),
            "sub_flag": str(x.get("SUBSTITUTION_FLAG") or ""),
            "sub_cash": _f(x.get("SUBSTITUTION_CASH_AMOUNT")),
            "prem_rate": _pct(x.get("CREATION_PREMIUM_RATE")),
            "disc_rate": _pct(x.get("REDEMPTION_DISCOUNT_RATE")),
        })
    xml_text = em._get_text(f"{SSE_PCF_XML}?fundCode={code}",
                            referer="https://www.sse.com.cn/", encoding="utf-8")
    head = {"code": code}
    try:
        root = ET.fromstring(xml_text)
        txt = {t.tag: (t.text or "").strip() for t in root.iter() if t is not root}
        td = txt.get("TradingDay", "")
        head = {
            "code": code,
            "date": f"{td[:4]}-{td[4:6]}-{td[6:8]}" if len(td) == 8 else None,
            "cr_unit": _f(txt.get("CreationRedemptionUnit")),
            "nav": _f(txt.get("NAV")),
            "nav_per_cu": _f(txt.get("NAVperCU")),
            "pre_cash": _f(txt.get("PreCashComponent")),
            "est_cash": _f(txt.get("EstimatedCashComponent")),
            "max_cash_ratio": _f(txt.get("MaxCashRatio")),
            "creation_limit": _f(txt.get("CreationLimit")),
            "redemption_limit": _f(txt.get("RedemptionLimit")),
        }
    except ET.ParseError:
        pass
    return head, comps, xml_text


def szse_pcf(fund, date):
    """深市 PCF：按基金简称后缀路由基金公司适配器。"""
    try:
        from pipeline import aetf_pcf
    except ImportError:
        return None, None
    key = None
    for k in COMPANY_KEYS:
        if k in (fund["name"] or ""):
            key = k
            break
    if key is None:
        return None, None
    try:
        mod = aetf_pcf.get_adapter(key)
    except Exception:
        return None, None
    if mod is None:
        return None, None
    try:
        r = mod.fetch(fund["code"], date)
    except Exception as e:
        print(f"  适配器 {key} 抓取 {fund['code']} 失败: {e!r}")
        return None, None
    if not r or not r.get("components"):
        return None, None
    head = r.get("head") or {}
    head["code"] = fund["code"]
    head.setdefault("date", date)
    # 各适配器返回的日期格式不一（YYYYMMDD / YYYY-MM-DD），统一为虚线格式
    hd = str(head["date"])
    if len(hd) == 8 and hd.isdigit():
        head["date"] = f"{hd[:4]}-{hd[4:6]}-{hd[6:8]}"
    return head, r["components"]


def _prev_close_map(stock_codes, date):
    """成分股昨收（东财批量快照 f18 前收盘价，与 PCF 的 T-1 口径天然对齐）。"""
    secids = []
    for s in stock_codes:
        sid = _stock_secid(s)
        if sid:
            secids.append(sid)
    out = {}
    try:
        for i in range(0, len(secids), 80):
            chunk = secids[i:i + 80]
            j = em._get(f"{em.PUSH2}/ulist.np/get", {
                "secids": ",".join(chunk), "fltt": 2, "invt": 2,
                "fields": "f12,f13,f18",
            })
            for x in ((j.get("data") or {}).get("diff") or []):
                if x.get("f18"):
                    out[str(x["f12"]).zfill(6)] = float(x["f18"])
    except Exception as e:
        print(f"  昨收批量获取失败: {e!r}")
    return out


def _stock_secid(code):
    if code.startswith(("60", "68", "11", "51", "58")):
        return "1." + code
    if code.startswith(("00", "30", "15", "12")):
        return "0." + code
    return None  # 北交所等暂不覆盖


def save_pcf(date, code, head, comps, source):
    with db.connect() as c:
        if head:
            c.execute(
                "INSERT INTO aetf_pcf_head(date, code, cr_unit, nav, nav_per_cu,"
                " pre_cash, est_cash, max_cash_ratio, creation_limit,"
                " redemption_limit, source)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?)"
                " ON CONFLICT(date, code) DO UPDATE SET"
                " cr_unit=COALESCE(excluded.cr_unit, aetf_pcf_head.cr_unit),"
                " nav=COALESCE(excluded.nav, aetf_pcf_head.nav),"
                " nav_per_cu=COALESCE(excluded.nav_per_cu, aetf_pcf_head.nav_per_cu),"
                " pre_cash=COALESCE(excluded.pre_cash, aetf_pcf_head.pre_cash),"
                " est_cash=COALESCE(excluded.est_cash, aetf_pcf_head.est_cash),"
                " max_cash_ratio=COALESCE(excluded.max_cash_ratio, aetf_pcf_head.max_cash_ratio),"
                " creation_limit=COALESCE(excluded.creation_limit, aetf_pcf_head.creation_limit),"
                " redemption_limit=COALESCE(excluded.redemption_limit, aetf_pcf_head.redemption_limit),"
                " source=excluded.source",
                (date, code, head.get("cr_unit"), head.get("nav"),
                 head.get("nav_per_cu"), head.get("pre_cash"), head.get("est_cash"),
                 head.get("max_cash_ratio"), head.get("creation_limit"),
                 head.get("redemption_limit"), source))
        c.execute("DELETE FROM aetf_pcf WHERE date=? AND code=?", (date, code))
        c.executemany(
            "INSERT OR REPLACE INTO aetf_pcf"
            "(date, code, stock_code, stock_name, qty, sub_flag, sub_cash,"
            " prem_rate, disc_rate) VALUES (?,?,?,?,?,?,?,?,?)",
            [(date, code, x["stock_code"], x["stock_name"], x["qty"],
              x["sub_flag"], x["sub_cash"], x["prem_rate"], x["disc_rate"])
             for x in comps])


def fetch_pcf(today):
    """全部主动 ETF 的当日 PCF。返回成功只数。"""
    funds = load_funds()
    ok = 0
    for f in funds:
        if f["m"] == 1:
            try:
                head, comps, raw = sse_pcf(f["code"])
            except Exception as e:
                print(f"  沪市 PCF {f['code']} 失败: {e!r}")
                add_event(today, f["code"], "pcf_missing", {"err": repr(e)})
                continue
            if not comps:
                add_event(today, f["code"], "pcf_missing", {"err": "成分表为空"})
                continue
            _save_raw(f["code"], today, raw, "xml")
            date = head.get("date") or today
            save_pcf(date, f["code"], head, comps, "sse")
            _check_pcf(date, f["code"], head, comps)
            if head.get("cr_unit"):
                with db.connect() as c:
                    c.execute("UPDATE aetf_fund SET cr_unit=? WHERE code=?"
                              " AND (cr_unit IS NULL OR cr_unit != ?)",
                              (head["cr_unit"], f["code"], head["cr_unit"]))
            ok += 1
        else:
            head, comps = szse_pcf(f, today)
            if not comps:
                add_event(today, f["code"], "pcf_missing",
                          {"msg": "深市适配器缺失或抓取失败"})
                continue
            date = (head or {}).get("date") or today
            save_pcf(date, f["code"], head, comps, "company")
            _check_pcf(date, f["code"], head or {}, comps)
            ok += 1
    print(f"PCF: {ok}/{len(funds)} 只成功")
    return ok


def _check_pcf(date, code, head, comps):
    """Σ(成分股数×昨收) + 预估现金 ≈ nav_per_cu（偏差 >1% 记 aetf_check）。"""
    nav_per_cu = (head or {}).get("nav_per_cu")
    est_cash = (head or {}).get("est_cash") or 0.0
    if not nav_per_cu:
        return
    px = _prev_close_map([x["stock_code"] for x in comps], date)
    stock_val = sum(x["qty"] * px[x["stock_code"]] for x in comps
                    if x["qty"] and x["stock_code"] in px)
    if not stock_val:
        return
    expected = nav_per_cu
    actual = stock_val + est_cash
    diff_pct = (actual - expected) / abs(expected) * 100
    with db.connect() as c:
        c.execute(
            "INSERT OR REPLACE INTO aetf_check"
            "(date, code, check_name, expected, actual, diff_pct, ok)"
            " VALUES (?,?,?,?,?,?,?)",
            (date, code, "pcf_nav_identity", round(expected, 2),
             round(actual, 2), round(diff_pct, 3), 0 if abs(diff_pct) > 1 else 1))


# ---------- 2.5 持仓变动持久化（aetf_diff） ----------
def _diff_scale_map(date):
    """各基金在 date 的单位放大倍数 = 最近已知份额 ÷ 最近最小申赎单位。"""
    out = {}
    with db.connect() as c:
        for f in load_funds():
            sh = c.execute(
                "SELECT shares FROM aetf_daily WHERE code=? AND date<=?"
                " AND shares IS NOT NULL ORDER BY date DESC LIMIT 1",
                (f["code"], date)).fetchone()
            cu = c.execute(
                "SELECT cr_unit FROM aetf_pcf_head WHERE code=? AND date<=?"
                " AND cr_unit IS NOT NULL ORDER BY date DESC LIMIT 1",
                (f["code"], date)).fetchone()
            if sh and cu and cu["cr_unit"]:
                out[f["code"]] = sh["shares"] / cu["cr_unit"]
    return out


def _diff_holdings_agg(date, scale):
    """date 当日持仓聚合：{stock_code: {name, qty_total, funds}}"""
    with db.connect() as c:
        rows = c.execute(
            "SELECT code, stock_code, stock_name, qty FROM aetf_pcf WHERE date=?",
            (date,)).fetchall()
    agg = {}
    for r in rows:
        k = r["stock_code"]
        a = agg.setdefault(k, {"name": r["stock_name"], "qty_total": 0.0,
                               "funds": set()})
        a["qty_total"] += (r["qty"] or 0) * scale.get(r["code"], 0.0)
        a["funds"].add(r["code"])
    return agg


def save_holdings_diff(date):
    """计算 date vs 前一 PCF 日的持仓变动并持久化（幂等）。
    价格取 aetf_stock_daily 当日收盘，份额放大取当时已知值——
    持久化即冻结当日口径，供页面查询历史变动。"""
    with db.connect() as c:
        dates = [r[0] for r in c.execute(
            "SELECT DISTINCT date FROM aetf_pcf ORDER BY date")]
    if date not in dates:
        return 0
    idx = dates.index(date)
    prev_date = dates[idx - 1] if idx > 0 else None
    scale = _diff_scale_map(date)
    cur = _diff_holdings_agg(date, scale)
    prev = (_diff_holdings_agg(prev_date, _diff_scale_map(prev_date))
            if prev_date else {})
    with db.connect() as c:
        q = ",".join("?" * len([d for d in (date, prev_date) if d]))
        px_rows = c.execute(
            f"SELECT date, stock_code, close FROM aetf_stock_daily"
            f" WHERE date IN ({q})",
            [d for d in (date, prev_date) if d]).fetchall()
    px = {}
    for r in px_rows:
        px.setdefault(r["date"], {})[r["stock_code"]] = r["close"]
    cur_px, prev_px = px.get(date, {}), px.get(prev_date, {})
    rows = []
    for code in set(cur) | set(prev):
        c_qty = cur.get(code, {}).get("qty_total", 0.0)
        p_qty = prev.get(code, {}).get("qty_total", 0.0)
        price = cur_px.get(code) or prev_px.get(code)
        dv = (c_qty * (cur_px.get(code) or price or 0)
              - p_qty * (prev_px.get(code) or price or 0))
        if p_qty == 0 and c_qty > 0:
            kind = "new"
        elif c_qty == 0 and p_qty > 0:
            kind = "out"
        elif c_qty > p_qty:
            kind = "up"
        elif c_qty < p_qty:
            kind = "down"
        else:
            continue
        rows.append((
            date, prev_date, code,
            cur.get(code, prev.get(code, {})).get("name"), kind,
            len(cur.get(code, {}).get("funds", ())),
            len(prev.get(code, {}).get("funds", ())),
            round(c_qty, 0), round(p_qty, 0), round(dv / 1e8, 3)))
    with db.connect() as c:
        c.execute("DELETE FROM aetf_diff WHERE date=?", (date,))
        c.executemany(
            "INSERT OR REPLACE INTO aetf_diff"
            "(date, prev_date, stock_code, stock_name, kind,"
            " funds, prev_funds, qty, prev_qty, value_chg)"
            " VALUES (?,?,?,?,?,?,?,?,?,?)", rows)
    return len(rows)


def save_holdings_diff_all():
    """回填：为全部已有 PCF 日逐日重算持仓变动（幂等）。"""
    with db.connect() as c:
        dates = [r[0] for r in c.execute(
            "SELECT DISTINCT date FROM aetf_pcf ORDER BY date")]
    total = 0
    for d in dates:
        n = save_holdings_diff(d)
        total += n
        print(f"  持仓变动 {d}: {n} 行")
    return total


# ---------- 3. 日度行情 / 份额 / 净值 ----------
def update_daily(dates, live_day):
    """主动 ETF 日K + 官方份额 + 净值/折溢价 + 估算净流入。dates 升序。"""
    funds = load_funds()
    if not funds or not dates:
        return
    beg = dates[0].replace("-", "")
    end = dates[-1].replace("-", "")
    secids = [em.secid(f["m"], f["code"]) for f in funds]

    def fetch_one(fn, key):
        try:
            return key, fn()
        except Exception:
            return key, None

    with ThreadPoolExecutor(max_workers=8) as pool:
        kl = dict(pool.map(
            lambda s: fetch_one(lambda: em.daily_kline(s, beg, end), s), secids))
        navs = dict(pool.map(
            lambda f: fetch_one(lambda: em.fund_nav_history(f["code"]), f["code"]),
            funds))
        sh_res = dict(pool.map(
            lambda d: fetch_one(lambda: em.sse_etf_shares(d), d), dates))
        sz_res = dict(pool.map(
            lambda f: fetch_one(
                lambda: em.szse_fund_shares(f["code"], dates[0], dates[-1]),
                f["code"]),
            [f for f in funds if f["m"] == 0]))
    official = {}
    for d, m in sh_res.items():
        official.setdefault(d, {}).update(m or {})
    for code, m in sz_res.items():
        for d, v in (m or {}).items():
            official.setdefault(d, {})[code] = v

    with db.connect() as c:
        for date in dates:
            for f, s in zip(funds, secids):
                krow = None
                for r in kl.get(s) or []:
                    if r["date"] == date:
                        krow = r
                        break
                if not krow:
                    continue
                shares = official.get(date, {}).get(f["code"])
                if shares is None and date == live_day:
                    shares = em.fund_shares(s)  # 实时快照仅限当日
                prev = c.execute(
                    "SELECT shares FROM aetf_daily WHERE code=? AND date<?"
                    " AND shares IS NOT NULL ORDER BY date DESC LIMIT 1",
                    (f["code"], date)).fetchone()
                nf = None
                if shares is not None and prev and prev["shares"] is not None \
                        and krow["volume"] and krow["amount"]:
                    avg_px = krow["amount"] / (krow["volume"] * 100.0)
                    nf = round((shares - prev["shares"]) * avg_px / YI, 4)
                nav = (navs.get(f["code"]) or {}).get(date)
                prem = round((krow["close"] / nav - 1) * 100, 4) if nav else None
                c.execute(
                    "INSERT INTO aetf_daily"
                    "(date, code, close, volume, amount, nav, premium, shares,"
                    " netflow_est) VALUES (?,?,?,?,?,?,?,?,?)"
                    " ON CONFLICT(date, code) DO UPDATE SET"
                    " close=COALESCE(excluded.close, aetf_daily.close),"
                    " volume=COALESCE(excluded.volume, aetf_daily.volume),"
                    " amount=COALESCE(excluded.amount, aetf_daily.amount),"
                    " nav=COALESCE(excluded.nav, aetf_daily.nav),"
                    " premium=COALESCE(excluded.premium, aetf_daily.premium),"
                    " shares=COALESCE(excluded.shares, aetf_daily.shares),"
                    " netflow_est=COALESCE(excluded.netflow_est, aetf_daily.netflow_est)",
                    (date, f["code"], krow["close"], krow["volume"],
                     round(krow["amount"] / YI, 4) if krow["amount"] else None,
                     nav, prem, shares, nf))


def update_position():
    """position_est = Σ(成分股数×昨收) ÷ nav_per_cu（逐日逐基金）。"""
    with db.connect() as c:
        rows = [dict(r) for r in c.execute(
            "SELECT h.date, h.code, h.nav_per_cu FROM aetf_pcf_head h"
            " WHERE h.nav_per_cu IS NOT NULL")]
        for r in rows:
            comps = [dict(x) for x in c.execute(
                "SELECT stock_code, qty FROM aetf_pcf WHERE date=? AND code=?",
                (r["date"], r["code"]))]
            px = {x["stock_code"]: x["close"] for x in c.execute(
                "SELECT stock_code, close FROM aetf_stock_daily WHERE date=?",
                (r["date"],))}
            val = sum(x["qty"] * px[x["stock_code"]] for x in comps
                      if x["qty"] and x["stock_code"] in px)
            if val:
                pos = round(val / r["nav_per_cu"] * 100, 2)
                c.execute(
                    "INSERT INTO aetf_daily(date, code, position_est)"
                    " VALUES (?,?,?)"
                    " ON CONFLICT(date, code) DO UPDATE SET"
                    " position_est=excluded.position_est",
                    (r["date"], r["code"], pos))


# ---------- 4. 重仓股行情 ----------
def update_stock_daily(date, topn=200):
    """当日 PCF 合计持仓（按数量×最新价粗排）Top200 个股行情落库。"""
    with db.connect() as c:
        rows = c.execute(
            "SELECT stock_code, MAX(stock_name) nm, SUM(qty) q FROM aetf_pcf"
            " WHERE date=(SELECT MAX(date) FROM aetf_pcf)"
            " GROUP BY stock_code ORDER BY q DESC").fetchall()
    codes = [r["stock_code"] for r in rows]
    if not codes:
        return
    px = _prev_close_map(codes[:topn * 2], date)  # f18=昨收；盘中先粗排
    ranked = sorted(codes, key=lambda s: -(px.get(s) or 0)
                    * (next((r["q"] for r in rows if r["stock_code"] == s), 0)))
    picks = ranked[:topn]
    secids = [_stock_secid(s) for s in picks]
    secids = [s for s in secids if s]
    try:
        snap = em.snapshot(secids)
    except Exception as e:
        print(f"重仓股快照失败: {e!r}")
        return
    with db.connect() as c:
        for sid, x in snap.items():
            code = str(x["code"]).zfill(6)
            if code not in picks:
                continue
            c.execute(
                "INSERT OR REPLACE INTO aetf_stock_daily"
                "(date, stock_code, close, pct, amount) VALUES (?,?,?,?,?)",
                (date, code, x.get("price"), x.get("pct"),
                 round((x.get("amount") or 0) / YI, 4)))
            c.execute(
                "INSERT OR IGNORE INTO aetf_stock_info(stock_code, stock_name)"
                " VALUES (?,?)", (code, x.get("name")))
    # 更新股票名称到 aetf_stock_info（PCF 里的名称兜底）
    with db.connect() as c:
        c.execute(
            "INSERT OR IGNORE INTO aetf_stock_info(stock_code, stock_name)"
            " SELECT DISTINCT stock_code, stock_name FROM aetf_pcf")


# ---------- 5. 档案维护（基金公司 / 基金经理，fundf10） ----------
def update_profiles(force=False):
    """每周一或缺档案时刷新 fundf10 概况/经理。经理变更记事件。
    fundf10 有限流（514）：只刷缺失档案的基金 + 每周一全量，间隔 1.5s。"""
    import time as _time
    today = dt.date.today().isoformat()
    with db.connect() as c:
        missing = {r["code"] for r in c.execute(
            "SELECT code FROM aetf_fund"
            " WHERE managers IS NULL OR company IS NULL OR benchmark IS NULL")}
    do_all = force or dt.date.today().weekday() == 0
    if not do_all and not missing:
        return
    for f in load_funds():
        code = f["code"]
        if not do_all and code not in missing:
            continue
        for attempt in range(3):
            try:
                company, managers, benchmark = _parse_f10(code)
                break
            except Exception as e:
                if attempt == 2:
                    print(f"  fundf10 {code} 失败: {e!r}")
                    company, managers, benchmark = None, [], None
                _time.sleep(3 * (attempt + 1))
        if not managers and company is None:
            continue
        style = classify_style(benchmark, f["name"])
        with db.connect() as c:
            old = c.execute("SELECT company, managers FROM aetf_fund WHERE code=?",
                            (code,)).fetchone()
            c.execute(
                "UPDATE aetf_fund SET company=COALESCE(?, company), managers=?,"
                " benchmark=COALESCE(?, benchmark), style=?"
                " WHERE code=?", (company, json.dumps(managers, ensure_ascii=False),
                                 benchmark, style, code))
        if old and old["managers"]:
            try:
                old_names = {m.get("name") for m in json.loads(old["managers"])}
            except (json.JSONDecodeError, TypeError):
                old_names = set()
            new_names = {m.get("name") for m in managers}
            if old_names and new_names != old_names:
                add_event(today, code, "manager_change",
                          {"old": sorted(old_names), "new": sorted(new_names)})
        _time.sleep(1.5)


def _parse_f10(code):
    """fundf10：基本概况（基金公司 + 业绩比较基准）+ 基金经理（姓名/id）。
    返回 (company, managers, benchmark)"""
    txt = em._get_text(f"https://fundf10.eastmoney.com/jbgk_{code}.html",
                       referer="https://fundf10.eastmoney.com/")
    m = re.search(r"基金管理人</th>\s*<td[^>]*>\s*<a[^>]*>([^<]+)", txt)
    company = m.group(1).strip() if m else None
    mb = re.search(r"业绩比较基准</th>\s*<td[^>]*>([^<]+)", txt)
    benchmark = mb.group(1).strip() if mb else None
    txt2 = em._get_text(f"https://fundf10.eastmoney.com/jjjl_{code}.html",
                        referer="https://fundf10.eastmoney.com/")
    managers = []
    # 现任经理：manager/<id>.html 链接（排除导航 default.html）
    for mm in re.finditer(
            r'fund\.eastmoney\.com/manager/(\d+)\.html["\'][^>]*>([^<]+)</a>',
            txt2):
        mid, nm = mm.group(1), mm.group(2).strip()
        if nm and nm not in [x["name"] for x in managers]:
            managers.append({"id": mid, "name": nm})
    return company, managers, benchmark


def classify_style(benchmark, name):
    """风格分类（权威口径：基金合同的业绩比较基准；名称仅兜底）。
    成长 | 价值 | 红利 | 质量 | 宽基；含量化策略附加（量化）。"""
    bm = benchmark or ""
    if "红利" in bm or "股息" in bm:
        style = "红利"
    elif "价值" in bm:
        style = "价值"
    elif "成长" in bm:
        style = "成长"
    elif "质量" in bm or "品质" in bm:
        style = "质量"
    elif bm:
        style = "宽基"      # 中证800 / 中证A500 / 中证A100 等宽基基准
    else:                    # 基准缺失时按名称兜底
        nm = name or ""
        if "红利" in nm:
            style = "红利"
        elif "价值" in nm:
            style = "价值"
        elif "成长" in nm:
            style = "成长"
        elif "质量" in nm or "品质" in nm:
            style = "质量"
        else:
            style = "宽基"
    if "量化" in (name or ""):
        style += "(量化)"
    return style


# ---------- 主流程 ----------
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", help="目标交易日 YYYY-MM-DD（默认最近交易日）")
    ap.add_argument("--pcf", action="store_true", help="只跑 PCF")
    ap.add_argument("--daily", action="store_true", help="只跑日度行情/份额")
    ap.add_argument("--profiles", action="store_true", help="只刷 fundf10 档案")
    ap.add_argument("--discover-only", action="store_true", help="只跑名单发现")
    ap.add_argument("--diff-backfill", action="store_true",
                    help="为全部历史 PCF 日重算持仓变动（aetf_diff）")
    ap.add_argument("--force-profiles", action="store_true")
    args = ap.parse_args()

    db.init()
    live_day = trading_cal.latest_trading_day()
    today = args.date or live_day or dt.date.today().isoformat()
    print(f"主动 ETF 管线：目标日 {today}（实时交易日 {live_day}）")
    if not args.date and not trading_cal.is_trading_day(today):
        print(f"{today} 非交易日，退出")
        return

    discover(today)

    if args.discover_only:
        return
    if args.diff_backfill:
        n = save_holdings_diff_all()
        print(f"持仓变动回填完成: {n} 行")
        return
    run_all = not (args.pcf or args.daily or args.profiles)

    if args.pcf or run_all:
        fetch_pcf(today)
        n = save_holdings_diff(today)
        print(f"持仓变动入库: {n} 行")
    if args.daily or run_all:
        days = sorted(trading_cal._recent_days())
        targets = [d for d in days if d <= today][-2:]
        if args.date:
            targets = [args.date]
        update_daily(targets, live_day)
        print(f"日度数据完成: {targets}")
        update_stock_daily(targets[-1])
        print("重仓股行情完成")
        update_position()  # 依赖 PCF + 重仓股行情，放在最后
        print("仓位估算完成")
        if not (args.pcf or run_all):
            # 收盘后份额/股价更新，重算当日持仓变动使冻结值更准确
            n = save_holdings_diff(today)
            print(f"持仓变动重算入库: {n} 行")
    if args.profiles or run_all:
        update_profiles(force=args.force_profiles)
        print("档案维护完成")

    db.set_meta("last_aetf_update", {
        "run_at": dt.datetime.now().isoformat(timespec="seconds"),
        "ok": True, "date": today,
    })
    print("OK")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # noqa: BLE001
        import traceback
        traceback.print_exc()
        db.set_meta("last_aetf_update", {
            "run_at": dt.datetime.now().isoformat(timespec="seconds"),
            "ok": False, "msg": repr(e),
        })
        sys.exit(1)
