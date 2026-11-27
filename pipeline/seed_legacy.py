"""把原站种子数据（legacy_data.js + legacy_cumdays.json）导入 SQLite。

导入内容：
- daily：dailyData（2023-10-09 ~ 2026-11-04 篮子成交额/官方申赎净流入/上证综指）
- minute_bars：legacy_cumdays.json 是「累计成交额」序列，逐日差分还原分钟 bars
  （种子无逐分钟指数点位，idx_close 留空）
- broad_daily：broadData（2026-01-05 起全市场宽基分类净流入）
- meta：原站放量日名单（cmpData.support，仅作校验参考）、种子截止日期
"""
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import db

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SEED_DIR = os.path.join(ROOT, "data", "seed")


def load_islands():
    # legacy_islands.json 由 js2json.js 从 legacy_data.js 转换生成（JS 对象字面量 → JSON）
    return json.load(open(os.path.join(SEED_DIR, "legacy_islands.json"), encoding="utf-8"))


def main():
    db.init()
    isl = load_islands()
    daily = isl["dailyData"]
    n = len(daily["dates"])
    with db.connect() as c:
        for i in range(n):
            nf = daily["netflow"][i] if i < len(daily["netflow"]) else None
            c.execute(
                "INSERT OR REPLACE INTO daily(date, amount, netflow, netflow_source, idx_close)"
                " VALUES (?,?,?,?,?)",
                (daily["dates"][i], daily["amount"][i], nf,
                 "official" if nf is not None else None, daily["idx"][i]),
            )
        # 分钟累计线 → 差分成分钟 bars。
        # 横轴 = 原站 fullAxis() 的 241 槽：09:30~11:30（121 点）+ 13:01~15:00（120 点）。
        # （typData.slots 有 242 个点，与 cumdays 的 241 值不一致，不能用它对齐）
        cumdays = json.load(open(os.path.join(SEED_DIR, "legacy_cumdays.json"), encoding="utf-8"))
        slots = []
        for start, count in (("09:30", 121), ("13:01", 120)):
            hh, mm = int(start[:2]), int(start[3:])
            for _ in range(count):
                slots.append(f"{hh:02d}:{mm:02d}")
                mm += 1
                if mm == 60:
                    hh, mm = hh + 1, 0
        nslots = len(slots)
        assert nslots == 241
        nbars = 0
        for date, cum in cumdays.items():
            if len(cum) != nslots:
                continue
            prev = 0.0
            for slot, cv in zip(slots, cum):
                if cv is None:
                    continue
                bar = round(cv - prev, 4)
                prev = cv
                c.execute(
                    "INSERT OR REPLACE INTO minute_bars(date, slot, amount, idx_close)"
                    " VALUES (?,?,?,NULL)",
                    (date, slot, bar),
                )
                nbars += 1
        # 全市场宽基分类净流入
        br = isl["broadData"]
        for i, date in enumerate(br["dates"]):
            for cat in br["cats"]:
                v = br["series"][cat][i]
                if v is not None:
                    c.execute(
                        "INSERT OR REPLACE INTO broad_daily(date, cat, netflow) VALUES (?,?,?)",
                        (date, cat, v),
                    )
    db.set_meta("seed_daily_through", daily["dates"][-1])
    db.set_meta("seed_cumdays_through", sorted(cumdays.keys())[-1])
    db.set_meta("legacy_support_days", [s["date"] for s in isl["cmpData"]["support"]])
    db.set_meta("legacy_excluded_ranges", isl["cmpData"].get("excluded"))
    print(f"daily: {n} 行（{daily['dates'][0]} ~ {daily['dates'][-1]}）")
    print(f"minute_bars: {nbars} 行（{len(cumdays)} 天）")
    print(f"broad_daily: {len(br['dates'])} 天 × {len(br['cats'])} 类")


if __name__ == "__main__":
    main()
