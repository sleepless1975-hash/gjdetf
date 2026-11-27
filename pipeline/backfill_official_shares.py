"""用交易所官方按日份额重算估算段的 shares / netflow_est / daily.netflow。

背景：行情快照份额（东财 f84 / 腾讯）比交易所清算口径滞后 T+1~T+2，
导致早期估算段的单日净流入归属错位约一天。本脚本用上交所/深交所官方
按日归档份额覆盖估算段（seed_daily_through 之后），并按
「(当日份额 − 前一在库份额) × 当日均价」重算净流入。幂等可重跑。

用法：.venv/bin/python pipeline/backfill_official_shares.py [起 YYYY-MM-DD] [止 YYYY-MM-DD]
"""
import os
import sys
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import db
from pipeline import em, daily_update as du

YI = 1e8


def fetch_official(dates):
    """{date: {code: 份额}}：沪市按日整表，深市按代码区间（≤180 天）。"""
    official = {}
    with ThreadPoolExecutor(max_workers=4) as pool:
        sh_res = dict(pool.map(
            lambda d: du.fetch_one(lambda: em.sse_etf_shares(d), d), dates))
        sz_res = dict(pool.map(
            lambda e: du.fetch_one(
                lambda: em.szse_fund_shares(e["code"], dates[0], dates[-1]),
                e["code"]),
            [e for e in du.ETFS if str(e["m"]) == "0"]))
    for d, m in sh_res.items():
        official.setdefault(d, {}).update(m or {})
    for code, m in sz_res.items():
        for d, v in (m or {}).items():
            official.setdefault(d, {})[code] = v
    return official


def main():
    start = sys.argv[1] if len(sys.argv) > 1 else None
    end = sys.argv[2] if len(sys.argv) > 2 else None
    seed_through = db.get_meta("seed_daily_through", "0000-00-00")
    lo = start or seed_through
    hi = end or "9999-12-31"
    with db.connect() as c:
        dates = [r[0] for r in c.execute(
            "SELECT date FROM daily WHERE date>? AND date<=? ORDER BY date",
            (lo, hi))]
    if not dates:
        print("没有需要重算的日期")
        return
    print(f"重算区间: {dates[0]} ~ {dates[-1]}（{len(dates)} 个交易日）")
    official = fetch_official(dates)

    with db.connect() as c:
        for d in dates:
            got = 0
            for e in du.ETFS:
                v = official.get(d, {}).get(e["code"])
                if v is not None:
                    c.execute(
                        "UPDATE etf_daily SET shares=? WHERE date=? AND code=?",
                        (v, d, e["code"]))
                    got += 1
            total_nf, nf_ok = 0.0, 0
            for e in du.ETFS:
                row = c.execute(
                    "SELECT shares, amount, volume FROM etf_daily"
                    " WHERE date=? AND code=?", (d, e["code"])).fetchone()
                prev = c.execute(
                    "SELECT shares FROM etf_daily WHERE code=? AND date<?"
                    " AND shares IS NOT NULL ORDER BY date DESC LIMIT 1",
                    (e["code"], d)).fetchone()
                nf = None
                if row and row["shares"] is not None \
                        and prev and prev["shares"] is not None \
                        and row["volume"] and row["amount"]:
                    vwap = row["amount"] * YI / (row["volume"] * 100.0)
                    nf = round((row["shares"] - prev["shares"]) * vwap / YI, 4)
                    total_nf += nf
                    nf_ok += 1
                c.execute(
                    "UPDATE etf_daily SET netflow_est=? WHERE date=? AND code=?",
                    (nf, d, e["code"]))
            netflow = round(total_nf, 2) if nf_ok >= len(du.ETFS) * 0.8 else None
            c.execute(
                "UPDATE daily SET netflow=?, netflow_source=? WHERE date=?",
                (netflow, "est" if netflow is not None else None, d))
            print(f"{d}: 官方份额 {got}/20，netflow={netflow}")
        c.commit()


if __name__ == "__main__":
    main()
