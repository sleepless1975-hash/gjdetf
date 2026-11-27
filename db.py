"""SQLite 存储层。所有金额单位：亿元；份额单位：份。"""
import json
import os
import sqlite3

ROOT = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(ROOT, "data", "gjdetf.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS daily (
  date TEXT PRIMARY KEY,          -- YYYY-MM-DD
  amount REAL,                    -- 20 只篮子当日成交额合计（亿）
  netflow REAL,                   -- 当日净流入（亿），NULL=尚未公布/未估算
  netflow_source TEXT,            -- 'official'(Choice 种子) | 'est'(份额估算)
  idx_close REAL                  -- 上证综指收盘
);
CREATE TABLE IF NOT EXISTS etf_daily (
  date TEXT, code TEXT,
  close REAL, volume REAL,        -- 成交量（手/股，按东财口径原样存）
  amount REAL,                    -- 成交额（亿）
  shares REAL,                    -- 当日总份额（份）
  netflow_est REAL,               -- 单只估算净流入（亿）
  PRIMARY KEY (date, code)
);
CREATE TABLE IF NOT EXISTS minute_bars (
  date TEXT, slot TEXT,           -- slot: 'HH:MM'
  amount REAL,                    -- 该分钟篮子成交额合计（亿）
  idx_close REAL,                 -- 上证综指该分钟点位（可空）
  PRIMARY KEY (date, slot)
);
CREATE TABLE IF NOT EXISTS broad_daily (
  date TEXT, cat TEXT,
  netflow REAL,                   -- 该类宽基 ETF 当日净流入（亿）
  PRIMARY KEY (date, cat)
);
CREATE TABLE IF NOT EXISTS mkt_daily (
  date TEXT, code TEXT, m INTEGER,
  name TEXT,
  close REAL, volume REAL,        -- 成交量（手）
  amount REAL,                    -- 成交额（亿）
  shares REAL,                    -- 总份额（份）
  PRIMARY KEY (date, code)
);
CREATE TABLE IF NOT EXISTS meta (
  key TEXT PRIMARY KEY,
  value TEXT
);
-- ===== 主动 ETF 看板（aetf_ 前缀） =====
CREATE TABLE IF NOT EXISTS aetf_fund (
  code TEXT PRIMARY KEY,
  m INTEGER,                      -- 1=上交所, 0=深交所
  name TEXT,                      -- 场内简称
  full_name TEXT,
  company TEXT,                   -- 基金公司
  managers TEXT,                  -- json: [{name, since}]
  style TEXT,                     -- 成长 | 价值 | 红利 | 质量 | 宽基（按业绩基准，量化另标）
  benchmark TEXT,                 -- 业绩比较基准（基金合同口径）
  cr_unit REAL,                   -- 最小申赎单位（份）
  list_date TEXT,
  first_seen TEXT,                -- 首次被名单发现日期
  last_seen TEXT,                 -- 最近一次在名单中出现日期
  status TEXT                     -- new | active | suspended
);
CREATE TABLE IF NOT EXISTS aetf_pcf_head (
  date TEXT, code TEXT,
  cr_unit REAL,                   -- 最小申赎单位（份）
  nav REAL,                       -- T-1 份额净值
  nav_per_cu REAL,                -- 最小申赎单位净值（T-1）
  pre_cash REAL,                  -- T-1 现金差额
  est_cash REAL,                  -- T 日预估现金
  max_cash_ratio REAL,
  creation_limit REAL,            -- 申购上限（份）
  redemption_limit REAL,          -- 赎回上限（份）
  source TEXT,                    -- 'sse' | 公司适配器 key
  PRIMARY KEY (date, code)
);
CREATE TABLE IF NOT EXISTS aetf_pcf (
  date TEXT, code TEXT,
  stock_code TEXT, stock_name TEXT,
  qty REAL,                       -- 每最小申赎单位对应股数
  sub_flag TEXT,                  -- 现金替代标志（原文）
  sub_cash REAL,                  -- 替代金额
  prem_rate REAL,                 -- 申购现金替代溢价比例
  disc_rate REAL,                 -- 赎回现金替代折价比例
  PRIMARY KEY (date, code, stock_code)
);
CREATE TABLE IF NOT EXISTS aetf_daily (
  date TEXT, code TEXT,
  close REAL, volume REAL,        -- 成交量（手）
  amount REAL,                    -- 成交额（亿）
  nav REAL, premium REAL,         -- 净值 / 折溢价(%)
  shares REAL,                    -- 总份额（份），交易所官方优先
  netflow_est REAL,               -- 估算净流入（亿）
  position_est REAL,              -- 估算仓位（PCF 市值 ÷ 单位净值口径）
  PRIMARY KEY (date, code)
);
CREATE TABLE IF NOT EXISTS aetf_stock_daily (
  date TEXT, stock_code TEXT,
  close REAL, pct REAL,
  amount REAL,                    -- 成交额（亿）
  PRIMARY KEY (date, stock_code)
);
CREATE TABLE IF NOT EXISTS aetf_stock_info (
  stock_code TEXT PRIMARY KEY,
  stock_name TEXT,
  industry TEXT                   -- 东财 f100 行业板块，惰性补充
);
CREATE TABLE IF NOT EXISTS aetf_event (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  date TEXT, code TEXT,           -- code 可空 = 篮子级事件
  type TEXT,                      -- discovered/listed/manager_change/big_inflow/...
  detail TEXT                     -- json
);
CREATE TABLE IF NOT EXISTS aetf_check (
  date TEXT, code TEXT, check_name TEXT,
  expected REAL, actual REAL, diff_pct REAL,
  ok INTEGER,
  PRIMARY KEY (date, code, check_name)
);
CREATE TABLE IF NOT EXISTS aetf_report (
  date TEXT, kind TEXT,             -- kind: daily | weekly | strategy
  content TEXT,                     -- 研判/复盘正文（markdown）
  digest TEXT,                      -- 生成依据的数据摘要（json，可空）
  created_at TEXT,
  PRIMARY KEY (date, kind)
);
CREATE TABLE IF NOT EXISTS aetf_diff (
  date TEXT NOT NULL,               -- PCF 日
  prev_date TEXT,                   -- 对比的上一 PCF 日
  stock_code TEXT NOT NULL,
  stock_name TEXT,
  kind TEXT NOT NULL,               -- new/up/down/out
  funds INTEGER, prev_funds INTEGER,
  qty REAL, prev_qty REAL,          -- 放大到基金层面的合计股数
  value_chg REAL,                   -- 市值变动（亿元）
  PRIMARY KEY (date, stock_code)
);
"""

def connect():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn

def init():
    with connect() as c:
        c.executescript(SCHEMA)
        # 轻迁移：老库补列（SQLite 的 CREATE TABLE IF NOT EXISTS 不会加列）
        for table, col, typ in (("etf_daily", "nav", "REAL"),
                                ("etf_daily", "premium", "REAL"),
                                ("daily", "tail_ratio", "REAL"),
                                ("aetf_fund", "benchmark", "TEXT")):
            cols = {r["name"] for r in c.execute(f"PRAGMA table_info({table})")}
            if col not in cols:
                c.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ}")

def get_meta(key, default=None):
    with connect() as c:
        row = c.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        if not row:
            return default
        try:
            return json.loads(row["value"])
        except (json.JSONDecodeError, TypeError):
            return row["value"]

def set_meta(key, value):
    with connect() as c:
        c.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)",
                  (key, value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)))

def config():
    with open(os.path.join(ROOT, "config.json"), encoding="utf-8") as f:
        return json.load(f)
