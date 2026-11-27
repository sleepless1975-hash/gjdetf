"""国家队重点 ETF 资金看板 · 本地服务
Flask + SQLite + 东财免费行情代理。仅监听 127.0.0.1。
"""
import csv
import datetime as dt
import io
import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from flask import Flask, Response, jsonify, request, send_from_directory

import db
from pipeline import em, trading_cal

ROOT = os.path.dirname(os.path.abspath(__file__))
STATIC = os.path.join(ROOT, "static")

app = Flask(__name__, static_folder=None)
CFG = db.config()
ETFS = CFG["etfs"]
SECIDS = [em.secid(e["m"], e["code"]) for e in ETFS]
IDX_SECID = CFG["index_secid"]
NAME_MAP = {e["code"]: e["name"] for e in ETFS}
M_MAP = {e["code"]: e["m"] for e in ETFS}


def full_slots():
    """241 个分钟槽：09:30~11:30 + 13:01~15:00"""
    slots = []
    for start, count in (("09:30", 121), ("13:01", 120)):
        hh, mm = int(start[:2]), int(start[3:])
        for _ in range(count):
            slots.append(f"{hh:02d}:{mm:02d}")
            mm += 1
            if mm == 60:
                hh, mm = hh + 1, 0
    return slots


SLOTS = full_slots()

# ---------- 简单 TTL 缓存 + single-flight ----------
_cache = {}
_locks = {}
_global_lock = threading.Lock()


def cached(key, ttl, fn):
    now = time.time()
    hit = _cache.get(key)
    if hit and now - hit[0] < ttl:
        return hit[1]
    with _global_lock:
        lock = _locks.setdefault(key, threading.Lock())
    if not lock.acquire(blocking=False):
        # single-flight：别人正在拉，返回旧值（没有旧值就等它）
        if hit:
            return hit[1]
        with lock:
            pass
        hit2 = _cache.get(key)
        if hit2:
            return hit2[1]
        raise RuntimeError("single-flight 等待后仍无数据")
    try:
        hit = _cache.get(key)  # 双检
        if hit and now - hit[0] < ttl:
            return hit[1]
        try:
            val = fn()
        except Exception:
            if hit:
                return hit[1]  # 上游失败时兜底返回陈旧数据，不 502
            raise
        _cache[key] = (now, val)
        return val
    finally:
        lock.release()


# ---------- 静态 ----------
@app.route("/")
def index():
    return send_from_directory(STATIC, "index.html")


@app.route("/static/<path:p>")
def static_files(p):
    return send_from_directory(STATIC, p)


# ---------- 状态 ----------
@app.route("/api/status")
def api_status():
    ph, d = trading_cal.phase()
    with db.connect() as c:
        daily_through = c.execute(
            "SELECT MAX(date) FROM daily WHERE amount IS NOT NULL").fetchone()[0]
        nf_row = c.execute(
            "SELECT date, netflow_source FROM daily WHERE netflow IS NOT NULL"
            " ORDER BY date DESC LIMIT 1").fetchone()
        minute_through = c.execute("SELECT MAX(date) FROM minute_bars").fetchone()[0]
    last_run = db.get_meta("last_daily_update", {})
    return jsonify({
        "now": d, "phase": ph,
        "latestTradingDay": trading_cal.latest_trading_day(),
        "dailyThrough": daily_through,
        "netflowThrough": nf_row["date"] if nf_row else None,
        "netflowSource": nf_row["netflow_source"] if nf_row else None,
        "minuteThrough": minute_through,
        "pipeline": last_run,
        "config": {
            "refreshTrading": CFG["refresh_trading_sec"],
            "refreshIdle": CFG["refresh_idle_sec"],
            "surgeStatic": CFG["surge_static_threshold"],
            "surgeRollingWindow": CFG["surge_rolling_window"],
            "surgeRollingQuantile": CFG["surge_rolling_quantile"],
            "cumAvgDays": CFG["cum_avg_days"],
            "basketSize": len(ETFS),
            "outflowWatch": CFG.get("outflow_watch", -50.0),
        },
    })


# ---------- 任务健康（盘前检查 + 每日任务面板） ----------
TASK_DEFS = [
    {"id": "daily", "name": "日更管线（篮子/份额/分钟/宽基）", "board": "gjd",
     "sched": "交易日 08:45 / 15:35 / 20:05 / 21:40",
     "meta": "last_daily_update",
     "slots": [(8, 45), (15, 35), (20, 5), (21, 40)]},
    {"id": "aetf", "name": "主动ETF管线（名单/PCF/日度）", "board": "aetf",
     "sched": "交易日 08:45 / 15:35 / 20:05",
     "meta": "last_aetf_update",
     "slots": [(8, 45), (15, 35), (20, 5)]},
    {"id": "report", "name": "每日研判报告", "board": "aetf", "sched": "周一~周五 20:22",
     "report_kind": "daily", "slots": [(20, 22)], "weekdays": [0, 1, 2, 3, 4]},
    {"id": "review", "name": "周末复盘", "board": "aetf", "sched": "周六 10:07",
     "report_kind": "weekly", "slots": [(10, 7)], "weekdays": [5]},
    {"id": "server", "name": "Web 服务", "board": "both", "sched": "常驻（崩溃自启）", "alive": True},
]
TASK_GRACE_MIN = 15  # 任务到点后的宽限（分钟）


def _task_last_run(t):
    """返回 (run_at datetime|None, ok|None, msg)。"""
    if t.get("alive"):
        return dt.datetime.now(), True, "API 正常响应"
    if t.get("meta"):
        v = db.get_meta(t["meta"])
        if isinstance(v, str):
            try:
                v = json.loads(v)
            except Exception:
                v = None
        if isinstance(v, dict) and v.get("run_at"):
            try:
                return (dt.datetime.fromisoformat(v["run_at"]),
                        bool(v.get("ok", True)), str(v.get("msg") or ""))
            except ValueError:
                pass
        return None, None, "从未运行"
    if t.get("report_kind"):
        with db.connect() as c:
            r = c.execute(
                "SELECT MAX(date), MAX(created_at) FROM aetf_report WHERE kind=?",
                (t["report_kind"],)).fetchone()
        if not r or not r[0]:
            return None, None, "从未产出"
        run_at = None
        if r[1]:
            try:
                run_at = dt.datetime.fromisoformat(r[1])
            except ValueError:
                run_at = None
        return run_at, True, "产出日期 " + r[0]
    return None, None, ""


def _expected_slot(t, now):
    """最近一个「本应已完成」的调度时点。不适用返回 None。
    到点+宽限后才算「该跑完」；比对时用原始到点时刻（run_at 是任务开始时间）。"""
    if not t.get("slots"):
        return None
    days = []
    for back in range(10):
        d = (now - dt.timedelta(days=back)).date()
        if t.get("weekdays") is not None and d.weekday() not in t["weekdays"]:
            continue
        if t.get("weekdays") is None and t.get("meta") \
                and trading_cal.is_trading_day(d.isoformat()) is not True:
            continue  # 管线类任务只在交易日有意义（非交易日空转不写记录）
        days.append(d)
        if len(days) >= 3:
            break
    for d in days:
        for h, m in sorted(t["slots"], reverse=True):
            slot = dt.datetime.combine(d, dt.time(h, m))
            if slot + dt.timedelta(minutes=TASK_GRACE_MIN) <= now:
                return slot
    return None


def _likely_trading_today(now):
    """开盘前行情源还没有今日数据，phase 会误报 offday。
    用「工作日 + 最近已知交易日距今 ≤5 天」近似判断今天是否交易日。"""
    d = now.date()
    if d.weekday() >= 5:
        return False
    ltd = trading_cal.latest_trading_day()
    if not ltd:
        return True  # 无法判定时按交易日处理，宁多报不漏报
    try:
        return (d - dt.date.fromisoformat(ltd)).days <= 5
    except ValueError:
        return True


@app.route("/api/tasks")
def api_tasks():
    now = dt.datetime.now()
    ph, d = trading_cal.phase(now)
    hm = now.hour * 100 + now.minute
    # 盘前检查窗口：交易日 09:30 前。开盘前今日是否交易日无法从行情判定，用近似
    preopen = hm <= 930 and (
        ph in ("pre", "trading")
        or (ph == "offday" and _likely_trading_today(now)))
    board = request.args.get("board", "")
    defs = [t for t in TASK_DEFS
            if not board or t.get("board") in (board, "both")]
    tasks, alerts = [], []
    for t in defs:
        run_at, ok, msg = _task_last_run(t)
        expected = _expected_slot(t, now)
        if ok is False:
            status = "fail"
        elif run_at is None:
            status = "unknown"
        elif expected and run_at < expected:
            status = "stale"
        else:
            status = "ok"
        tasks.append({
            "id": t["id"], "name": t["name"], "sched": t["sched"],
            "lastRun": run_at.isoformat(timespec="seconds") if run_at else None,
            "ok": ok, "msg": msg, "status": status,
            "expected": expected.isoformat(timespec="seconds") if expected else None,
        })
        if status == "fail":
            alerts.append(f"{t['name']} 最近一次运行失败：{msg or '无详情'}")
        elif status in ("stale", "unknown") and preopen and t.get("slots"):
            exp = expected.strftime("%H:%M") if expected else "应收盘前"
            alerts.append(f"{t['name']} 应在 {exp}（含宽限）前跑通，当前未见成功记录")
    return jsonify({"now": now.isoformat(timespec="seconds"), "phase": ph,
                    "preopen": preopen, "tasks": tasks, "alerts": alerts})


# ---------- 日度 ----------
def _daily_rows():
    with db.connect() as c:
        return [dict(r) for r in c.execute(
            "SELECT date, amount, netflow, netflow_source, idx_close, tail_ratio"
            " FROM daily ORDER BY date")]


@app.route("/api/daily")
def api_daily():
    rows = cached("daily", 60, _daily_rows)
    return jsonify({
        "dates": [r["date"] for r in rows],
        "amount": [r["amount"] for r in rows],
        "netflow": [r["netflow"] for r in rows],
        "source": [r["netflow_source"] for r in rows],
        "idx": [r["idx_close"] for r in rows],
    })


def _quantile(sorted_vals, q):
    if not sorted_vals:
        return None
    pos = (len(sorted_vals) - 1) * q
    lo = int(pos)
    hi = min(lo + 1, len(sorted_vals) - 1)
    frac = pos - lo
    return sorted_vals[lo] * (1 - frac) + sorted_vals[hi] * frac


def _support(mode, direction="in"):
    """放量日（direction='in'，净流入超阈值）/ 出货日（'out'，净流出超阈值）。"""
    rows = _daily_rows()
    static_in = CFG["surge_static_threshold"]
    static_out = CFG.get("outflow_static", -100.0)
    win = CFG["surge_rolling_window"]
    q = CFG["surge_rolling_quantile"]
    out = []
    nfs = [r["netflow"] for r in rows]
    for i, r in enumerate(rows):
        nf = r["netflow"]
        if nf is None:
            continue
        if mode == "rolling":
            hist = sorted(v for v in nfs[max(0, i - win):i] if v is not None)
            if len(hist) < 60:
                continue
            th = _quantile(hist, q if direction == "in" else 1 - q)
            hit = nf > th if direction == "in" else nf < th
            if hit:
                out.append({"date": r["date"], "amount": r["amount"],
                            "netflow": nf, "threshold": round(th, 1)})
        else:
            th = static_in if direction == "in" else static_out
            hit = nf > th if direction == "in" else nf < th
            if hit:
                out.append({"date": r["date"], "amount": r["amount"],
                            "netflow": nf, "threshold": th})
    return {"mode": mode, "direction": direction, "days": out}


@app.route("/api/support")
def api_support():
    mode = request.args.get("mode", "static")
    if mode not in ("static", "rolling"):
        mode = "static"
    def load():
        s = _support(mode)
        # 赎回日列表：固定 -50 亿监控线（config.outflow_watch），与放量口径模式无关
        watch = CFG.get("outflow_watch", -50.0)
        s["outflowWatch"] = watch
        s["outflowDays"] = [
            {"date": r["date"], "amount": r["amount"], "netflow": r["netflow"],
             "threshold": watch}
            for r in _daily_rows()
            if r["netflow"] is not None and r["netflow"] <= watch
        ]
        return s
    return jsonify(cached(f"support:{mode}", 60, load))


# ---------- 出货信号监测 ----------
def _distflow(mode):
    rows = _daily_rows()
    dates = [r["date"] for r in rows]
    idx = {d: i for i, d in enumerate(dates)}
    outflow = _support(mode, "out")["days"]

    # 篮子折溢价（按当日成交额加权 + 等权）
    with db.connect() as c:
        prows = [dict(r) for r in c.execute(
            "SELECT date, premium, amount FROM etf_daily WHERE premium IS NOT NULL")]
    pdays = {}
    for r in prows:
        pdays.setdefault(r["date"], []).append(r)
    p_dates, p_w, p_e = [], [], []
    for d in sorted(pdays):
        items = [x for x in pdays[d] if x["premium"] is not None]
        if len(items) < len(ETFS) * 0.5:
            continue
        tw = sum(x["amount"] or 0 for x in items)
        p_dates.append(d)
        p_e.append(round(sum(x["premium"] for x in items) / len(items), 3))
        p_w.append(round(sum(x["premium"] * (x["amount"] or 0) for x in items) / tw, 3)
                   if tw > 0 else None)

    # 尾盘占比 + P90 参考
    tails = [r["tail_ratio"] for r in rows if r["tail_ratio"] is not None]
    tail_p90 = round(_quantile(sorted(tails), CFG.get("tail_pct", 0.9)), 4) if tails else None

    # 成交额历史分位阈值（P90，用全历史）
    amts = sorted(r["amount"] for r in rows if r["amount"] is not None)
    amt_p90 = _quantile(amts, CFG.get("amount_pct", 0.9)) if amts else None
    prem_warn = CFG.get("premium_warn", -0.3)
    pw_map = dict(zip(p_dates, p_w))
    outflow_dates = {d["date"] for d in outflow}

    suspects = []
    for i, r in enumerate(rows):
        d = r["date"]
        reasons = []
        if amt_p90 is not None and r["amount"] is not None and r["amount"] >= amt_p90:
            reasons.append("成交额≥P90")
        down = (i > 0 and r["idx_close"] is not None
                and rows[i - 1]["idx_close"] is not None
                and r["idx_close"] < rows[i - 1]["idx_close"])
        if down:
            reasons.append("收跌")
        prem = pw_map.get(d)
        if prem is not None and prem <= prem_warn:
            reasons.append(f"折价≤{prem_warn}%")
        if d in outflow_dates:
            reasons.append("大额净流出")
        core = ("成交额≥P90" in reasons and "收跌" in reasons
                and any(x.startswith("折价") for x in reasons))
        if core or "大额净流出" in reasons:
            suspects.append({
                "date": d, "amount": r["amount"], "netflow": r["netflow"],
                "premiumW": prem, "tailRatio": r["tail_ratio"],
                "source": r["netflow_source"], "reasons": reasons,
            })
    suspects.reverse()  # 最新在前
    return {
        "mode": mode,
        "thresholds": {"outflowStatic": CFG.get("outflow_static", -100.0),
                       "premiumWarn": prem_warn,
                       "amountP90": round(amt_p90, 1) if amt_p90 else None,
                       "tailP90": tail_p90},
        "outflow": outflow,
        "premium": {"dates": p_dates, "weighted": p_w, "equal": p_e},
        "tail": {"dates": dates,
                 "ratio": [r["tail_ratio"] for r in rows], "p90": tail_p90},
        "suspects": suspects,
    }


@app.route("/api/distflow")
def api_distflow():
    mode = request.args.get("mode", "static")
    if mode not in ("static", "rolling"):
        mode = "static"
    return jsonify(cached(f"distflow:{mode}", 60, lambda: _distflow(mode)))


def _broad():
    with db.connect() as c:
        rows = [dict(r) for r in c.execute(
            "SELECT date, cat, netflow FROM broad_daily ORDER BY date")]
    dates = sorted({r["date"] for r in rows})
    cats = []
    for r in rows:
        if r["cat"] not in cats:
            cats.append(r["cat"])
    idx = {d: i for i, d in enumerate(dates)}
    series = {cat: [None] * len(dates) for cat in cats}
    for r in rows:
        series[r["cat"]][idx[r["date"]]] = round(r["netflow"], 4)
    total = [0.0] * len(dates)
    for cat in cats:
        for i, v in enumerate(series[cat]):
            if v is not None:
                total[i] += v
    total = [round(t, 4) for t in total]
    acc, cum = 0.0, []
    for t in total:
        acc += t
        cum.append(round(acc, 1))
    return {"dates": dates, "cats": cats, "series": series,
            "total": total, "totalCum": cum}


@app.route("/api/broad")
def api_broad():
    return jsonify(cached("broad", 300, _broad))


# ---------- 分钟 ----------
def _cum_from_bars(bars_by_slot):
    cum, acc, prev = [], 0.0, 0.0
    for s in SLOTS:
        v = bars_by_slot.get(s)
        if v is None:
            cum.append(None)
        else:
            acc += v
            cum.append(round(acc, 2))
        prev = acc
    return cum


def _minute_dates():
    with db.connect() as c:
        return [r[0] for r in c.execute(
            "SELECT DISTINCT date FROM minute_bars ORDER BY date")]


@app.route("/api/cum/dates")
def api_cum_dates():
    return jsonify(cached("cumdates", 300, _minute_dates))


@app.route("/api/cum/line")
def api_cum_line():
    date = request.args.get("date", "")
    with db.connect() as c:
        rows = c.execute(
            "SELECT slot, amount FROM minute_bars WHERE date=?", (date,)).fetchall()
    if not rows:
        return jsonify({"date": date, "cum": []})
    return jsonify({"date": date,
                    "cum": _cum_from_bars({r["slot"]: r["amount"] for r in rows})})


@app.route("/api/cum/avg")
def api_cum_avg():
    n = int(request.args.get("n", CFG["cum_avg_days"]))
    def load():
        dates = _minute_dates()[-n:]
        if not dates:
            return {"n": 0, "cum": []}
        q = ",".join("?" * len(dates))
        with db.connect() as c:
            rows = c.execute(
                f"SELECT date, slot, amount FROM minute_bars WHERE date IN ({q})",
                dates).fetchall()
        by_date = {}
        for r in rows:
            by_date.setdefault(r["date"], {})[r["slot"]] = r["amount"]
        # 先各自累计，再按槽位求均值（与「平均的累计线」语义一致）
        cums = [ _cum_from_bars(by_date[d]) for d in dates if d in by_date ]
        avg = []
        for i in range(len(SLOTS)):
            vals = [c[i] for c in cums if c[i] is not None]
            avg.append(round(sum(vals) / len(vals), 2) if vals else None)
        return {"n": len(cums), "from": dates[0], "to": dates[-1], "cum": avg}
    return jsonify(cached(f"cumavg:{n}", 300, load))


@app.route("/api/typcase")
def api_typcase():
    """放量日 vs 常态日的分钟形态（均值 bars + 均值累计）。"""
    def load():
        sup = _support("static")["days"]
        sup_dates = {d["date"] for d in sup}
        dates = _minute_dates()
        sup_in = [d for d in dates if d in sup_dates]
        nor_in = [d for d in dates if d not in sup_dates]
        with db.connect() as c:
            rows = c.execute("SELECT date, slot, amount FROM minute_bars").fetchall()
        by_date = {}
        for r in rows:
            by_date.setdefault(r["date"], {})[r["slot"]] = r["amount"]

        def avg_bars(ds):
            sums = [0.0] * len(SLOTS)
            cnts = [0] * len(SLOTS)
            for d in ds:
                m = by_date.get(d)
                if not m:
                    continue
                for i, s in enumerate(SLOTS):
                    v = m.get(s)
                    if v is not None:
                        sums[i] += v
                        cnts[i] += 1
            return [round(sums[i] / cnts[i], 3) if cnts[i] else None
                    for i in range(len(SLOTS))]

        def cum_of(bars):
            acc, out = 0.0, []
            for v in bars:
                if v is None:
                    out.append(None)
                else:
                    acc += v
                    out.append(round(acc, 2))
            return out

        sup_bars, nor_bars = avg_bars(sup_in), avg_bars(nor_in)
        return {
            "slots": SLOTS,
            "sup": {"amt": sup_bars, "cum": cum_of(sup_bars)},
            "nor": {"amt": nor_bars, "cum": cum_of(nor_bars)},
            "supN": len(sup_in), "norN": len(nor_in),
            "range": [dates[0], dates[-1]] if dates else None,
            "note": "放量日=静态口径（净流入>100亿）且落在分钟样本期内的交易日",
        }
    return jsonify(cached("typcase", 300, load))


# ---------- 实时 ----------
def _live_minutes():
    """20 只 ETF + 指数的当日分钟线，聚合成篮子分钟成交额。"""
    def fetch_one(secid_):
        try:
            return secid_, em.minute_trends(secid_, ndays=1)
        except Exception:
            return secid_, None

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = dict(pool.map(fetch_one, [IDX_SECID] + SECIDS))
    idx_rows = results.get(IDX_SECID) or []
    if not idx_rows:
        raise RuntimeError("指数分钟线拉取失败")
    day = idx_rows[-1]["day"][:10]
    sums = {}
    got = 0
    for s in SECIDS:
        rows = results.get(s)
        if not rows:
            continue
        got += 1
        for r in rows:
            if r["day"][:10] != day:
                continue
            t = r["day"][11:16]
            sums[t] = sums.get(t, 0.0) + r["amount"]
    times, bars, closes = [], [], []
    for r in idx_rows:
        if r["day"][:10] != day:
            continue
        t = r["day"][11:16]
        times.append(t)
        bars.append(round(sums.get(t, 0.0) / 1e8, 2))
        closes.append(r["close"])
    # 盘前/休市时东财返回的仍是上一交易日数据，原样透出，由前端按 date 判断
    return {"date": day, "times": times, "bars": bars, "closes": closes,
            "okEtfs": got, "totalEtfs": len(SECIDS)}


@app.route("/api/live/minutes")
def api_live_minutes():
    try:
        return jsonify(cached("live:minutes", 20, _live_minutes))
    except Exception as e:
        return jsonify({"error": str(e)}), 502


def _live_snapshot():
    snap = em.snapshot([IDX_SECID] + SECIDS)
    idx = snap.get(IDX_SECID)
    lst = []
    for s in SECIDS:
        x = snap.get(s)
        if not x:
            continue
        lst.append({
            "code": x["code"], "name": NAME_MAP.get(x["code"], x.get("name")),
            "price": x.get("price"), "pct": x.get("pct"),
            "amount": round((x.get("amount") or 0) / 1e8, 2),
        })
    lst.sort(key=lambda r: -(r["amount"] or 0))
    if idx:
        idx = dict(idx)
        idx["amount"] = round((idx.get("amount") or 0) / 1e8, 2)
    return {"idx": idx, "list": lst}


@app.route("/api/live/snapshot")
def api_live_snapshot():
    try:
        return jsonify(cached("live:snap", 15, _live_snapshot))
    except Exception as e:
        return jsonify({"error": str(e)}), 502


# ---------- 单只明细 ----------
@app.route("/api/etf/<code>")
def api_etf_detail(code):
    if code not in M_MAP:
        return jsonify({"error": "不在篮子内"}), 404
    secid_ = em.secid(M_MAP[code], code)
    def load():
        out = {"code": code, "name": NAME_MAP.get(code)}
        try:
            rows = em.minute_trends(secid_, ndays=1)
            out["minute"] = {
                "date": rows[-1]["day"][:10] if rows else None,
                "times": [r["day"][11:16] for r in rows],
                "closes": [r["close"] for r in rows],
                "amounts": [round(r["amount"] / 1e8, 3) for r in rows],
            }
        except Exception:
            out["minute"] = None
        with db.connect() as c:
            drows = [dict(r) for r in c.execute(
                "SELECT date, close, amount, shares, netflow_est FROM etf_daily"
                " WHERE code=? ORDER BY date DESC LIMIT 60", (code,))]
        out["daily"] = list(reversed(drows))
        return out
    return jsonify(cached(f"etf:{code}", 30, load))


# ==================== 主动 ETF 看板 ====================
def _aetf_funds():
    with db.connect() as c:
        return [dict(r) for r in c.execute(
            "SELECT * FROM aetf_fund ORDER BY m DESC, code")]


def _aetf_holdings_agg(date, fund_code=None):
    """date 当日持仓聚合：{stock_code: {name, qty_total, funds:{code:qty}}}
    fund_code 非空时只聚合该基金。"""
    scale_map = _aetf_scale_map(date)
    with db.connect() as c:
        if fund_code:
            rows = [dict(r) for r in c.execute(
                "SELECT code, stock_code, stock_name, qty FROM aetf_pcf"
                " WHERE date=? AND code=?", (date, fund_code))]
        else:
            rows = [dict(r) for r in c.execute(
                "SELECT code, stock_code, stock_name, qty FROM aetf_pcf WHERE date=?",
                (date,))]
    agg = {}
    for r in rows:
        k = r["stock_code"]
        a = agg.setdefault(k, {"stock_code": k, "name": r["stock_name"],
                               "qty_total": 0.0, "funds": {}})
        q = (r["qty"] or 0) * scale_map.get(r["code"], 0.0)
        a["qty_total"] += q
        a["funds"][r["code"]] = q
    return agg


_scale_cache = {}


def _aetf_scale_map(date):
    """各基金在 date 的「单位放大倍数」= 当日总份额 ÷ 最小申赎单位。
    份额取 <= date 的最近值；cr_unit 取 <= date 的 PCF 头。"""
    hit = _scale_cache.get(date)
    if hit and time.time() - hit[0] < 300:
        return hit[1]
    with db.connect() as c:
        funds = _aetf_funds()
        out = {}
        for f in funds:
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
    _scale_cache[date] = (time.time(), out)
    return out


def _aetf_pcf_dates():
    with db.connect() as c:
        return [r[0] for r in c.execute(
            "SELECT DISTINCT date FROM aetf_pcf ORDER BY date")]


def _aetf_stock_px(dates):
    """{date: {stock_code: close}}"""
    if not dates:
        return {}
    q = ",".join("?" * len(dates))
    with db.connect() as c:
        rows = c.execute(
            f"SELECT date, stock_code, close FROM aetf_stock_daily"
            f" WHERE date IN ({q})", list(dates)).fetchall()
    out = {}
    for r in rows:
        out.setdefault(r["date"], {})[r["stock_code"]] = r["close"]
    return out


@app.route("/active")
def aetf_page():
    return send_from_directory(STATIC, "active.html")


@app.route("/api/aetf/status")
def api_aetf_status():
    with db.connect() as c:
        n = c.execute("SELECT COUNT(*) FROM aetf_fund").fetchone()[0]
        n_sz_missing = c.execute(
            "SELECT COUNT(*) FROM aetf_fund f WHERE f.m=0 AND NOT EXISTS"
            " (SELECT 1 FROM aetf_pcf p WHERE p.code=f.code)").fetchone()[0]
        pcf_through = c.execute("SELECT MAX(date) FROM aetf_pcf").fetchone()[0]
        daily_through = c.execute("SELECT MAX(date) FROM aetf_daily").fetchone()[0]
        bad_checks = c.execute(
            "SELECT COUNT(*) FROM aetf_check WHERE ok=0"
            " AND date=(SELECT MAX(date) FROM aetf_check)").fetchone()[0]
    return jsonify({
        "funds": n, "szsePcfMissing": n_sz_missing,
        "pcfThrough": pcf_through, "dailyThrough": daily_through,
        "badChecks": bad_checks,
        "pipeline": db.get_meta("last_aetf_update", {}),
    })


def _aetf_list():
    funds = _aetf_funds()
    secids = [em.secid(f["m"], f["code"]) for f in funds if f["m"] is not None]
    try:
        snap = em.snapshot(secids)
    except Exception:
        snap = {}
    with db.connect() as c:
        latest_d = c.execute("SELECT MAX(date) FROM aetf_daily").fetchone()[0]
        daily = {r["code"]: dict(r) for r in c.execute(
            "SELECT * FROM aetf_daily WHERE date=?", (latest_d,))} if latest_d else {}
        prev_d = c.execute(
            "SELECT MAX(date) FROM aetf_daily WHERE date<?",
            (latest_d,)).fetchone()[0] if latest_d else None
        prev = {r["code"]: r["shares"] for r in c.execute(
            "SELECT code, shares FROM aetf_daily WHERE date=?", (prev_d,))} if prev_d else {}
        pcf_d = c.execute("SELECT MAX(date) FROM aetf_pcf").fetchone()[0]
    lst = []
    for f in funds:
        d = daily.get(f["code"], {})
        x = snap.get(em.secid(f["m"], f["code"])) if f["m"] is not None else None
        mgrs = []
        if f.get("managers"):
            try:
                mgrs = [m["name"] for m in json.loads(f["managers"])]
            except (json.JSONDecodeError, TypeError, KeyError):
                pass
        lst.append({
            "code": f["code"], "name": f["name"], "company": f.get("company"),
            "managers": mgrs, "style": f.get("style"), "m": f["m"],
            "status": f.get("status"), "firstSeen": f.get("first_seen"),
            "price": (x or {}).get("price"), "pct": (x or {}).get("pct"),
            "liveAmount": round(((x or {}).get("amount") or 0) / 1e8, 2),
            "close": d.get("close"), "amount": d.get("amount"),
            "nav": d.get("nav"), "premium": d.get("premium"),
            "shares": d.get("shares"),
            "sharesChg": (d.get("shares") - prev.get(f["code"]))
                if d.get("shares") is not None and prev.get(f["code"]) is not None else None,
            "netflow": d.get("netflow_est"), "position": d.get("position_est"),
            "hasPcf": bool(pcf_d) and f["code"] in _aetf_pcf_codes(pcf_d),
        })
    return {"pcfDate": pcf_d, "dailyDate": latest_d, "list": lst}


_pcf_codes_cache = {}


def _aetf_pcf_codes(date):
    if date not in _pcf_codes_cache:
        with db.connect() as c:
            _pcf_codes_cache[date] = {r[0] for r in c.execute(
                "SELECT DISTINCT code FROM aetf_pcf WHERE date=?", (date,))}
    return _pcf_codes_cache[date]


@app.route("/api/aetf/list")
def api_aetf_list():
    return jsonify(cached("aetf:list", 15, _aetf_list))


@app.route("/api/aetf/basket")
def api_aetf_basket():
    def load():
        with db.connect() as c:
            rows = [dict(r) for r in c.execute(
                "SELECT date, SUM(amount) amount, SUM(netflow_est) netflow,"
                " AVG(position_est) position, COUNT(*) n FROM aetf_daily"
                " GROUP BY date ORDER BY date")]
        return {"dates": [r["date"] for r in rows],
                "amount": [round(r["amount"], 2) if r["amount"] else None for r in rows],
                "netflow": [round(r["netflow"], 2) if r["netflow"] is not None else None
                            for r in rows],
                "position": [round(r["position"], 1) if r["position"] else None
                             for r in rows],
                "n": [r["n"] for r in rows]}
    return jsonify(cached("aetf:basket", 300, load))


@app.route("/api/aetf/holdings/top")
def api_aetf_holdings_top():
    """重仓股榜：全篮子合计持仓市值 TopN。"""
    n = int(request.args.get("n", 50))
    fund_code = request.args.get("code") or None
    date = request.args.get("date") or (_aetf_pcf_dates() or [None])[-1]
    if not date:
        return jsonify({"date": None, "list": []})
    def load():
        agg = _aetf_holdings_agg(date, fund_code)
        px = _aetf_stock_px([date]).get(date, {})
        if fund_code:
            with db.connect() as c:
                prev_date = c.execute(
                    "SELECT MAX(date) FROM aetf_pcf WHERE code=? AND date<?",
                    (fund_code, date)).fetchone()[0]
        else:
            dates = _aetf_pcf_dates()
            prev_date = dates[-2] if len(dates) >= 2 and dates[-1] == date else None
        prev_agg = _aetf_holdings_agg(prev_date, fund_code) if prev_date else {}
        prev_px = _aetf_stock_px([prev_date]).get(prev_date, {}) if prev_date else {}
        lst = []
        for code, a in agg.items():
            price = px.get(code)
            val = a["qty_total"] * price if price else None
            pv = prev_agg.get(code, {}).get("qty_total", 0.0) * prev_px.get(code, 0) \
                if prev_date else None
            lst.append({
                "stock": code, "name": a["name"],
                "funds": len(a["funds"]), "qty": round(a["qty_total"], 0),
                "price": price, "value": round(val / 1e8, 3) if val else None,
                "prevValue": round(pv / 1e8, 3) if pv else None,
                "chg": round((val - pv) / 1e8, 3) if val and pv else None,
            })
        lst.sort(key=lambda r: -(r["value"] or 0))
        return {"date": date, "prevDate": prev_date, "list": lst[:n]}
    return jsonify(cached(f"aetf:top:{date}:{fund_code or ''}:{n}", 300, load))


@app.route("/api/aetf/holdings/diff")
def api_aetf_holdings_diff():
    """当日 vs 前一清单日：新进/增持/减持/清仓（按合计市值变动）。
    优先读管线持久化的 aetf_diff（冻结当日口径），无记录时实时重算。"""
    date = request.args.get("date") or (_aetf_pcf_dates() or [None])[-1]
    if not date:
        return jsonify({"date": None})
    dates = _aetf_pcf_dates()
    idx = dates.index(date) if date in dates else len(dates) - 1
    prev_date = dates[idx - 1] if idx > 0 else None

    def load():
        persisted = _aetf_diff_persisted(date)
        if persisted is not None:
            return {**persisted, "date": date, "prevDate": prev_date,
                    "dates": dates, "source": "persisted"}
        cur = _aetf_holdings_agg(date)
        prev = _aetf_holdings_agg(prev_date) if prev_date else {}
        px = _aetf_stock_px([d for d in (date, prev_date) if d])
        cur_px, prev_px = px.get(date, {}), px.get(prev_date, {})
        out = {"new": [], "up": [], "down": [], "out": []}
        for code in set(cur) | set(prev):
            c_qty = cur.get(code, {}).get("qty_total", 0.0)
            p_qty = prev.get(code, {}).get("qty_total", 0.0)
            price = cur_px.get(code) or prev_px.get(code)
            dv = (c_qty * (cur_px.get(code) or price or 0)
                  - p_qty * (prev_px.get(code) or price or 0))
            item = {
                "stock": code,
                "name": cur.get(code, prev.get(code, {})).get("name"),
                "funds": len(cur.get(code, {}).get("funds", {})),
                "prevFunds": len(prev.get(code, {}).get("funds", {})),
                "qty": round(c_qty, 0), "prevQty": round(p_qty, 0),
                "valueChg": round(dv / 1e8, 3),
            }
            if p_qty == 0 and c_qty > 0:
                out["new"].append(item)
            elif c_qty == 0 and p_qty > 0:
                out["out"].append(item)
            elif c_qty > p_qty:
                out["up"].append(item)
            elif c_qty < p_qty:
                out["down"].append(item)
        for k in ("new", "up", "down", "out"):
            out[k].sort(key=lambda r: -abs(r["valueChg"]))
        return {"date": date, "prevDate": prev_date, "dates": dates,
                "source": "live", **out}
    return jsonify(cached(f"aetf:diff:{date}", 300, load))


def _aetf_diff_persisted(date):
    """读 aetf_diff 持久化结果；该日无记录返回 None。"""
    with db.connect() as c:
        rows = [dict(r) for r in c.execute(
            "SELECT stock_code, stock_name, kind, funds, prev_funds,"
            " qty, prev_qty, value_chg FROM aetf_diff WHERE date=?", (date,))]
    if not rows:
        return None
    out = {"new": [], "up": [], "down": [], "out": []}
    for r in rows:
        out[r["kind"]].append({
            "stock": r["stock_code"], "name": r["stock_name"],
            "funds": r["funds"], "prevFunds": r["prev_funds"],
            "qty": r["qty"], "prevQty": r["prev_qty"],
            "valueChg": r["value_chg"],
        })
    for k in ("new", "up", "down", "out"):
        out[k].sort(key=lambda r: -abs(r["valueChg"] or 0))
    return out


@app.route("/api/aetf/holdings/<code>")
def api_aetf_fund_holdings(code):
    """单基金某日 PCF 明细 + 头部 + 与上期 diff 标记。"""
    date = request.args.get("date") or None
    with db.connect() as c:
        if not date:
            date = c.execute(
                "SELECT MAX(date) FROM aetf_pcf WHERE code=?", (code,)).fetchone()[0]
        if not date:
            return jsonify({"code": code, "date": None, "list": []})
        head = c.execute(
            "SELECT * FROM aetf_pcf_head WHERE date=? AND code=?",
            (date, code)).fetchone()
        rows = [dict(r) for r in c.execute(
            "SELECT * FROM aetf_pcf WHERE date=? AND code=?", (date, code))]
        prev_date = c.execute(
            "SELECT MAX(date) FROM aetf_pcf WHERE code=? AND date<?",
            (code, date)).fetchone()[0]
        prev = {r["stock_code"]: r["qty"] for r in c.execute(
            "SELECT stock_code, qty FROM aetf_pcf WHERE date=? AND code=?",
            (prev_date, code))} if prev_date else {}
    px = _aetf_stock_px([date]).get(date, {})
    for r in rows:
        r["price"] = px.get(r["stock_code"])
        r["value"] = round(r["qty"] * px[r["stock_code"]], 0) \
            if r["qty"] and r["stock_code"] in px else None
        pq = prev.get(r["stock_code"])
        if not prev_date:
            r["diff"] = None
        elif pq is None:
            r["diff"] = "new"
        elif r["qty"] and r["qty"] > pq:
            r["diff"] = "up"
        elif r["qty"] and r["qty"] < pq:
            r["diff"] = "down"
        else:
            r["diff"] = "flat"
    rows.sort(key=lambda r: -(r["value"] or 0))
    return jsonify({"code": code, "date": date, "prevDate": prev_date,
                    "head": dict(head) if head else None, "list": rows})


@app.route("/api/aetf/stock/<stock_code>")
def api_aetf_stock(stock_code):
    """个股全景：哪些主动 ETF 持有 + 合计持股变动曲线。"""
    with db.connect() as c:
        dates = [r[0] for r in c.execute(
            "SELECT DISTINCT date FROM aetf_pcf ORDER BY date")]
        scale_by_date = {d: _aetf_scale_map(d) for d in dates}
        rows = [dict(r) for r in c.execute(
            "SELECT date, code, qty FROM aetf_pcf WHERE stock_code=? ORDER BY date",
            (stock_code,))]
        pxrows = [dict(r) for r in c.execute(
            "SELECT date, close, pct FROM aetf_stock_daily WHERE stock_code=? ORDER BY date",
            (stock_code,))]
        info = c.execute(
            "SELECT * FROM aetf_stock_info WHERE stock_code=?",
            (stock_code,)).fetchone()
    funds_meta = {f["code"]: f for f in _aetf_funds()}
    series = []
    by_fund = {}
    for r in rows:
        sc = scale_by_date.get(r["date"], {}).get(r["code"], 0.0)
        q = (r["qty"] or 0) * sc
        series.append({"date": r["date"], "qty": q})
        f = funds_meta.get(r["code"], {})
        bf = by_fund.setdefault(r["code"], {
            "code": r["code"], "name": f.get("name"), "points": []})
        bf["points"].append({"date": r["date"], "qty": q})
    total = {}
    for p in series:
        total[p["date"]] = total.get(p["date"], 0.0) + p["qty"]
    return jsonify({
        "stock": stock_code,
        "name": (dict(info).get("stock_name") if info else None)
                or (rows[-1].get("stock_name") if rows else None),
        "dates": sorted(total),
        "totalQty": [round(total[d], 0) for d in sorted(total)],
        "funds": list(by_fund.values()),
        "px": {"dates": [r["date"] for r in pxrows],
               "close": [r["close"] for r in pxrows],
               "pct": [r["pct"] for r in pxrows]},
    })


@app.route("/api/aetf/fund/<code>")
def api_aetf_fund(code):
    with db.connect() as c:
        f = c.execute("SELECT * FROM aetf_fund WHERE code=?", (code,)).fetchone()
        if not f:
            return jsonify({"error": "不在名单内"}), 404
        daily = [dict(r) for r in c.execute(
            "SELECT * FROM aetf_daily WHERE code=? ORDER BY date", (code,))]
        heads = [dict(r) for r in c.execute(
            "SELECT * FROM aetf_pcf_head WHERE code=? ORDER BY date", (code,))]
    f = dict(f)
    try:
        f["managers"] = json.loads(f["managers"]) if f.get("managers") else []
    except (json.JSONDecodeError, TypeError):
        f["managers"] = []
    return jsonify({"fund": f, "daily": daily, "pcfHeads": heads})


@app.route("/api/aetf/events")
def api_aetf_events():
    limit = int(request.args.get("limit", 100))
    with db.connect() as c:
        rows = [dict(r) for r in c.execute(
            "SELECT * FROM aetf_event ORDER BY date DESC, id DESC LIMIT ?",
            (limit,))]
    names = {f["code"]: f["name"] for f in _aetf_funds()}
    for r in rows:
        r["name"] = names.get(r["code"])
    return jsonify({"list": rows})


@app.route("/api/aetf/checks")
def api_aetf_checks():
    with db.connect() as c:
        rows = [dict(r) for r in c.execute(
            "SELECT * FROM aetf_check WHERE ok=0 ORDER BY date DESC LIMIT 50")]
    names = {f["code"]: f["name"] for f in _aetf_funds()}
    for r in rows:
        r["name"] = names.get(r["code"], r["code"])
    return jsonify({"list": rows})


@app.route("/api/aetf/export/holdings_top.csv")
def aetf_export_top():
    date = request.args.get("date") or (_aetf_pcf_dates() or [None])[-1]
    fund_code = request.args.get("code") or None
    agg = _aetf_holdings_agg(date, fund_code)
    px = _aetf_stock_px([date]).get(date, {})
    lst = []
    for code, a in agg.items():
        price = px.get(code)
        val = a["qty_total"] * price if price else None
        lst.append((code, a["name"], len(a["funds"]), round(a["qty_total"], 0),
                    price, round(val / 1e8, 3) if val else None))
    lst.sort(key=lambda r: -(r[5] or 0))
    return _csv(f"aetf_top_{date}.csv",
                ["stock", "name", "funds", "qty", "price", "value_yi"], lst)


@app.route("/api/aetf/reports")
def api_aetf_reports():
    limit = int(request.args.get("limit", 30))
    with db.connect() as c:
        rows = [dict(r) for r in c.execute(
            "SELECT date, kind, content, created_at FROM aetf_report"
            " ORDER BY date DESC, kind LIMIT ?", (limit,))]
    return jsonify({"list": rows})


@app.route("/api/aetf/strategy")
def api_aetf_strategy():
    path = os.path.join(ROOT, "data", "aetf_strategy.md")
    content = None
    mtime = None
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            content = f.read()
        mtime = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(os.path.getmtime(path)))
    return jsonify({"content": content, "mtime": mtime})


# ---------- CSV 导出（国家队看板原有） ----------
def _csv(filename, header, rows):
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(header)
    w.writerows(rows)
    return Response(buf.getvalue(), mimetype="text/csv", headers={
        "Content-Disposition": f"attachment; filename={filename}",
        "Content-Type": "text/csv; charset=utf-8-sig",
    })


@app.route("/api/export/daily.csv")
def export_daily():
    rows = _daily_rows()
    return _csv("daily.csv", ["date", "amount_yi", "netflow_yi", "source", "idx_close"],
                [(r["date"], r["amount"], r["netflow"], r["netflow_source"], r["idx_close"])
                 for r in rows])


@app.route("/api/export/support.csv")
def export_support():
    mode = request.args.get("mode", "static")
    s = _support(mode)
    return _csv(f"support_{mode}.csv", ["date", "amount_yi", "netflow_yi", "threshold_yi"],
                [(d["date"], d["amount"], d["netflow"], d["threshold"]) for d in s["days"]])


@app.route("/api/export/broad.csv")
def export_broad():
    b = cached("broad", 300, _broad)
    header = ["date", "total"] + b["cats"]
    rows = []
    for i, d in enumerate(b["dates"]):
        rows.append([d, b["total"][i]] + [b["series"][c][i] for c in b["cats"]])
    return _csv("broad.csv", header, rows)


@app.route("/api/export/minutes_today.csv")
def export_minutes_today():
    try:
        m = cached("live:minutes", 20, _live_minutes)
    except Exception as e:
        return jsonify({"error": str(e)}), 502
    return _csv(f"minutes_{m['date']}.csv", ["time", "amount_yi", "idx"],
                list(zip(m["times"], m["bars"], m["closes"])))


@app.route("/api/export/etf_table.csv")
def export_etf_table():
    try:
        s = cached("live:snap", 15, _live_snapshot)
    except Exception as e:
        return jsonify({"error": str(e)}), 502
    return _csv("etf_table.csv", ["code", "name", "price", "pct", "amount_yi"],
                [(x["code"], x["name"], x["price"], x["pct"], x["amount"])
                 for x in s["list"]])


@app.route("/api/export/distflow.csv")
def export_distflow():
    mode = request.args.get("mode", "static")
    d = cached(f"distflow:{mode}", 60, lambda: _distflow(mode))
    return _csv(f"distflow_{mode}.csv",
                ["date", "amount_yi", "netflow_yi", "premium_weighted_pct",
                 "tail_ratio", "netflow_source", "reasons"],
                [(s["date"], s["amount"], s["netflow"], s["premiumW"],
                  s["tailRatio"], s["source"], "|".join(s["reasons"]))
                 for s in d["suspects"]])


if __name__ == "__main__":
    db.init()
    port = int(os.environ.get("GJDETF_PORT", CFG.get("port", 8787)))
    app.run(host="127.0.0.1", port=port, threaded=True)
