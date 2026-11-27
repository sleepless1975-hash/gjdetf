"""交易日历：以「上证指数当日是否存在日 K」为唯一判定标准，免维护节假日表。
结果缓存 1 小时（进程内）+ meta 表（跨进程）。"""
import datetime as dt
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import db
from pipeline import em

INDEX_SECID = "1.000001"
_cache = {"ts": 0.0, "days": set()}


def _recent_days(force=False):
    now = time.time()
    if not force and now - _cache["ts"] < 3600 and _cache["days"]:
        return _cache["days"]
    today = dt.date.today()
    beg = (today - dt.timedelta(days=20)).strftime("%Y%m%d")
    rows = em.daily_kline(INDEX_SECID, beg, today.strftime("%Y%m%d"))
    days = {r["date"] for r in rows}
    # 日 K 源（尤其新浪降级源）收盘后更新有延迟，用指数快照日期补判「今天是否交易日」
    try:
        snap_date = (em.snapshot([INDEX_SECID]).get(INDEX_SECID) or {}).get("date")
        if snap_date:
            days.add(snap_date)
    except Exception:
        pass
    _cache.update(ts=now, days=days)
    db.set_meta("calendar_recent_days", sorted(days))
    db.set_meta("calendar_updated_at", dt.datetime.now().isoformat(timespec="seconds"))
    return days


def is_trading_day(datestr):
    """datestr: YYYY-MM-DD。未来日期返回 None（未知）。"""
    today = dt.date.today().isoformat()
    if datestr > today:
        return None
    try:
        days = _recent_days()
    except Exception:  # 网络失败时退回缓存
        days = set(db.get_meta("calendar_recent_days", []) or [])
    if datestr in days:
        return True
    if datestr >= (dt.date.today() - dt.timedelta(days=18)).isoformat():
        # 近 18 天内拉不到就当非交易日；更久的日期查 daily 表
        pass
    else:
        with db.connect() as c:
            row = c.execute("SELECT 1 FROM daily WHERE date=?", (datestr,)).fetchone()
            return bool(row)
    return False


def phase(now=None):
    """返回 (phase, datestr)：phase ∈ pre / trading / closed / offday"""
    now = now or dt.datetime.now()
    d = now.date().isoformat()
    td = is_trading_day(d)
    if td is not True:
        return "offday", d
    hm = now.hour * 100 + now.minute
    if hm < 925:
        return "pre", d
    if hm <= 1505:
        return "trading", d
    return "closed", d


def latest_trading_day():
    """最近一个已收盘/进行中的交易日（含今天若有行情）。网络失败时退缓存。"""
    try:
        days = sorted(_recent_days())
    except Exception:
        days = sorted(db.get_meta("calendar_recent_days", []) or [])
    return days[-1] if days else None
