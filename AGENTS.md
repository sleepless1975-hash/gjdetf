# GjdEtf 国家队 ETF 监视看板

Flask 服务（127.0.0.1:8899，launchd `com.gjdetf.server` 常驻）+ SQLite（`data/gjdetf.db`）+
日更管线（launchd `com.gjdetf.daily`，每天 08:45 / 15:35 / 20:05 / 21:40 跑 `pipeline/daily_update.py`；
其中 08:45 早盘前任务负责把前一交易日 T+1 定稿的交易所官方份额落库，保证开盘前可见前日净流入）。
前端为 `static/` 三件套（原生 JS + 本地 echarts）。服务重启：
`launchctl kickstart -k gui/$(id -u)/com.gjdetf.server`。日志：`data/server.log`、`data/daily_update.log`。

## 第一原则：关键数据必须多方交叉验证

用户明确要求：**任何关键数据（成交额、份额、净流入）都要多方交叉验证，不能只信单一源。**

- 每次新增/切换数据源时，先用「份额×价格≈总市值」「分钟聚合≈快照成交额」这类恒等式做自校准。
- 同一指标存在两个以上来源时（如份额：交易所官方 vs 东财 f84 vs 腾讯），必须对齐口径后再用：
  本项目已实测**行情快照份额（东财 f84 / 腾讯第 73 字段）比交易所清算口径滞后 T+1~T+2**，
  直接用会把单日净流入归属错一天。
- 发现数据可疑（如相邻两日逐只完全相等）时，先怀疑污染/串档，查清链路再修，修完用独立源复核。

## 数据源地图（按可靠性排序）

| 数据 | 首选 | 备用 1 | 备用 2 | 备注 |
|---|---|---|---|---|
| ETF 份额 | 交易所官方按日归档：沪市 `em.sse_etf_shares(date)`（整表）、深市 `em.szse_fund_shares(code, start, end)` | 东财 f84（`em.fund_shares`） | 腾讯快照份额字段 | 官方 T 日晚间发布（深市 T+1 早为准）；快照口径滞后 T+1~T+2 |
| 日 K / 分钟线 | 东财 push2his | 新浪（日 K 无成交额字段） | — | 东财按 TLS/HTTP 指纹间歇封锁 python-requests，`em._get` 已做 requests→curl 双通道 |
| 成交额快照 | 东财 ulist（f124 带日期） | 腾讯 qt.gtimg.cn | 新浪 hq | 快照补成交额必须校验快照日期==目标日期 |
| 全市场 ETF 名单 | 东财 clist | 库里最近 mkt_daily 名单 + 腾讯行情 | — | clist 缺数据标的可能返回 "-" 字符串，用 `_num()` 清洗 |
| ETF 净值 | 东财 fund.eastmoney.com pingzhongdata（独立域名，不受 push2 封锁影响） | — | — | |

历史教训（不要再犯）：
- 2026-11-13 快照兜底未校验日期，把当日行情写进了历史日期（已加 f124/日期双保险）。
- 快照份额滞后未校准，导致估算段单日净流入错位一天；2026-11-18 已接入交易所官方
  份额并用 `pipeline/backfill_official_shares.py` 重算 11-05~11-17（幂等，可重跑）。

## 主动 ETF 看板（/active，2026-11-23 上线）

盯住首批 18 只主动管理 ETF（沪市 581000-581090 九只 + 深市 158900-158909 九只，无 158904）
及后续新发。新表均带 `aetf_` 前缀（基金档案/PCF头/PCF成分/日度/重仓股行情/事件流/校验日志）。
管线 `pipeline/aetf_update.py`（幂等），调度：launchd `com.gjdetf.aetf` 交易日 08:45 抓 PCF
（清单 8:30 发布、基于 T-1 持仓），15:35/20:05 随日更跑日度行情/份额。

### 主动 ETF 数据源地图（按可靠性排序）

| 数据 | 首选 | 备用 | 备注 |
|---|---|---|---|
| 沪市主动名单 | 上交所 `sqlId=COMMON_SSE_PL_ETFGGSGSHQD_L&ETF_AP_TYPE=1` | clist 名称含「主动」 | 官方列表含基金公司/净值/最新清单日 |
| 深市主动名单 | SZSE `scsj_fund_jjgm` 整表扫「主动」（**T+1 早间才更新**，当日查不到退前一交易日；全表约 40 页，页间须 ≥0.4s 否则限流 rc=52） | clist | 新基金上市次日才出现 |
| 沪市 PCF | 成分 `sqlId=COMMON_SSE_CP_JJLB_ETFJJGK_GGSGSHQD_COMPONENT_C&FUNDID2=<code>` + 头部 XML `query.sse.com.cn/etfDownload/downloadETF2Bulletin.do?fundCode=<code>` | — | 官方权威 |
| 深市 PCF | 基金公司官网适配器 `pipeline/aetf_pcf/`（深交所官网不发结构化 PCF） | ft.tech 网关 `/api/v2/market/data/etf-pcf/etf-pcfs`（需付费 API key，环境变量 `FTSHARE_API_KEY`，基础版套餐） | 适配器按基金公司路由；抓不到记 pcf_missing 事件不阻塞；头部日期一律归一化为 YYYY-MM-DD（aetf_update.szse_pcf 统一处理） |
| 基金公司/经理/风格 | fundf10 `jbgk_<code>.html` / `jjjl_<code>.html` | — | 有限流（514），间隔 ≥1.5s，失败重试 |
| ETF 风格分类 | jbgk 页**业绩比较基准**（基金合同口径）：红利/价值/成长/质量关键词→对应风格，其余有基准→宽基，无基准按名称兜底，名称含「量化」追加标注 | — | 不用主观/量化二分；风格语义以合同基准为准 |
| PCF 自校准 | Σ(成分股数×昨收f18)+预估现金 ≈ nav_per_cu，偏差>1% 写 aetf_check | — | 昨收用 ulist f18（与 PCF 的 T-1 口径对齐） |

口径备忘：基金层面股数 = PCF每单位股数 ×（当日总份额÷最小申赎单位）；
仓位估算 = Σ(成分×价) ÷ nav_per_cu（≈56% 均值与新闻交叉验证过）；
份额/净流入与国家队篮子同口径（交易所官方优先）。
重仓股榜支持按单只 ETF 过滤（`/api/aetf/holdings/top?code=`，导出 CSV 同参数）。
持仓变动（新进/增持/减持/清仓）**持久化在 `aetf_diff` 表**（2026-11-27 起）：
`--pcf` 早间入库冻结当日口径，`--daily` 收盘后按最新份额/股价重算刷新（均幂等）；
回填 `pipeline/aetf_update.py --diff-backfill`。接口 `/api/aetf/holdings/diff?date=`
优先读持久化（source=persisted），无记录实时重算兜底（source=live）；前端第三部分有日期下拉查历史。
深市适配器实况（2026-11-25 全量实测，17/18 入库）：
- 已完成 8 家：南方 nffund（POST nfwebApi）、富国 fullgoal（ws-business-server 两个 GET）、
  大成 dcfund（thinkive 网关 `POST /servlet/json funcNo=742020`，必须带 X-Requested-With）、
  鹏华 phfund（`POST /web/fundDetail/getEtfPcfDiclsRecord`，附带官方 XML filePath 可交叉验证）、
  工银 icbccs（静态 JSON `/gyrx-file/json/getRedeem/{code}.json`，域名 307 跳 icbcubs 需跟随）、
  华宝 fsfund（api.fsfund.com 动态签名：getSignKey 取密钥 + 参数排序拼串 + `key=` 后缀 MD5）、
  国泰 gtfund（cochin 网关 `POST /Etrade/Public/cochin/info.etf`，WAF 首跳 307 种 C3VK cookie 需原样重发）、
  建信 ccbfund（`GET /website/v1/api/fund/etf`，附带官方 XML 路径可交叉验证）。
- 待做 1 家：天弘 thfund（www.thfund.com.cn 全站阿里云 WAF acw_sc__v2 JS 质询，
  50 位 arg1 变体，置换表在加密 blob 里，node vm 沙箱执行未成；PCF 暂记 pcf_missing）。
- 各家 159900「申赎现金」汇总行与 qty≤0 行不入成分；sub_flag 口径各家不同
  （数字标志/中文文案并存），展示层不做语义假设。

### 每日研判与周末复盘（2026-11-24 上线）

- `pipeline/aetf_report.py`：`--digest`（当日数据摘要，非交易日退出码 3）/ `--week`（周复盘素材）/
  `--save --kind daily|weekly|strategy --date D`（stdin 入库 `aetf_report` 表，幂等）。
- 正文由 kimi 无头模式（`kimi -p`）撰写，工作指令在 `pipeline/prompts/daily_report.md` /
  `weekly_review.md`；包装脚本 `pipeline/run_daily_report.sh` / `run_weekly_review.sh`
  （plist 里严禁内嵌 `$(...)`——heredoc 会在安装时展开，只能调脚本）。
- 调度：`com.gjdetf.report`（周一~周五 20:22，避开 20:05 日更链写库窗口）、
  `com.gjdetf.review`（周六 10:07，对照预测命中率并更新 `data/aetf_strategy.md`，
  策略历史版本以 `kind=strategy` 快照入库）。日志 `data/report.log`。
- 报告含「可证伪观察点」，复盘逐条判对错并统计累计命中率；判错要诚实。
- 接口：`/api/aetf/reports`、`/api/aetf/strategy`；前端第八部分（active.html）。
- `/api/tasks`（2026-11-27 上线）汇总全部定时任务健康度（日更/主动ETF管线读 meta，
  报告/复盘读 `aetf_report` 表，Web 服务以 API 响应即活）；状态 ok/fail/stale/unknown，
  盘前窗口（≈09:30 前）对 stale/unknown 输出 alerts。**两个看板的任务各自独立**：
  任务带 `board` 字段（gjd / aetf / both），接口用 `?board=gjd|aetf` 过滤，
  主页只显示 gjd+both，/active 只显示 aetf+both。注意：开盘前行情源没有当日数据，
  `phase()` 会报 offday，盘前判定用「工作日 + 最近已知交易日距今 ≤5 天」近似
  （`_likely_trading_today`）。任务宽限 `TASK_GRACE_MIN=15` 只决定「到点多久算该跑完」，
  比对 run_at 时用原始到点时刻（run_at 记的是任务开始时间）。

## 数据口径备忘

- 篮子 20 只 ETF 名单在 `config.json`（`m` 字段是**整数** 0/1，不是字符串）。
- 阈值：放量 100 亿、反向放量（出货强信号）-100 亿、赎回监控线 -50 亿，均在 config.json 可调。
- `daily.netflow_source`：`official`（种子段 ≤2026-11-04，来自原站 Choice 申赎口径）/
  `est`（份额估算段）。种子段不可改。
- 深交所官方份额单位是万份（×1e4 换算），上交所 TOT_VOL 同为万份。
