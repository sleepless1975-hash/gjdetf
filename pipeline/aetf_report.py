"""主动 ETF 每日研判 / 周末复盘 —— 数据摘要与报告存取。

LLM（kimi -p 无头）负责写研判正文；本模块只做确定性数据工作：
  --digest [--date D]   输出当日研判数据摘要（markdown），非交易日/无数据退出码 3
  --week [--date D]     输出本周每日报告 + 周度市场摘要（供复盘）
  --save --kind K --date D   从 stdin 读报告正文，幂等写入 aetf_report
报告/策略持久化：aetf_report 表 + data/aetf_strategy.md（当前策略）。
"""
import argparse
import datetime as dt
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import db

STRATEGY_PATH = os.path.join(db.ROOT, "data", "aetf_strategy.md")


def _latest_date():
    with db.connect() as c:
        return c.execute("SELECT MAX(date) FROM aetf_daily").fetchone()[0]


def _funds():
    with db.connect() as c:
        return [dict(r) for r in c.execute("SELECT * FROM aetf_fund")]


def _prev_date(table, date):
    with db.connect() as c:
        return c.execute(
            f"SELECT MAX(date) FROM {table} WHERE date<?", (date,)).fetchone()[0]


def _scale_map(date, funds):
    """当日总份额 ÷ 最小申赎单位（份额取 <=date 最近值）。"""
    out = {}
    with db.connect() as c:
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
    return out


def _holdings_agg(date, scale):
    with db.connect() as c:
        rows = [dict(r) for r in c.execute(
            "SELECT code, stock_code, stock_name, qty FROM aetf_pcf WHERE date=?",
            (date,))]
    agg = {}
    for r in rows:
        a = agg.setdefault(r["stock_code"], {
            "name": r["stock_name"], "qty": 0.0, "funds": set()})
        q = (r["qty"] or 0) * scale.get(r["code"], 0.0)
        a["qty"] += q
        a["funds"].add(r["code"])
    return agg


def _px(date):
    with db.connect() as c:
        return {r["stock_code"]: r["close"] for r in c.execute(
            "SELECT stock_code, close FROM aetf_stock_daily WHERE date=?", (date,))}


def build_digest(date):
    funds = _funds()
    fmap = {f["code"]: f for f in funds}
    prev_d = _prev_date("aetf_daily", date)
    with db.connect() as c:
        daily = {r["code"]: dict(r) for r in c.execute(
            "SELECT * FROM aetf_daily WHERE date=?", (date,))}
        prev_daily = {r["code"]: dict(r) for r in c.execute(
            "SELECT * FROM aetf_daily WHERE date=?", (prev_d,))} if prev_d else {}
        idx = [dict(r) for r in c.execute(
            "SELECT date, idx_close FROM daily WHERE idx_close IS NOT NULL"
            " ORDER BY date DESC LIMIT 2")]
    if not daily:
        return None

    L = []
    L.append(f"# 主动 ETF 每日研判数据摘要 · {date}\n")

    # 市场对照
    if idx:
        s = f"上证综指 {idx[0]['idx_close']}"
        if len(idx) > 1 and idx[1]["idx_close"]:
            chg = (idx[0]["idx_close"] / idx[1]["idx_close"] - 1) * 100
            s += f"（{chg:+.2f}%）"
        L.append(f"## 市场对照\n{s}\n")

    # 篮子概览
    amt = sum(d["amount"] or 0 for d in daily.values())
    nf = [d["netflow_est"] for d in daily.values() if d["netflow_est"] is not None]
    pos = [d["position_est"] for d in daily.values() if d["position_est"] is not None]
    pnf = [d["netflow_est"] for d in prev_daily.values()
           if d["netflow_est"] is not None]
    L.append("## 篮子概览\n"
             f"- 有数据基金：{len(daily)}/{len(funds)}\n"
             f"- 合计成交额：{amt:.2f} 亿\n"
             f"- 合计净流入：{sum(nf):+.2f} 亿（{len(nf)} 只有效）"
             + (f"，前一交易日 {sum(pnf):+.2f} 亿" if pnf else "") + "\n"
             f"- 平均仓位：{(sum(pos)/len(pos)):.1f}%" if pos else "")
    L.append("")

    # 单基金明细
    L.append("## 单基金（按净流入排序）\n"
             "| 代码 | 名称 | 风格 | 涨跌% | 成交额(亿) | 净流入(亿) | 折溢价% | 仓位% | 份额变化(亿份) |")
    L.append("|---|---|---|---|---|---|---|---|---|")
    rows = []
    for code, d in daily.items():
        pd_ = prev_daily.get(code, {})
        pct = ((d["close"] / pd_["close"] - 1) * 100
               if d.get("close") and pd_.get("close") else None)
        sh_chg = ((d["shares"] - pd_["shares"]) / 1e8
                  if d.get("shares") is not None and pd_.get("shares") is not None
                  else None)
        rows.append((d.get("netflow_est") or 0, code, d, pct, sh_chg))
    rows.sort(key=lambda r: -r[0])
    for _, code, d, pct, sh_chg in rows:
        f = fmap.get(code, {})
        g = lambda v, n=2: f"{v:.{n}f}" if v is not None else "—"
        L.append(f"| {code} | {f.get('name','')} | {f.get('style') or '—'} | "
                 f"{g(pct)} | {g(d.get('amount'))} | {g(d.get('netflow_est'))} | "
                 f"{g(d.get('premium'))} | {g(d.get('position_est'),1)} | {g(sh_chg)} |")
    L.append("")

    # PCF 持仓变动（最近两个清单日）
    pcf_d = _prev_date("aetf_pcf", dt.date.max.isoformat())  # 最新清单日
    if pcf_d:
        pcf_prev = _prev_date("aetf_pcf", pcf_d)
        scale = _scale_map(pcf_d, funds)
        cur = _holdings_agg(pcf_d, scale)
        prev = _holdings_agg(pcf_prev, _scale_map(pcf_prev, funds)) if pcf_prev else {}
        px = _px(pcf_d)
        prev_px = _px(pcf_prev) if pcf_prev else {}
        px = {**prev_px, **px}  # 当日行情未落库时回退上一清单日价格
        L.append(f"## 持仓变动（PCF {pcf_d} vs {pcf_prev or '首期'}，"
                 f"按份额放大到基金层面）")
        diffs = []
        for sc, a in cur.items():
            pq = prev.get(sc, {}).get("qty", 0.0)
            p = px.get(sc) or 0
            dv = (a["qty"] - pq) * p / 1e8
            diffs.append((dv, sc, a["name"], len(a["funds"]),
                          len(prev.get(sc, {}).get("funds", set()))))
        gone = [(sc, a["name"], len(a["funds"]))
                for sc, a in prev.items() if sc not in cur]
        diffs.sort(key=lambda r: -abs(r[0]))
        L.append("\n增持/新进 Top10（亿元按最新价估）：")
        for dv, sc, name, nf_, pf in diffs[:10]:
            tag = "新进" if pf == 0 else f"{pf}→{nf_}只基金"
            L.append(f"- {name}({sc}) {dv:+.2f} 亿，{tag}")
        L.append("\n减持 Top10：")
        for dv, sc, name, nf_, pf in diffs[-10:]:
            if dv < 0:
                L.append(f"- {name}({sc}) {dv:+.2f} 亿，{nf_}只基金仍持有")
        if gone:
            L.append(f"\n清仓 {len(gone)} 只（前 10）："
                     + "、".join(f"{n}({s})" for s, n, _ in gone[:10]))
        L.append("")

    # 风格聚合
    by_style = {}
    for code, d in daily.items():
        st = (fmap.get(code, {}).get("style") or "未分类")
        a = by_style.setdefault(st, {"nf": 0.0, "n": 0, "pos": []})
        if d.get("netflow_est") is not None:
            a["nf"] += d["netflow_est"]
            a["n"] += 1
        if d.get("position_est") is not None:
            a["pos"].append(d["position_est"])
    L.append("## 风格维度")
    for st, a in sorted(by_style.items()):
        pos_s = f"，平均仓位 {sum(a['pos'])/len(a['pos']):.1f}%" if a["pos"] else ""
        L.append(f"- {st}：净流入 {a['nf']:+.2f} 亿（{a['n']} 只）{pos_s}")
    L.append("")
    return "\n".join(L)


def build_week(date):
    """本周（周一~date）的每日报告 + 周度市场摘要。"""
    d0 = dt.date.fromisoformat(date)
    monday = (d0 - dt.timedelta(days=d0.weekday())).isoformat()
    with db.connect() as c:
        reports = [dict(r) for r in c.execute(
            "SELECT date, content FROM aetf_report WHERE kind='daily'"
            " AND date>=? AND date<=? ORDER BY date", (monday, date))]
        idx = [dict(r) for r in c.execute(
            "SELECT date, idx_close FROM daily WHERE idx_close IS NOT NULL"
            " AND date>=? AND date<=? ORDER BY date", (monday, date))]
        flows = [dict(r) for r in c.execute(
            "SELECT date, SUM(netflow_est) nf, AVG(position_est) pos"
            " FROM aetf_daily WHERE date>=? AND date<=? GROUP BY date ORDER BY date",
            (monday, date))]
    L = [f"# 周复盘素材 · {monday} ~ {date}\n"]
    L.append("## 本周每日研判（含当时的后市预测，请逐条对照实际走势判对错）")
    if reports:
        for r in reports:
            L.append(f"\n### {r['date']}\n{r['content']}")
    else:
        L.append("（本周无每日报告）")
    L.append("\n## 本周实际走势")
    if idx:
        chg = (idx[-1]["idx_close"] / idx[0]["idx_close"] - 1) * 100 \
            if len(idx) > 1 and idx[0]["idx_close"] else 0
        L.append(f"上证综指：{idx[0]['idx_close']} → {idx[-1]['idx_close']}"
                 f"（{chg:+.2f}%）")
        L.append("逐日：" + "，".join(
            f"{r['date']} {r['idx_close']}" for r in idx))
    if flows:
        L.append("\n主动 ETF 篮子：")
        for r in flows:
            nf = f"{r['nf']:+.2f}亿" if r["nf"] is not None else "—"
            pos = f"{r['pos']:.1f}%" if r["pos"] is not None else "—"
            L.append(f"- {r['date']}：净流入 {nf}，平均仓位 {pos}")
    return "\n".join(L)


def save_report(date, kind, content, digest=None):
    with db.connect() as c:
        c.execute(
            "INSERT INTO aetf_report(date, kind, content, digest, created_at)"
            " VALUES(?,?,?,?,?)"
            " ON CONFLICT(date, kind) DO UPDATE SET"
            " content=excluded.content, digest=excluded.digest,"
            " created_at=excluded.created_at",
            (date, kind, content, digest,
             dt.datetime.now().isoformat(timespec="seconds")))
    print(f"已保存 {kind} 报告 {date}（{len(content)} 字）")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--digest", action="store_true")
    ap.add_argument("--week", action="store_true")
    ap.add_argument("--save", action="store_true")
    ap.add_argument("--kind", default="daily")
    ap.add_argument("--date", default=None)
    args = ap.parse_args()

    date = args.date or _latest_date()
    if args.digest:
        if not date:
            sys.exit(3)
        out = build_digest(date)
        if out is None:
            sys.exit(3)  # 非交易日/无数据：调用方静默退出
        print(out)
    elif args.week:
        if not date:
            sys.exit(3)
        print(build_week(date))
    elif args.save:
        content = sys.stdin.read().strip()
        if not content:
            print("错误：stdin 为空", file=sys.stderr)
            sys.exit(1)
        save_report(date, args.kind, content)


if __name__ == "__main__":
    main()
