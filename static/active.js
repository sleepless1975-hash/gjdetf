/* 主动 ETF 看板 */
const $ = id => document.getElementById(id);
const fmt = (v, d = 2) => v === null || v === undefined || isNaN(v) ? "—" : Number(v).toFixed(d);
const fmtInt = v => v === null || v === undefined ? "—" : Math.round(v).toLocaleString();
const cls = v => v > 0 ? "up" : v < 0 ? "down" : "";

let FUND_LIST = [];
let TOP_DATA = null;

async function jget(url) {
  const r = await fetch(url);
  if (!r.ok) throw new Error(url + " " + r.status);
  return r.json();
}

/* ---------- 统一表格组件：序号列 + 超页折叠 + 表头排序 ----------
   cols: [{k, label, num?, render?(row)->html, sortVal?(row)->number|string, cls?(row)->class}]
   opts: {sortKey, pageSize=10, rowClick?(row)}                                   */
const TBL = {};
function renderTable(id, cols, rows, opts = {}) {
  const el = $(id);
  if (!el) return;
  const st = TBL[id] || (TBL[id] = { key: opts.sortKey || null, desc: true, expanded: false });
  const pageSize = opts.pageSize || 10;
  let data = [...rows];
  if (st.key) {
    const col = cols.find(c => c.k === st.key);
    const get = (col && col.sortVal) || (r => r[st.key]);
    data.sort((a, b) => {
      const va = get(a), vb = get(b);
      if (va === null || va === undefined) return 1;
      if (vb === null || vb === undefined) return -1;
      const c = typeof va === "string" ? va.localeCompare(vb, "zh") : va - vb;
      return st.desc ? -c : c;
    });
  }
  const total = data.length;
  const show = total > pageSize && !st.expanded ? data.slice(0, pageSize) : data;
  const arrow = k => st.key === k ? (st.desc ? " ▼" : " ▲") : "";
  const span = cols.length + 1;
  el.innerHTML = `<div class="tscroll"><table>
    <thead><tr><th class="num" style="width:36px">#</th>${cols.map(c =>
      `<th data-k="${c.k}" class="${c.num ? "num" : ""}">${c.label}${arrow(c.k)}</th>`).join("")}
    </tr></thead><tbody>${show.map((r, i) =>
      `<tr data-i="${i}"${opts.rowClick ? ' class="link"' : ""}>
      <td class="num rowno">${i + 1}</td>${cols.map(c =>
        `<td class="${c.num ? "num" : ""}${c.cls ? " " + (c.cls(r) || "") : ""}">${c.render ? c.render(r) : (r[c.k] ?? "—")}</td>`).join("")}
    </tr>`).join("")}
    ${total === 0 ? `<tr class="empty-row"><td colspan="${span}">无数据</td></tr>` : ""}
    ${total > pageSize ? `<tr class="expand-row"><td colspan="${span}">${st.expanded ? "收起 ▴" : `展开全部 ${total} 行 ▾`}</td></tr>` : ""}
    </tbody></table></div>`;
  el.querySelectorAll("th[data-k]").forEach(th => th.addEventListener("click", () => {
    const k = th.dataset.k;
    if (st.key === k) st.desc = !st.desc; else { st.key = k; st.desc = true; }
    renderTable(id, cols, rows, opts);
  }));
  const ex = el.querySelector(".expand-row");
  if (ex) ex.addEventListener("click", () => {
    st.expanded = !st.expanded;
    renderTable(id, cols, rows, opts);
  });
  if (opts.rowClick) el.querySelectorAll("tbody tr[data-i]").forEach(tr =>
    tr.addEventListener("click", () => opts.rowClick(show[+tr.dataset.i])));
}

/* ---------- 状态条 ---------- */
async function loadStatus() {
  const s = await jget("/api/aetf/status");
  $("tagFunds").textContent = `基金数：${s.funds}（深市缺PCF ${s.szsePcfMissing}）`;
  $("tagPcf").textContent = `PCF：${s.pcfThrough || "—"}`;
  $("tagDaily").textContent = `日度：${s.dailyThrough || "—"}`;
  const p = s.pipeline || {};
  $("tagPipe").textContent = `管线：${p.ok ? "OK" : "异常"} ${p.run_at || ""}`;
  if (s.badChecks > 0) {
    const t = $("tagHealth");
    t.style.display = "";
    t.textContent = `⚠ 数据校验未通过 ${s.badChecks} 项`;
  }
}

/* ---------- ① 总览 ---------- */
const FUND_COLS = [
  { k: "code", label: "代码",
    render: f => f.code + (f.status === "new" ? ' <span class="badge">NEW</span>' : "") },
  { k: "name", label: "名称", render: f => f.name || "—" },
  { k: "company", label: "基金公司", render: f => f.company || "—" },
  { k: "mgr", label: "基金经理", sortVal: f => (f.managers || []).join(""),
    render: f => (f.managers || []).join("、") || "—" },
  { k: "style", label: "风格", render: f => f.style || "—" },
  { k: "price", label: "最新价", num: 1, sortVal: f => f.price ?? f.close,
    render: f => fmt(f.price ?? f.close, 3) },
  { k: "pct", label: "涨跌幅%", num: 1, cls: f => cls(f.pct), render: f => fmt(f.pct) },
  { k: "liveAmount", label: "成交额(亿)", num: 1, sortVal: f => f.liveAmount || f.amount,
    render: f => fmt(f.liveAmount || f.amount) },
  { k: "netflow", label: "净流入(亿)", num: 1, cls: f => cls(f.netflow), render: f => fmt(f.netflow) },
  { k: "premium", label: "折溢价%", num: 1, render: f => fmt(f.premium) },
  { k: "position", label: "仓位%", num: 1, render: f => fmt(f.position, 1) },
  { k: "hasPcf", label: "PCF", sortVal: f => f.hasPcf ? 1 : 0, render: f => f.hasPcf ? "✓" : "—" },
];

async function loadList() {
  const d = await jget("/api/aetf/list");
  FUND_LIST = d.list;
  renderTable("tblFunds", FUND_COLS, FUND_LIST, {
    sortKey: "liveAmount",
    rowClick: f => {
      $("fundSel").value = f.code;
      loadFund(f.code);
      location.hash = "#pFund";
    },
  });
  const sel = $("fundSel");
  sel.innerHTML = FUND_LIST.map(f =>
    `<option value="${f.code}">${f.code} ${f.name}</option>`).join("");
  const tsel = $("topFundSel");
  tsel.innerHTML = '<option value="">全部 ETF 合计</option>' +
    FUND_LIST.map(f =>
      `<option value="${f.code}">${f.code} ${f.name}${f.hasPcf ? "" : "（无PCF）"}</option>`).join("");
}

/* ---------- ② 重仓股 ---------- */
const TOP_COLS = [
  { k: "stock", label: "股票代码" },
  { k: "name", label: "名称", render: r => r.name || "—" },
  { k: "funds", label: "持有基金数", num: 1 },
  { k: "qty", label: "合计持股(万股)", num: 1, render: r => fmt(r.qty / 1e4, 0) },
  { k: "price", label: "现价", num: 1, render: r => fmt(r.price) },
  { k: "value", label: "合计市值(亿)", num: 1, render: r => fmt(r.value, 3) },
  { k: "chg", label: "较上期变动(亿)", num: 1, cls: r => cls(r.chg),
    render: r => r.chg === null ? "—" : fmt(r.chg, 3) },
];

async function loadTop() {
  const code = $("topFundSel").value;
  const url = "/api/aetf/holdings/top?n=200" + (code ? `&code=${code}` : "");
  TOP_DATA = await jget(url);
  const fname = code ? (FUND_LIST.find(f => f.code === code) || {}).name : null;
  $("topTitle").textContent =
    `重仓股榜${fname ? ` · ${fname}` : ""}（PCF ${TOP_DATA.date}，对比 ${TOP_DATA.prevDate || "—"}）`;
  $("topCsvLink").href = "/api/aetf/export/holdings_top.csv" + (code ? `?code=${code}` : "");
  renderTable("tblTop", TOP_COLS, TOP_DATA.list || [], {
    sortKey: "value", rowClick: r => openStockDrawer(r.stock),
  });
}
$("topFundSel").addEventListener("change", loadTop);

/* ---------- ③ 持仓变动 ---------- */
const DIFF_COLS = [
  { k: "name", label: "名称", sortVal: r => r.name || r.stock, render: r => r.name || r.stock },
  { k: "funds", label: "基金数", num: 1 },
  { k: "valueChg", label: "市值变动(亿)", num: 1, sortVal: r => Math.abs(r.valueChg || 0),
    cls: r => cls(r.valueChg), render: r => fmt(r.valueChg, 3) },
];

async function loadDiff(date) {
  const d = await jget("/api/aetf/holdings/diff" + (date ? `?date=${date}` : ""));
  const sel = $("diffDateSel");
  if (!sel.options.length && d.dates) {
    sel.innerHTML = [...d.dates].reverse()
      .map(x => `<option value="${x}">${x}</option>`).join("");
    sel.addEventListener("change", () => loadDiff(sel.value));
  }
  sel.value = d.date;
  $("diffSub").textContent =
    `PCF ${d.date} vs ${d.prevDate || "（首期，全部为「新进」）"}` +
    (d.source === "live" ? "（实时重算）" : "") +
    "（点击个股查看基金明细）";
  const rc = r => openStockDrawer(r.stock, d.date);
  renderTable("tblDiffNew", DIFF_COLS, d.new || [], { sortKey: "valueChg", rowClick: rc });
  renderTable("tblDiffUp", DIFF_COLS, d.up || [], { sortKey: "valueChg", rowClick: rc });
  renderTable("tblDiffDown", DIFF_COLS, d.down || [], { sortKey: "valueChg", rowClick: rc });
  renderTable("tblDiffOut", DIFF_COLS, d.out || [], { sortKey: "valueChg", rowClick: rc });
}

/* ---------- ④ 单基金透视 ---------- */
let fundChart = null;
const PCF_COLS = [
  { k: "stock_code", label: "股票代码" },
  { k: "stock_name", label: "名称", render: r => r.stock_name || "—" },
  { k: "qty", label: "股数(每单位)", num: 1, render: r => fmtInt(r.qty) },
  { k: "price", label: "现价", num: 1, render: r => fmt(r.price) },
  { k: "value", label: "市值(元/单位)", num: 1, render: r => fmtInt(r.value) },
  { k: "sub_flag", label: "替代标志", render: r => r.sub_flag || "—" },
  { k: "diff", label: "较上期",
    render: r => ({ new: "新进", up: "增持", down: "减持" }[r.diff] || "") },
];

async function loadFund(code) {
  const [f, h] = await Promise.all([
    jget(`/api/aetf/fund/${code}`), jget(`/api/aetf/holdings/${code}`)]);
  const fd = f.fund;
  $("fundInfo").textContent =
    `${fd.code} ${fd.name} ｜ ${fd.company || "—"} ｜ 经理：${(fd.managers || []).map(m => m.name).join("、") || "—"} ｜ 风格：${fd.style || "—"}`;
  if (h.head) {
    const hd = h.head;
    $("fundHead").textContent =
      `PCF ${h.date}（对比 ${h.prevDate || "—"}）：最小申赎单位 ${fmtInt(hd.cr_unit)} 份，` +
      `单位净值 ${fmt(hd.nav, 4)}，单位组合净值 ${fmtInt(hd.nav_per_cu)} 元，` +
      `预估现金 ${fmtInt(hd.est_cash)} 元，现金比例上限 ${hd.max_cash_ratio ?? "—"}，` +
      `申购上限 ${hd.creation_limit ? fmtInt(hd.creation_limit / 1e8) + " 亿份" : "—"}，` +
      `赎回上限 ${hd.redemption_limit ? fmtInt(hd.redemption_limit / 1e8) + " 亿份" : "—"}`;
  } else {
    $("fundHead").textContent = "PCF 未入库（深市适配中或当日未发布）";
  }
  renderTable("tblPcf", PCF_COLS, h.list || [], { sortKey: "value" });
  // 日度：收盘价 + 折溢价 + 仓位
  const ds = f.daily || [];
  const dates = ds.map(r => r.date);
  const opt = {
    tooltip: { trigger: "axis" },
    legend: { data: ["收盘价", "折溢价%", "仓位%"] },
    grid: [{ left: 50, right: 50, top: 40, height: "55%" },
           { left: 50, right: 50, top: "72%", height: "20%" }],
    xAxis: [{ type: "category", data: dates },
            { type: "category", data: dates, gridIndex: 1, show: false }],
    yAxis: [{ scale: true }, { gridIndex: 1, scale: true }],
    series: [
      { name: "收盘价", type: "line", data: ds.map(r => r.close), showSymbol: true },
      { name: "折溢价%", type: "bar", xAxisIndex: 1, yAxisIndex: 1,
        data: ds.map(r => r.premium) },
      { name: "仓位%", type: "line", xAxisIndex: 1, yAxisIndex: 1,
        data: ds.map(r => r.position_est) },
    ],
  };
  fundChart = fundChart || echarts.init($("chartFundDaily"));
  fundChart.setOption(opt, true);
}

$("fundSel").addEventListener("change", e => loadFund(e.target.value));

/* ---------- ⑤ 资金与仓位 ---------- */
async function loadFlow() {
  const d = await jget("/api/aetf/basket");
  const opt1 = {
    tooltip: { trigger: "axis" },
    legend: { data: ["成交额(亿)", "净流入(亿)"] },
    grid: { left: 50, right: 30, top: 40 },
    xAxis: { type: "category", data: d.dates },
    yAxis: { scale: true },
    series: [
      { name: "成交额(亿)", type: "bar", data: d.amount,
        itemStyle: { color: "#7aa2f7" } },
      { name: "净流入(亿)", type: "bar", data: d.netflow,
        itemStyle: { color: p => p.value >= 0 ? "#e06c75" : "#3fb950" } },
    ],
  };
  echarts.init($("chartFlow")).setOption(opt1);
  const opt2 = {
    tooltip: { trigger: "axis" },
    grid: { left: 50, right: 30, top: 40 },
    xAxis: { type: "category", data: d.dates },
    yAxis: { scale: true, max: 100, name: "平均仓位%" },
    series: [{ type: "line", data: d.position, areaStyle: { opacity: 0.2 },
               markLine: { data: [{ yAxis: 80, label: { formatter: "合同下限 80%" } }] } }],
  };
  echarts.init($("chartPosition")).setOption(opt2);
  const last = d.position.filter(v => v !== null).slice(-1)[0];
  $("posHint").textContent = last
    ? `最新平均仓位 ${last}%（建仓期合同要求上市前达 80% 下限，缺口即确定性增量资金）` : "";
}

/* ---------- ⑥ 时间线 ---------- */
const EVENT_NAMES = {
  discovered: "发现入库", listed: "上市", manager_change: "经理变更",
  big_inflow: "大额申购", big_outflow: "大额赎回",
  pcf_missing: "PCF 缺失", data_conflict: "数据源冲突",
};
function eventDetail(e) {
  try {
    const j = JSON.parse(e.detail || "{}");
    return j.msg || j.err || Object.entries(j).map(([k, v]) => `${k}:${v}`).join(" ");
  } catch { return e.detail || ""; }
}
const EVENT_COLS = [
  { k: "date", label: "日期" },
  { k: "name", label: "基金", sortVal: e => e.name || e.code || "",
    render: e => e.name || e.code || "篮子" },
  { k: "type", label: "事件", sortVal: e => EVENT_NAMES[e.type] || e.type,
    render: e => EVENT_NAMES[e.type] || e.type },
  { k: "detail", label: "详情", sortVal: e => eventDetail(e), render: e => eventDetail(e) },
];
async function loadEvents() {
  const d = await jget("/api/aetf/events?limit=100");
  renderTable("tblEvents", EVENT_COLS, d.list, { sortKey: "date" });
}

/* ---------- ⑦ 数据健康 ---------- */
const CHECK_COLS = [
  { k: "date", label: "日期" },
  { k: "name", label: "基金" },
  { k: "check_name", label: "校验" },
  { k: "expected", label: "期望", num: 1, render: r => fmt(r.expected) },
  { k: "actual", label: "实际", num: 1, render: r => fmt(r.actual) },
  { k: "diff_pct", label: "偏差%", num: 1, cls: () => "down", render: r => fmt(r.diff_pct) },
];
async function loadChecks() {
  const d = await jget("/api/aetf/checks");
  renderTable("tblChecks", CHECK_COLS, d.list, { sortKey: "date" });
}

/* ---------- 个股全景 drawer ---------- */
let stockChart = null;
const STOCK_FUND_COLS = [
  { k: "name", label: "基金", sortVal: f => f.name || f.code, render: f => f.name || f.code },
  { k: "qty", label: "持股(万股)", num: 1, render: f => fmt(f.qty / 1e4, 0) },
  { k: "prevQty", label: "上期(万股)", num: 1, render: f => fmt(f.prevQty / 1e4, 0) },
  { k: "chg", label: "增减(万股)", num: 1, cls: f => cls(f.chg),
    render: f => f.chg === null ? "—" : fmt(f.chg, 0) },
];
/* date 可选：定位到某个 PCF 日（持仓变动点击时传入），缺省最新一日。
   基金当日 PCF 无该股 = 当日持有 0（清仓）。 */
async function openStockDrawer(stock, date) {
  $("drawer").classList.add("open");
  $("drawerMask").classList.add("open");
  $("drawerHint").textContent = "加载中…";
  const d = await jget(`/api/aetf/stock/${stock}`);
  const dates = d.dates || [];
  const selDate = date && dates.includes(date)
    ? date : dates[dates.length - 1];
  const selIdx = dates.indexOf(selDate);
  const prevDate = selIdx > 0 ? dates[selIdx - 1] : null;
  $("drawerTitle").textContent = `${stock} ${d.name || ""} · 个股全景`;
  $("drawerHint").textContent = prevDate
    ? `${selDate} vs ${prevDate}` : `${selDate}`;
  const fundRows = [];
  for (const f of d.funds || []) {
    const at = ds => (f.points.find(p => p.date === ds) || {}).qty || 0;
    const qty = at(selDate), prevQ = prevDate ? at(prevDate) : 0;
    if (qty <= 0 && prevQ <= 0) continue;
    fundRows.push({ code: f.code, name: f.name, qty, prevQty: prevQ,
                    chg: (qty - prevQ) / 1e4 });
  }
  renderTable("tblStockFunds", STOCK_FUND_COLS, fundRows, { sortKey: "qty" });
  const upto = i => dates.slice(0, i + 1);
  const pxUpTo = [];
  (d.px.dates || []).forEach((p, i2) => {
    if (p <= selDate) pxUpTo.push(i2);
  });
  const opt = {
    tooltip: { trigger: "axis" },
    legend: { data: ["合计持股(万股)", "股价"] },
    grid: { left: 60, right: 60, top: 40 },
    xAxis: { type: "category", data: upto(selIdx) },
    yAxis: [{ scale: true }, { scale: true }],
    series: [
      { name: "合计持股(万股)", type: "bar",
        data: d.totalQty.slice(0, selIdx + 1).map(v => Math.round(v / 1e4)) },
      { name: "股价", type: "line", yAxisIndex: 1,
        data: pxUpTo.map(i2 => d.px.close[i2]) },
    ],
  };
  stockChart = stockChart || echarts.init($("chartStock"));
  stockChart.setOption(opt, true);
}
$("drawerClose").addEventListener("click", () => {
  $("drawer").classList.remove("open");
  $("drawerMask").classList.remove("open");
});
$("drawerMask").addEventListener("click", () => {
  $("drawer").classList.remove("open");
  $("drawerMask").classList.remove("open");
});

/* ---------- ⑧ 研判与复盘 ---------- */
const KIND_META = { daily: ["研判", "#4c7bf3"], weekly: ["复盘", "#0aa06e"],
                    strategy: ["策略快照", "#8a93a3"] };
/* 极简 markdown 渲染：先转义，再处理标题/加粗/列表/斜体/表格行 */
function mdRender(md) {
  const esc = s => s.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
  const inline = s => esc(s)
    .replace(/\*\*([^*]+)\*\*/g, "<b>$1</b>")
    .replace(/\*([^*]+)\*/g, "<i>$1</i>");
  const out = [];
  let inList = false, inTable = false;
  for (const line of (md || "").split("\n")) {
    const t = line.trim();
    const closeBlocks = () => {
      if (inList) { out.push("</ul>"); inList = false; }
      if (inTable) { out.push("</tbody></table>"); inTable = false; }
    };
    if (!t) { closeBlocks(); continue; }
    const h = t.match(/^(#{1,4})\s+(.*)/);
    if (h) { closeBlocks(); out.push(`<h${h[1].length}>${inline(h[2])}</h${h[1].length}>`); continue; }
    if (t.startsWith("|")) {
      if (/^\|[\s:|-]+\|$/.test(t)) continue;  // 分隔行
      const cells = t.slice(1, -1).split("|").map(c => inline(c.trim()));
      if (!inTable) { closeBlocks(); out.push("<table><tbody>"); inTable = true; }
      out.push("<tr>" + cells.map(c => `<td>${c}</td>`).join("") + "</tr>");
      continue;
    }
    const li = t.match(/^[-*]\s+(.*)/);
    if (li) {
      if (inTable) { out.push("</tbody></table>"); inTable = false; }
      if (!inList) { out.push("<ul>"); inList = true; }
      out.push(`<li>${inline(li[1])}</li>`);
      continue;
    }
    closeBlocks();
    out.push(`<p>${inline(t)}</p>`);
  }
  if (inList) out.push("</ul>");
  if (inTable) out.push("</tbody></table>");
  return out.join("");
}

async function loadStrategy() {
  const d = await jget("/api/aetf/strategy");
  $("strategyMtime").textContent = d.mtime ? `（更新于 ${d.mtime}）` : "";
  $("strategyBody").innerHTML = d.content
    ? mdRender(d.content) : "策略文件尚未生成（首次周末复盘后自动建立）。";
}

async function loadReports() {
  const d = await jget("/api/aetf/reports?limit=40");
  if (!d.list.length) {
    $("reportList").innerHTML =
      '<div class="hint">还没有报告。每交易日 20:12、每周六 10:07 自动生成。</div>';
    return;
  }
  $("reportList").innerHTML = d.list.map((r, i) => {
    const [label, color] = KIND_META[r.kind] || [r.kind, "#8a93a3"];
    const firstLine = (r.content || "").split("\n")
      .map(s => s.replace(/^#+\s*/, "").trim()).filter(Boolean)[0] || "";
    return `<details class="report-item"${i === 0 ? " open" : ""}>
      <summary><span class="badge" style="background:${color}">${label}</span>
        ${r.date} <span class="hint">${firstLine.slice(0, 60)}</span></summary>
      <div class="md-body">${mdRender(r.content)}</div>
    </details>`;
  }).join("");
}

/* ---------- 启动 ---------- */
async function boot() {
  try {
    await Promise.all([loadStatus(), loadList(), loadTop(), loadDiff(),
                       loadFlow(), loadEvents(), loadChecks(),
                       loadStrategy(), loadReports()]);
    if (FUND_LIST.length) loadFund(FUND_LIST[0].code);
  } catch (e) {
    console.error(e);
  }
}
$("btnRefresh").addEventListener("click", boot);
boot();

/* ---------- 每日任务面板 + 盘前告警（本看板自己的任务，与国家队看板各自独立） ---------- */
const TASK_STATUS_TEXT = { ok: "正常", fail: "失败", stale: "未按点跑通", unknown: "无记录" };
async function loadTasks() {
  try {
    const d = await jget("/api/tasks?board=aetf");
    const tasks = d.tasks || [];
    const tb = $("taskTable");
    if (tb) {
      tb.innerHTML = tasks.map(t => `<tr><td>${t.name}</td><td>${t.sched}</td>` +
        `<td>${t.lastRun ? t.lastRun.replace("T", " ").slice(5, 19) : "--"}</td>` +
        `<td><span class="task-status ts-${t.status}">${TASK_STATUS_TEXT[t.status] || t.status}</span></td>` +
        `<td class="task-msg">${t.msg || ""}` +
          `${t.status === "stale" && t.expected ? "（应在 " + t.expected.replace("T", " ").slice(5, 16) + " 前跑通）" : ""}` +
        `</td></tr>`).join("");
    }
    const bad = tasks.filter(t => t.status === "fail" || t.status === "stale" || t.status === "unknown");
    const sum = $("taskPanelSum");
    if (sum) {
      sum.textContent = bad.length
        ? "每日任务：" + bad.length + " 项需关注（" + bad.map(t => t.name).join("、") + "）"
        : "每日任务：全部正常（" + tasks.length + " 项）";
      sum.className = "task-sum " + (bad.length ? "task-sum-bad" : "task-sum-ok");
    }
    const banner = $("taskBanner");
    if (banner) {
      if (d.alerts && d.alerts.length) {
        banner.textContent = "⚠ 盘前检查：" + d.alerts.join("；");
        banner.style.display = "block";
      } else {
        banner.style.display = "none";
      }
    }
    const panel = $("taskPanel");
    if (panel && bad.length) panel.open = true;
  } catch (e) {
    const sum = $("taskPanelSum");
    if (sum) { sum.textContent = "每日任务：状态获取失败"; sum.className = "task-sum task-sum-bad"; }
  }
}
loadTasks();
setInterval(loadTasks, 300000);
