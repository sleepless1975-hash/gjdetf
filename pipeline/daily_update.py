"""日更管线：每天 08:45 / 15:35 / 20:05 / 21:40 运行（launchd，幂等可重跑）。
08:45 早盘前那趟负责把前一交易日 T+1 定稿的交易所官方份额落库。

做的事：
1. 交易日判定（指数日K存在性，非交易日直接退出）
2. 拉取篮子 20 只 ETF + 上证综指的日K（成交额/成交量/收盘价），写 etf_daily
3. 拉取 20 只 ETF 最新总份额（push2 f84 快照），与前一交易日在库份额比较：
      单只估算净流入 = (当日份额 − 前日份额) × 当日均价（成交额 ÷ (成交量×100)）
   汇总写 daily（netflow_source='est'，与种子 official 段区分）
4. 拉取 21 个标的最近 5 天分钟线，写 minute_bars（同时自动补洞）
5. 全市场 ETF 快照（clist，含份额）写 mkt_daily；有前一交易日快照时
   按名称归类宽基、汇总各类估算净流入写 broad_daily
6. 每次运行都会重算「最近 2 个交易日」，容忍份额 T+1 才更新的情况

用法：.venv/bin/python pipeline/daily_update.py [--date 2026-11-05] [--force]
"""
import argparse
import datetime as dt
import os
import sys
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import db
from pipeline import em, trading_cal

CFG = db.config()
ETFS = CFG["etfs"]
SECIDS = [em.secid(e["m"], e["code"]) for e in ETFS]
IDX_SECID = CFG["index_secid"]
YI = 1e8

# 宽基归类规则（按名称关键词，先命中先生效；不命中的视为行业/主题，剔除）
BROAD_RULES = [
    ("中证A500", ["A500"]),
    ("国证2000", ["国证2000"]),
    ("中证2000", ["2000"]),
    ("中证1000", ["1000"]),
    ("中证500", ["500"]),
    ("双创50", ["双创"]),
    ("创业板50", ["创业板50", "创50"]),
    ("创业板指", ["创业板"]),
    ("科创50", ["科创50"]),
    ("上证50", ["上证50", "50ETF"]),
    ("沪深300", ["沪深300", "300ETF", "300增强"]),
    ("其他宽基", ["上证综指", "上证指数", "中证800", "深证100", "深100",
                  "MSCI", "科创100", "科创200", "科创综指", "中证A100",
                  "中证A50", "A50", "A100", "中证2000", "等权", "成指"]),
]


def classify(name):
    for cat, kws in BROAD_RULES:
        for kw in kws:
            if kw in name:
                return cat
    return None


def fetch_one(fn, key):
    try:
        return key, fn()
    except Exception:
        return key, None


def update_basket_days(dates, seed_through, live_day):
    """更新篮子日度数据（日K + 份额 + 估算净流入），dates 升序。
    - date <= seed_through 的历史段跳过（官方申赎数据不可改）
    - 份额优先用交易所官方按日归档（清算口径）；官方未发布时，f84/腾讯
      快照只允许记到 live_day（实时最新交易日，与 --date 回填目标无关），
      历史日期一律保留库中已有值。快照成交额另有 f124 日期校验双保险。
    """
    dates = [d for d in dates if d > seed_through]
    if not dates:
        print("目标日期均在种子段内，篮子无需更新")
        return
    beg = dates[0].replace("-", "")
    end = dates[-1].replace("-", "")
    with ThreadPoolExecutor(max_workers=8) as pool:
        kl = dict(pool.map(
            lambda s: fetch_one(lambda: em.daily_kline(s, beg, end), s),
            [IDX_SECID] + SECIDS))
        snap = dict(pool.map(
            lambda s: fetch_one(lambda: em.fund_shares(s), s), SECIDS))
        # 交易所官方按日份额（清算口径，消除行情快照 T+1~T+2 滞后）：
        # 沪市按日整表、深市按代码区间；官方缺失的日期回落原快照/保留逻辑
        official = {}
        sh_res = dict(pool.map(
            lambda d: fetch_one(lambda: em.sse_etf_shares(d), d), dates))
        sz_res = dict(pool.map(
            lambda e: fetch_one(
                lambda: em.szse_fund_shares(e["code"], dates[0], dates[-1]),
                e["code"]),
            [e for e in ETFS if str(e["m"]) == "0"]))
    for d, m in sh_res.items():
        official.setdefault(d, {}).update(m or {})
    for code, m in sz_res.items():
        for d, v in (m or {}).items():
            official.setdefault(d, {})[code] = v
    idx_rows = {r["date"]: r for r in (kl.get(IDX_SECID) or [])}
    with db.connect() as c:
        for date in dates:
            krows = {}
            for s in SECIDS:
                for r in kl.get(s) or []:
                    if r["date"] == date:
                        krows[s] = r
            if not krows:
                continue
            # 日K缺成交额时（新浪降级源没有 amount），用快照成交额补；
            # 快照是「当前」数据：只能用于实时最新交易日，且每只都要核对
            # 快照的 f124 日期与目标日期一致（防 stale 缓存/回填误用）
            if date == live_day and any(not k["amount"] for k in krows.values()):
                try:
                    snap_map = em.snapshot(SECIDS)
                except Exception:
                    snap_map = {}
                for s, k in krows.items():
                    x = snap_map.get(s) or {}
                    if not k["amount"] and x.get("amount") \
                            and x.get("date") == date:
                        k["amount"] = x["amount"]
            total_amt = 0.0
            got_amt = 0
            total_nf = 0.0
            nf_ok = 0
            for e, s in zip(ETFS, SECIDS):
                k = krows.get(s)
                if not k:
                    continue
                # 份额优先级：交易所官方按日归档（清算口径，无滞后）>
                # 实时快照（仅 live_day 可信）> 历史日期保留库中已有值。
                # 官方晚间发布后重跑会自动覆盖日内的快照值
                shares = official.get(date, {}).get(e["code"])
                if shares is None:
                    if date == live_day:
                        shares = snap.get(s)  # fund_shares 返回份额数值或 None
                    else:
                        row = c.execute(
                            "SELECT shares FROM etf_daily WHERE code=? AND date=?",
                            (e["code"], date)).fetchone()
                        shares = row["shares"] if row else None
                prev = c.execute(
                    "SELECT shares FROM etf_daily WHERE code=? AND date<?"
                    " AND shares IS NOT NULL ORDER BY date DESC LIMIT 1",
                    (e["code"], date)).fetchone()
                nf_est = None
                if shares is not None and prev and prev["shares"] is not None \
                        and k["volume"] and k["amount"]:
                    avg_px = k["amount"] / (k["volume"] * 100.0)  # 元/份
                    nf_est = round((shares - prev["shares"]) * avg_px / YI, 4)
                    total_nf += nf_est
                    nf_ok += 1
                amt_yi = round(k["amount"] / YI, 4) if k["amount"] else None
                if amt_yi is not None:
                    total_amt += amt_yi
                    got_amt += 1
                c.execute(
                    "INSERT INTO etf_daily"
                    "(date, code, close, volume, amount, shares, netflow_est)"
                    " VALUES (?,?,?,?,?,?,?)"
                    # 任何字段拿不到新值时保留旧值，绝不用 NULL/0 覆盖已有数据
                    " ON CONFLICT(date, code) DO UPDATE SET"
                    " close=COALESCE(excluded.close, etf_daily.close),"
                    " volume=COALESCE(excluded.volume, etf_daily.volume),"
                    " amount=COALESCE(excluded.amount, etf_daily.amount),"
                    " shares=COALESCE(excluded.shares, etf_daily.shares),"
                    " netflow_est=COALESCE(excluded.netflow_est, etf_daily.netflow_est)",
                    (date, e["code"], k["close"], k["volume"], amt_yi, shares, nf_est))
            idx_close = idx_rows.get(date, {}).get("close")
            # 至少 80% 成分有估值才落篮子净流入，否则记 NULL（缺数不画假柱子）
            netflow = round(total_nf, 2) if nf_ok >= len(ETFS) * 0.8 else None
            # 成交额同理：成分覆盖不足 80% 时不落篮子总额，避免部分覆盖完整值
            amt_out = round(total_amt, 2) if got_amt >= len(ETFS) * 0.8 else None
            c.execute(
                "INSERT INTO daily(date, amount, netflow, netflow_source, idx_close)"
                " VALUES (?,?,?,?,?)"
                " ON CONFLICT(date) DO UPDATE SET"
                " amount=COALESCE(excluded.amount, daily.amount),"
                " netflow=COALESCE(excluded.netflow, daily.netflow),"
                " netflow_source=COALESCE(excluded.netflow_source, daily.netflow_source),"
                " idx_close=COALESCE(excluded.idx_close, daily.idx_close)",
                (date, amt_out, netflow,
                 "est" if netflow is not None else None, idx_close))


def update_minutes():
    """最近 5 天分钟线写库（幂等 upsert，顺便补洞）。"""
    def fetch(s):
        return fetch_one(lambda: em.minute_trends(s, ndays=5), s)

    with ThreadPoolExecutor(max_workers=8) as pool:
        res = dict(pool.map(fetch, [IDX_SECID] + SECIDS))
    idx = res.get(IDX_SECID) or []
    idx_by_slot = {}
    for r in idx:
        idx_by_slot[(r["day"][:10], r["day"][11:16])] = r["close"]
    sums = {}
    for s in SECIDS:
        for r in res.get(s) or []:
            key = (r["day"][:10], r["day"][11:16])
            sums[key] = sums.get(key, 0.0) + r["amount"]
    with db.connect() as c:
        for (date, slot), v in sums.items():
            c.execute(
                "INSERT OR REPLACE INTO minute_bars(date, slot, amount, idx_close)"
                " VALUES (?,?,?,?)",
                (date, slot, round(v / YI, 4), idx_by_slot.get((date, slot))))


def update_premium(dates):
    """写 20 只 ETF 指定日期的净值与折溢价（premium = close/nav − 1）。"""
    def fetch(code):
        return fetch_one(lambda: em.fund_nav_history(code), code)

    with ThreadPoolExecutor(max_workers=6) as pool:
        navs = dict(pool.map(fetch, [e["code"] for e in ETFS]))
    with db.connect() as c:
        for e in ETFS:
            hist = navs.get(e["code"]) or {}
            for date in dates:
                nav = hist.get(date)
                if nav is None:
                    continue
                row = c.execute(
                    "SELECT close FROM etf_daily WHERE date=? AND code=?",
                    (date, e["code"])).fetchone()
                if not row or row["close"] is None:
                    continue
                c.execute(
                    "UPDATE etf_daily SET nav=?, premium=? WHERE date=? AND code=?",
                    (nav, round((row["close"] / nav - 1) * 100, 4), date, e["code"]))


def backfill_premium():
    """一次性回填：2026-01-01 起的日K + NAV 全历史 → etf_daily 的
    close/volume/amount/nav/premium（不触碰 shares/netflow_est）。"""
    if db.get_meta("premium_backfilled"):
        return
    beg, end = "20260101", dt.date.today().strftime("%Y%m%d")
    def fetch(code):
        def job():
            kl = em.daily_kline(em.secid(next(e["m"] for e in ETFS if e["code"] == code), code), beg, end)
            nav = em.fund_nav_history(code)
            return kl, nav
        return fetch_one(job, code)

    with ThreadPoolExecutor(max_workers=6) as pool:
        res = dict(pool.map(fetch, [e["code"] for e in ETFS]))
    n = 0
    with db.connect() as c:
        for code, v in res.items():
            if not v:
                continue
            kl, nav = v
            for r in kl:
                nv = nav.get(r["date"])
                prem = round((r["close"] / nv - 1) * 100, 4) if nv else None
                c.execute(
                    "INSERT INTO etf_daily(date, code, close, volume, amount, nav, premium)"
                    " VALUES (?,?,?,?,?,?,?)"
                    " ON CONFLICT(date, code) DO UPDATE SET"
                    " close=excluded.close, volume=excluded.volume,"
                    " amount=excluded.amount, nav=excluded.nav, premium=excluded.premium",
                    (r["date"], code, r["close"], r["volume"],
                     round(r["amount"] / YI, 4), nv, prem))
                n += 1
    db.set_meta("premium_backfilled", dt.date.today().isoformat())
    print(f"折溢价回填完成：{n} 行")


def update_tail_ratio(dates=None):
    """尾盘（14:30 起）成交占比 = 尾盘成交额 / 全天成交额，写 daily.tail_ratio。"""
    with db.connect() as c:
        if dates is None:
            dates = [r[0] for r in c.execute(
                "SELECT DISTINCT date FROM minute_bars ORDER BY date DESC LIMIT 10")]
        for date in dates:
            tot, tail = c.execute(
                "SELECT SUM(amount), SUM(CASE WHEN slot>='14:30' THEN amount ELSE 0 END)"
                " FROM minute_bars WHERE date=?", (date,)).fetchone()
            if tot:
                c.execute("UPDATE daily SET tail_ratio=? WHERE date=?",
                          (round(tail / tot, 4), date))


def backfill_tail_ratio():
    if db.get_meta("tail_backfilled"):
        return
    with db.connect() as c:
        dates = [r[0] for r in c.execute("SELECT DISTINCT date FROM minute_bars")]
    update_tail_ratio(dates)
    db.set_meta("tail_backfilled", dt.date.today().isoformat())
    print(f"尾盘占比回填完成：{len(dates)} 天")


def _tencent_market_spot():
    """东财封锁时的全市场兜底：名单取库里最近一次 clist 快照（代码+名称基本不变，
    东财恢复后自动刷新名单），行情/份额用腾讯批量快照。
    返回 (spot 行, {secid: 腾讯快照})。spot 字段对齐 clist：f2 价 / f5 量(手) / f6 额(元)。"""
    with db.connect() as c:
        rows = c.execute(
            "SELECT code, m, name FROM mkt_daily"
            " WHERE date=(SELECT MAX(date) FROM mkt_daily)").fetchall()
    if not rows:
        raise RuntimeError("库中无历史全市场名单，腾讯兜底不可用")
    quotes = em.tencent_quotes([f"{r['m']}.{r['code']}" for r in rows])
    spot = []
    for r in rows:
        q = quotes.get(f"{r['m']}.{r['code']}") or {}
        spot.append({"f12": r["code"], "f13": r["m"], "f14": r["name"],
                     "f2": q.get("price"), "f5": q.get("volume"),
                     "f6": q.get("amount")})
    return spot, quotes


def _num(v):
    """东财 clist 对停牌/缺数据标的返回 "-" 字符串，统一转 float 或 None。"""
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def update_market(date):
    """全市场 ETF 快照落库 + 宽基分类估算净流入。
    clist 不提供可用份额字段，宽基名单按名称归类后逐只调 stock/get f84。
    东财 clist 被封锁时：名单用库里最近快照 + 腾讯批量行情（份额同批取回）。
    份额口径：沪市优先用交易所官方按日归档（一次整表，清算口径），
    深市暂用行情快照（滞后 T+1~T+2，东财恢复后同）。"""
    quotes = {}
    try:
        spot = em.all_etf_spot()
    except Exception as e:
        print(f"clist 失败（{e!r}），改用存量名单+腾讯快照")
        spot, quotes = _tencent_market_spot()
    broad = [x for x in spot if classify(x.get("f14") or "")]
    secids = [f"{x['f13']}.{x['f12']}" for x in broad]
    if quotes:
        shares_map = {s: (quotes.get(s) or {}).get("shares") for s in secids}
    else:
        with ThreadPoolExecutor(max_workers=8) as pool:
            shares_map = dict(pool.map(
                lambda s: fetch_one(lambda: em.fund_shares(s), s), secids))
    try:
        off_shares = em.sse_etf_shares(date)  # 沪市官方按日份额（整表一次）
    except Exception:
        off_shares = {}
    with db.connect() as c:
        for x in broad:
            sid = f"{x['f13']}.{x['f12']}"
            c.execute(
                "INSERT OR REPLACE INTO mkt_daily(date, code, m, name, close, volume, amount, shares)"
                " VALUES (?,?,?,?,?,?,?,?)",
                (date, x.get("f12"), x.get("f13"), x.get("f14") or "",
                 _num(x.get("f2")), _num(x.get("f5")),
                 (_num(x.get("f6")) or 0) / YI,
                 off_shares.get(str(x.get("f12"))) or shares_map.get(sid)))
        prev_date = c.execute(
            "SELECT MAX(date) FROM mkt_daily WHERE date<?", (date,)).fetchone()[0]
        if not prev_date:
            return 0
        prev = {r["code"]: r["shares"] for r in c.execute(
            "SELECT code, shares FROM mkt_daily WHERE date=?", (prev_date,))}
        cur = [dict(r) for r in c.execute(
            "SELECT code, name, volume, amount, shares FROM mkt_daily WHERE date=?", (date,))]
        agg = {}
        for r in cur:
            cat = classify(r["name"])
            if not cat or r["shares"] is None or prev.get(r["code"]) is None:
                continue
            if not r["volume"]:
                continue
            avg_px = r["amount"] * YI / (r["volume"] * 100.0)
            nf = (r["shares"] - prev[r["code"]]) * avg_px / YI
            agg[cat] = agg.get(cat, 0.0) + nf
        for cat, v in agg.items():
            c.execute(
                "INSERT OR REPLACE INTO broad_daily(date, cat, netflow) VALUES (?,?,?)",
                (date, cat, round(v, 4)))
        return len(agg)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", help="指定交易日 YYYY-MM-DD（默认取最近交易日）")
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()

    db.init()
    live_day = trading_cal.latest_trading_day()  # 实时最新交易日（快照/份额的唯一可信日期）
    latest = args.date or live_day
    if not latest:
        print("无法判定交易日，退出")
        return
    if not args.date and not trading_cal.is_trading_day(latest):
        print(f"{latest} 非交易日，退出")
        return
    # 每次重算最近 2 个交易日（份额可能 T+1 才更新）；种子段（official）不动
    seed_through = db.get_meta("seed_daily_through", "0000-00-00")
    days = sorted(trading_cal._recent_days())
    targets = [d for d in days if d <= latest][-2:]
    if args.date:
        targets = [args.date]
    print(f"目标交易日: {targets}（种子段截至 {seed_through}）")

    update_basket_days(targets, seed_through, live_day)
    print("篮子日度数据完成")
    update_minutes()
    print("分钟线完成")
    backfill_premium()
    update_premium(targets)
    print("净值/折溢价完成")
    backfill_tail_ratio()
    update_tail_ratio()
    print("尾盘占比完成")
    ncat = 0
    if targets[-1] != live_day:
        # clist 是「当前」全市场快照，只能记到实时最新交易日；回填时跳过
        print(f"回填模式（{targets[-1]}≠实时{live_day}）：跳过全市场宽基快照")
    else:
        try:
            ncat = update_market(targets[-1])
            print(f"全市场宽基分类完成（{ncat} 类）")
        except Exception as e:  # 全市场扫描失败（如东财封锁）不影响其余数据
            print(f"全市场宽基分类失败（跳过）: {e!r}")

    db.set_meta("last_daily_update", {
        "run_at": dt.datetime.now().isoformat(timespec="seconds"),
        "ok": True, "through": targets[-1],
        "msg": f"交易日 {targets}，宽基 {ncat} 类",
    })
    print("OK")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # noqa: BLE001
        import traceback
        traceback.print_exc()
        db.set_meta("last_daily_update", {
            "run_at": dt.datetime.now().isoformat(timespec="seconds"),
            "ok": False, "msg": repr(e),
        })
        sys.exit(1)
