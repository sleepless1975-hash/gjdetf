/* 国家队重点 ETF 资金看板（本地版）—— 逻辑层
   原生 JS，无框架无构建。所有金额单位：亿元。 */
(function () {
  "use strict";

  /* ---------- 基础工具 ---------- */
  var C = { red: "#d93630", green: "#0aa06e", blue: "#4c7bf3",
            orange: "#e8862e", yellow: "#f0b429", ink: "#1f2d3d" };
  function $(id) { return document.getElementById(id); }
  function on(el, ev, fn) { if (el && el.addEventListener) el.addEventListener(ev, fn, false); }
  function fmt(v, n) { return (v == null || isNaN(v)) ? "--" : Number(v).toFixed(n == null ? 2 : n); }
  function sign(v, n) { return (v > 0 ? "+" : "") + fmt(v, n); }

  function fetchJSON(url) {
    return fetch(url, { cache: "no-store" }).then(function (r) {
      if (!r.ok) {
        return r.text().then(function (t) {
          var msg = "HTTP " + r.status;
          try { var j = JSON.parse(t); if (j && j.error) msg += "：" + j.error; } catch (e) {}
          throw new Error(msg);
        });
      }
      return r.json();
    });
  }

  /* 在图表/表格容器前插入（或更新）一条红色降级提示，失败不白屏 */
  function flagError(anchorId, msg) {
    var anchor = $(anchorId);
    if (!anchor) return;
    var hintId = anchorId + "__err";
    var el = $(hintId);
    if (!el) {
      el = document.createElement("div");
      el.id = hintId;
      el.className = "hint err-hint";
      anchor.parentNode.insertBefore(el, anchor);
    }
    el.textContent = "加载失败：" + msg + "（保留上次数据或稍后自动重试）";
  }
  function clearError(anchorId) {
    var el = $(anchorId + "__err");
    if (el) el.parentNode.removeChild(el);
  }

  /* ---------- 分钟横轴：固定 241 槽（09:30~11:30 共121 + 13:01~15:00 共120） ---------- */
  function fullAxis() {
    var ts = [];
    var segs = [["09:30", 121], ["13:01", 120]];
    segs.forEach(function (seg) {
      var hh = parseInt(seg[0].slice(0, 2), 10), mm = parseInt(seg[0].slice(3), 10);
      for (var i = 0; i < seg[1]; i++) {
        ts.push(("0" + hh).slice(-2) + ":" + ("0" + mm).slice(-2));
        mm += 1;
        if (mm === 60) { mm = 0; hh += 1; }
      }
    });
    return ts;
  }
  var FULL_T = fullAxis();

  function alignToFull(times, arr) {
    var map = {};
    (times || []).forEach(function (t, i) { map[t] = i; });
    return FULL_T.map(function (t) {
      var i = map[t];
      return i == null ? null : arr[i];
    });
  }

  /* ---------- 左轴定标：忽略开盘前 10 根竞价脉冲，峰值封顶 2.5 倍，档位取 5 的倍数 ---------- */
  var BAR_AXIS_MIN = 10, OPEN_IGNORE = 10, AXIS_CAP_X = 2.5;
  var AXIS_STEPS = [10, 15, 20, 25, 30, 40, 50, 60, 80];
  function axisStep(p) {
    for (var s = 0; s < AXIS_STEPS.length; s++) if (AXIS_STEPS[s] >= p) return AXIS_STEPS[s];
    return Math.ceil(p / 20) * 20;
  }
  function barAxisMax(bars) {
    var core = 0, peak = 0;
    for (var i = 0; i < bars.length; i++) {
      var v = Number(bars[i]);
      if (isNaN(v) || v <= 0) continue;
      if (v > peak) peak = v;
      if (i >= OPEN_IGNORE && v > core) core = v;
    }
    var base = Math.max(axisStep(core), BAR_AXIS_MIN);
    if (peak > base) {
      var cap = axisStep(base * AXIS_CAP_X);
      return Math.max(base, Math.min(axisStep(peak), cap));
    }
    return base;
  }

  /* ---------- 图表实例注册表（复用实例 + 统一 resize） ---------- */
  var chartRegistry = [];
  function ensureChart(id) {
    var el = $(id);
    if (!el) return null;
    var c = echarts.getInstanceByDom(el);
    if (!c) { c = echarts.init(el); chartRegistry.push(c); }
    return c;
  }
  var resizeTimer = null;
  on(window, "resize", function () {
    if (resizeTimer) clearTimeout(resizeTimer);
    resizeTimer = setTimeout(function () {
      chartRegistry.forEach(function (c) { if (c && c.resize) c.resize(); });
    }, 120);
  });

  /* ---------- 全局状态 ---------- */
  var S = {
    status: null, paused: false, remain: 3, loading: false,
    minuteDate: "", minuteTimes: [], minuteBars: [], minuteCloses: [],
    cumAligned: [], preClose: null,
    cumDates: [], cumPick: "", cumPickArr: [], cumAvg: null,
    supMode: "static", supData: null,
    distMode: "static", distData: null,
    daily: null, broad: null, typcase: null,
    ovSup: false, ovNor: false,
    alertOn: false, alertedDay: "", alertedDownDay: ""
  };

  /* ============================================================
     页头：新鲜度标签 + 倒计时 + 刷新控制
     ============================================================ */
  var PHASE_TEXT = { pre: "盘前", trading: "盘中", closed: "已收盘", offday: "非交易日" };

  function parsePipeline(p) {
    if (!p) return null;
    if (typeof p === "object") return p;
    try { return JSON.parse(p); } catch (e) { return null; }
  }

  /* 断更判断：pipeline.through 之后 daily 里还多了几个交易日，> 2 视为断更 */
  function staleTradingDays(through) {
    if (!through) return 0;
    if (S.daily && S.daily.dates) {
      var n = 0;
      S.daily.dates.forEach(function (d) { if (d > through) n++; });
      return n;
    }
    /* daily 尚未加载时的兜底：按自然日（扣周末）粗算 */
    var cnt = 0, d = new Date(through + "T00:00:00"), now = new Date();
    while (d < now && cnt < 40) {
      d.setDate(d.getDate() + 1);
      var w = d.getDay();
      if (w !== 0 && w !== 6) cnt++;
    }
    return cnt;
  }

  function renderStatus() {
    var st = S.status;
    if (!st) return;
    var ph = $("tagPhase");
    ph.textContent = "阶段：" + (PHASE_TEXT[st.phase] || st.phase || "--");
    ph.className = "tag" + (st.phase === "trading" ? " ok" : "");

    $("tagDaily").textContent = "日度截至 " + (st.dailyThrough || "--");

    var nf = $("tagNf");
    var badge = "";
    if (st.netflowSource === "official") badge = "<span class='badge official'>Choice官方</span>";
    else if (st.netflowSource === "est") badge = "<span class='badge est'>份额估算</span>";
    nf.innerHTML = "净流入截至 " + (st.netflowThrough || "--") + badge;

    $("tagMinute").textContent = "分钟截至 " + (st.minuteThrough || "--");

    var pipe = parsePipeline(st.pipeline);
    var pt = $("tagPipe");
    if (pipe) {
      var stale = staleTradingDays(pipe.through);
      var bad = !pipe.ok || stale > 2;
      pt.textContent = "管线 " + (pipe.run_at || "--").replace("T", " ").slice(5, 16) +
                       (pipe.ok ? " 正常" : " 失败") + (stale > 2 ? "（断更 " + stale + " 个交易日）" : "");
      pt.className = "tag" + (bad ? " warn" : " ok");
      pt.title = pipe.msg || "";
    } else {
      pt.textContent = "管线：--";
      pt.className = "tag";
      pt.title = "";
    }
  }

  function cfg() {
    return (S.status && S.status.config) ||
      { refreshTrading: 60, refreshIdle: 300, surgeStatic: 100 };
  }

  /* 赎回监控线阈值（亿元，负值）：读 /api/status 的 config.outflowWatch，未加载到时 -50 兜底 */
  function outflowWatch() {
    var c = S.status && S.status.config;
    return (c && c.outflowWatch != null) ? Number(c.outflowWatch) : -50;
  }
  function outflowWatchMarkLine() {
    var w = outflowWatch();
    return { symbol: "none", data: [
      { yAxis: w, lineStyle: { type: "dashed", width: 1.5, color: C.red },
        label: { formatter: "赎回监控线 " + fmt(w, 0) + "亿", position: "insideEndTop", color: C.red } }
    ] };
  }
  function outflowWatchWarn() {
    return "⚠ 超赎回监控线（净流出超" + Math.abs(outflowWatch()) + "亿）";
  }

  function resetRemain() {
    var trading = S.status && S.status.phase === "trading";
    var base = trading ? cfg().refreshTrading : cfg().refreshIdle;
    /* 0~12 秒随机抖动防惊群 */
    S.remain = base + Math.floor(Math.random() * 13);
  }

  function tick() {
    var cd = $("tagCountdown");
    var trading = S.status && S.status.phase === "trading";
    cd.style.display = trading ? "" : "none";
    if (S.paused || S.loading) return;
    S.remain -= 1;
    if (S.remain <= 0) {
      resetRemain();
      loadLive();
      return;
    }
    cd.textContent = "下次刷新 " + S.remain + "s";
  }

  on($("btnRefresh"), "click", function () { resetRemain(); loadLive(); });
  on($("btnPause"), "click", function () {
    S.paused = !S.paused;
    this.textContent = S.paused ? "恢复自动刷新" : "暂停自动刷新";
    this.className = S.paused ? "on" : "";
  });

  /* ============================================================
     第一部分 · 1) 分钟成交额柱 + 上证综指分时
     ============================================================ */
  function buildCumAligned(alignedBars) {
    var out = [], acc = 0;
    alignedBars.forEach(function (b) {
      if (b == null) { out.push(null); return; }
      acc += b;
      out.push(+acc.toFixed(2));
    });
    return out;
  }

  function minuteTooltip(ps) {
    if (!ps || !ps.length) return "";
    var t = ps[0].axisValue, out = [t];
    var i = FULL_T.indexOf(t);
    var closeVal = null;
    ps.forEach(function (p) {
      if (p.seriesType === "bar") out.push("分钟成交额：" + (p.value == null ? "--" : fmt(p.value, 2) + " 亿"));
      else if (p.seriesName === "上证综指") { closeVal = p.value; out.push("上证综指：" + (p.value == null ? "--" : fmt(p.value, 2))); }
      else out.push(p.seriesName + "：" + (p.value == null ? "--" : fmt(p.value, 2) + " 亿/分钟"));
    });
    if (i >= 0 && S.cumAligned[i] != null) out.push("累计成交额：" + fmt(S.cumAligned[i], 2) + " 亿");
    if (S.preClose && closeVal != null) {
      out.push("较昨收：" + sign((Number(closeVal) / S.preClose - 1) * 100, 2) + "%");
    }
    return out.join("<br/>");
  }

  function drawMinute() {
    var c = ensureChart("chartMinute");
    if (!c) return;
    var bars = alignToFull(S.minuteTimes, S.minuteBars);
    var closes = alignToFull(S.minuteTimes, S.minuteCloses);
    S.cumAligned = buildCumAligned(bars);
    var mark = S.preClose ? {
      symbol: "none",
      lineStyle: { type: "dashed", width: 1, color: "#8a93a3" },
      label: { formatter: "昨收 " + fmt(S.preClose, 2), position: "insideEndTop" },
      data: [{ yAxis: S.preClose }]
    } : undefined;
    var legend = ["20只ETF分钟成交额合计(亿)", "上证综指"];
    var series = [
      { name: "20只ETF分钟成交额合计(亿)", type: "bar", data: bars, itemStyle: { color: C.blue } },
      { name: "上证综指", type: "line", yAxisIndex: 1, data: closes, connectNulls: false,
        showSymbol: false, lineStyle: { width: 1.6, color: C.orange }, itemStyle: { color: C.orange },
        markLine: mark }
    ];
    /* 可选叠加：放量日/常态日的分钟成交额均值（与原静态形态图同源，虚线，左轴） */
    var D = S.typcase, overlay = [];
    if (S.ovSup && D && D.sup && D.sup.amt) {
      var supArr = alignToFull(D.slots, D.sup.amt);
      legend.push("放量日均值");
      series.push({ name: "放量日均值", type: "line", data: supArr, connectNulls: false,
                    showSymbol: false, z: 3,
                    lineStyle: { width: 1.8, color: C.red, type: "dashed" }, itemStyle: { color: C.red } });
      overlay = overlay.concat(supArr);
    }
    if (S.ovNor && D && D.nor && D.nor.amt) {
      var norArr = alignToFull(D.slots, D.nor.amt);
      legend.push("常态日均值");
      series.push({ name: "常态日均值", type: "line", data: norArr, connectNulls: false,
                    showSymbol: false, z: 3,
                    lineStyle: { width: 1.8, color: C.ink, type: "dashed" }, itemStyle: { color: C.ink } });
      overlay = overlay.concat(norArr);
    }
    var ovNote = $("ovNote");
    if (ovNote) {
      ovNote.textContent = (S.ovSup || S.ovNor) && D && D.slots
        ? " ｜ 均值样本：放量日 N=" + (D.supN == null ? "--" : D.supN) +
          "，常态日 N=" + (D.norN == null ? "--" : D.norN) +
          (D.range ? "（" + D.range[0] + " ~ " + D.range[1] + "）" : "") + "，单位 亿元/分钟"
        : "";
    }
    c.setOption({
      legend: { data: legend, left: 8, top: 4,
                type: "scroll", height: 24, itemWidth: 16, itemHeight: 10 },
      grid: { top: 62, left: 16, right: 8, bottom: 54, containLabel: true },
      tooltip: { trigger: "axis", formatter: minuteTooltip },
      xAxis: { type: "category", data: FULL_T, axisLabel: { hideOverlap: true }, boundaryGap: true },
      yAxis: [
        { type: "value", name: "亿元", min: 0, max: barAxisMax(bars.concat(overlay)), splitNumber: 5, nameTextStyle: { align: "left" } },
        { type: "value", name: "上证综指（点）", scale: true, nameTextStyle: { align: "right" }, splitLine: { show: false } }
      ],
      /* moveOnMouseMove:false —— 左键拖动留给区间框选，而不是 dataZoom 平移 */
      dataZoom: [ { type: "inside", xAxisIndex: 0, moveOnMouseMove: false, zoomOnMouseWheel: true },
                  { type: "slider", xAxisIndex: 0, height: 16, bottom: 12 } ],
      series: series
    }, true);
  }

  on($("ovSup"), "click", function () {
    S.ovSup = !S.ovSup;
    this.className = "ov-btn" + (S.ovSup ? " on" : "");
    drawMinute();
  });
  on($("ovNor"), "click", function () {
    S.ovNor = !S.ovNor;
    this.className = "ov-btn" + (S.ovNor ? " on" : "");
    drawMinute();
  });

  /* ============================================================
     第一部分 · 2) 分钟累计成交额三线图
     ============================================================ */
  function drawCum() {
    var c = ensureChart("chartCum");
    if (!c) return;
    /* 仅当分钟数据确实属于「今天」且不是非交易日时才画今日线，
       避免盘前/休市画出一条与昨日完全重合的假「今日线」。 */
    var st = S.status;
    var todayOk = !!S.minuteDate && st && S.minuteDate === st.now && st.phase !== "offday";
    var s = [];
    if (todayOk && S.cumAligned.length) {
      s.push({ name: "今日", type: "line", data: S.cumAligned, connectNulls: false,
               showSymbol: false, lineStyle: { width: 2.4, color: C.red }, itemStyle: { color: C.red } });
    }
    if (S.cumPick && S.cumPickArr.length) {
      s.push({ name: S.cumPick, type: "line", data: S.cumPickArr, connectNulls: false,
               showSymbol: false, lineStyle: { width: 1.6, color: C.orange }, itemStyle: { color: C.orange } });
    }
    if (S.cumAvg && S.cumAvg.cum && S.cumAvg.cum.length) {
      s.push({ name: "近" + (S.cumAvg.n || 20) + "日均值", type: "line", data: S.cumAvg.cum,
               connectNulls: false, showSymbol: false,
               lineStyle: { width: 1.6, color: C.blue, type: "dashed" }, itemStyle: { color: C.blue } });
    }
    c.setOption({
      legend: { data: s.map(function (x) { return x.name; }), left: 8, top: 4,
                type: "scroll", height: 24, itemWidth: 16, itemHeight: 10 },
      grid: { top: 62, left: 16, right: 8, bottom: 54, containLabel: true },
      tooltip: { trigger: "axis", formatter: function (ps) {
        var out = [ps[0].axisValue];
        ps.forEach(function (p) {
          out.push(p.seriesName + "：" + (p.value == null ? "--" : fmt(p.value, 2) + " 亿"));
        });
        return out.join("<br/>");
      } },
      xAxis: { type: "category", data: FULL_T, axisLabel: { hideOverlap: true }, boundaryGap: false },
      yAxis: { type: "value", name: "累计成交额（亿元）", min: 0, nameTextStyle: { align: "left" } },
      dataZoom: [ { type: "inside", xAxisIndex: 0 }, { type: "slider", xAxisIndex: 0, height: 16, bottom: 12 } ],
      series: s
    }, true);
  }

  function loadCumDate(date) {
    S.cumPick = date || "";
    var sel = $("cumDate");
    if (sel && sel.value !== S.cumPick) sel.value = S.cumPick;
    if (!S.cumPick) { S.cumPickArr = []; drawCum(); return Promise.resolve(); }
    return fetchJSON("/api/cum/line?date=" + encodeURIComponent(S.cumPick))
      .then(function (d) {
        S.cumPickArr = d.cum || [];
        clearError("chartCum");
        drawCum();
      })
      .catch(function (e) { flagError("chartCum", e.message); });
  }

  function initCumPicker() {
    var sel = $("cumDate");
    if (!sel) return;
    on(sel, "change", function () { loadCumDate(sel.value); });
    fetchJSON("/api/cum/dates").then(function (dates) {
      S.cumDates = dates || [];
      S.cumDates.slice().reverse().forEach(function (d) {
        var o = document.createElement("option");
        o.value = d; o.textContent = d;
        sel.appendChild(o);
      });
    }).catch(function (e) { flagError("chartCum", e.message); });

    fetchJSON("/api/cum/avg?n=" + ((S.status && S.status.config && S.status.config.cumAvgDays) || 20))
      .then(function (d) { S.cumAvg = d; clearError("chartCum"); drawCum(); })
      .catch(function (e) { flagError("chartCum", e.message); });
  }

  /* ============================================================
     通用：长列表折叠（超过 maxRows 行时收起余下，追加展开/收起切换行）
     ============================================================ */
  function collapseList(tb, maxRows) {
    if (!tb) return;
    var old = tb.querySelector("tr.row-toggle");
    if (old) old.parentNode.removeChild(old);
    var rows = Array.prototype.slice.call(tb.querySelectorAll("tr"));
    if (rows.length <= maxRows) {
      rows.forEach(function (tr) { tr.style.display = ""; });
      return;
    }
    rows.forEach(function (tr, i) { tr.style.display = i < maxRows ? "" : "none"; });
    var tgl = document.createElement("tr");
    tgl.className = "row-toggle";
    var td = document.createElement("td");
    td.colSpan = 30;
    var btn = document.createElement("button");
    btn.type = "button";
    btn.className = "row-toggle-btn";
    function paint(open) {
      btn.textContent = open ? "收起 ▲" : "展开全部 " + rows.length + " 行 ▼";
    }
    paint(false);
    on(btn, "click", function () {
      var open = tgl.getAttribute("data-open") === "1";
      tgl.setAttribute("data-open", open ? "0" : "1");
      rows.forEach(function (tr, i) { tr.style.display = (open || i < maxRows) ? "" : "none"; });
      paint(!open);
    });
    td.appendChild(btn);
    tgl.appendChild(td);
    tb.appendChild(tgl);
  }

  /* ============================================================
     每日任务面板 + 盘前告警横幅（数据：/api/tasks）
     ============================================================ */
  var TASK_STATUS_TEXT = { ok: "正常", fail: "失败", stale: "未按点跑通", unknown: "无记录" };
  function loadTasks() {
    return fetchJSON("/api/tasks?board=gjd").then(function (d) {
      var tb = $("taskTable"), sum = $("taskPanelSum"), banner = $("taskBanner");
      var tasks = d.tasks || [];
      if (tb) {
        var html = "";
        tasks.forEach(function (t) {
          html += "<tr><td>" + t.name + "</td><td>" + t.sched + "</td>" +
            "<td>" + (t.lastRun ? t.lastRun.replace("T", " ").slice(5, 19) : "--") + "</td>" +
            "<td><span class='task-status ts-" + t.status + "'>" +
              (TASK_STATUS_TEXT[t.status] || t.status) + "</span></td>" +
            "<td class='task-msg'>" + (t.msg || "") +
              (t.status === "stale" && t.expected
                ? "（应在 " + t.expected.replace("T", " ").slice(5, 16) + " 前跑通）" : "") +
            "</td></tr>";
        });
        tb.innerHTML = html;
      }
      var bad = tasks.filter(function (t) {
        return t.status === "fail" || t.status === "stale" || t.status === "unknown";
      });
      if (sum) {
        sum.textContent = bad.length
          ? "每日任务：" + bad.length + " 项需关注（" +
            bad.map(function (t) { return t.name; }).join("、") + "）"
          : "每日任务：全部正常（" + tasks.length + " 项）";
        sum.className = bad.length ? "task-sum task-sum-bad" : "task-sum task-sum-ok";
      }
      if (banner) {
        if (d.alerts && d.alerts.length) {
          banner.textContent = "⚠ 盘前检查：" + d.alerts.join("；");
          banner.style.display = "block";
        } else {
          banner.style.display = "none";
        }
      }
      var panel = $("taskPanel");
      if (panel && bad.length) panel.open = true;
    }).catch(function () {
      var sum = $("taskPanelSum");
      if (sum) { sum.textContent = "每日任务：状态获取失败"; sum.className = "task-sum task-sum-bad"; }
    });
  }

  /* ============================================================
     第一部分 · 4) 单只 ETF 当日表现表 + 明细抽屉
     ============================================================ */
  function pctBg(p, absMax) {
    if (!absMax || p == null || isNaN(p)) return "";
    var t = Math.min(1, Math.abs(p) / absMax);
    var a = 0.10 + 0.58 * t;
    var rgb = p > 0 ? "217,54,48" : (p < 0 ? "10,160,110" : "120,130,145");
    return "background:rgba(" + rgb + "," + a.toFixed(3) + ");";
  }

  function renderEtfTable(list) {
    var tb = $("etfTable");
    if (!tb) return;
    var rows = (list || []).slice().sort(function (a, b) { return b.amount - a.amount; });
    var maxA = 0, total = 0, absMax = 0;
    rows.forEach(function (r) {
      if (r.amount > maxA) maxA = r.amount;
      total += r.amount;
      if (Math.abs(r.pct) > absMax) absMax = Math.abs(r.pct);
    });
    var html = "";
    rows.forEach(function (r) {
      var share = total > 0 ? (r.amount / total * 100) : 0;
      var w = maxA > 0 ? (r.amount / maxA * 100) : 0;
      html += "<tr class='link' data-code='" + r.code + "' data-name='" + r.name + "'>" +
        "<td>" + r.code + "</td><td>" + r.name + "</td>" +
        "<td class='num amt-cell'><span class='amt-bg' style='width:" + w.toFixed(1) +
          "%'></span><span class='amt-val'>" + fmt(r.amount, 2) + "</span></td>" +
        "<td class='num'>" + share.toFixed(1) + "%</td>" +
        "<td class='num' style='" + pctBg(r.pct, absMax) + "'>" + sign(r.pct, 2) + "%</td></tr>";
    });
    tb.innerHTML = html;
    Array.prototype.forEach.call(tb.querySelectorAll("tr.link"), function (tr) {
      on(tr, "click", function () { openDrawer(tr.getAttribute("data-code"), tr.getAttribute("data-name")); });
    });
    collapseList(tb, 10);
  }

  function openDrawer(code, name) {
    $("drawer").className = "drawer open";
    $("drawerMask").style.display = "block";
    $("drawerTitle").textContent = name + "（" + code + "）";
    var hint = $("drawerHint");
    hint.textContent = "加载中…";
    fetchJSON("/api/etf/" + encodeURIComponent(code)).then(function (d) {
      hint.textContent = "";
      drawEtfMinute(d);
      drawEtfDaily(d);
    }).catch(function (e) {
      hint.textContent = "明细加载失败：" + e.message;
    });
  }
  function closeDrawer() {
    $("drawer").className = "drawer";
    $("drawerMask").style.display = "none";
  }
  on($("drawerClose"), "click", closeDrawer);
  on($("drawerMask"), "click", closeDrawer);

  function drawEtfMinute(d) {
    var c = ensureChart("chartEtfMinute");
    if (!c) return;
    if (!d.minute || !d.minute.times || !d.minute.times.length) {
      c.clear();
      $("drawerHint").textContent = "当日暂无分钟数据";
      return;
    }
    c.setOption({
      title: { text: "当日分钟走势（" + (d.minute.date || "") + "）", left: 4, top: 2,
               textStyle: { fontSize: 13 } },
      legend: { data: ["价格", "分钟成交额(亿)"], left: 4, top: 24, itemWidth: 16, itemHeight: 10 },
      grid: { top: 66, left: 12, right: 12, bottom: 24, containLabel: true },
      tooltip: { trigger: "axis" },
      xAxis: { type: "category", data: d.minute.times, axisLabel: { hideOverlap: true } },
      yAxis: [
        { type: "value", name: "价格", scale: true, nameTextStyle: { align: "left" } },
        { type: "value", name: "成交额(亿)", scale: true, nameTextStyle: { align: "right" }, splitLine: { show: false } }
      ],
      series: [
        { name: "分钟成交额(亿)", type: "bar", yAxisIndex: 1, data: d.minute.amounts,
          itemStyle: { color: "rgba(76,123,243,0.55)" } },
        { name: "价格", type: "line", data: d.minute.closes, showSymbol: false,
          lineStyle: { width: 1.6, color: C.orange }, itemStyle: { color: C.orange } }
      ]
    }, true);
    setTimeout(function () { c.resize(); }, 260);
  }

  function drawEtfDaily(d) {
    var c = ensureChart("chartEtfDaily");
    if (!c) return;
    var daily = d.daily || [];
    var dates = daily.map(function (r) { return r.date; });
    var amounts = daily.map(function (r) { return r.amount; });
    var closes = daily.map(function (r) { return r.close; });
    var est = daily.map(function (r) { return r.netflow_est; });
    c.setOption({
      title: { text: "近60日量价（柱=成交额，线=收盘价，点=净流入估算）", left: 4, top: 2,
               textStyle: { fontSize: 13 } },
      legend: { data: ["日成交额(亿)", "收盘价", "净流入估算(亿)"], left: 4, top: 24,
                itemWidth: 16, itemHeight: 10 },
      grid: { top: 66, left: 12, right: 12, bottom: 40, containLabel: true },
      tooltip: { trigger: "axis", formatter: function (ps) {
        var i = ps[0].dataIndex, out = [ps[0].axisValue];
        out.push("成交额：" + fmt(amounts[i], 2) + " 亿");
        out.push("收盘价：" + fmt(closes[i], 3));
        if (est[i] != null) out.push("净流入估算：" + sign(est[i], 2) + " 亿");
        return out.join("<br/>");
      } },
      xAxis: { type: "category", data: dates, axisLabel: { hideOverlap: true } },
      yAxis: [
        { type: "value", name: "亿元", scale: true, nameTextStyle: { align: "left" } },
        { type: "value", name: "收盘价", scale: true, nameTextStyle: { align: "right" }, splitLine: { show: false } }
      ],
      dataZoom: [ { type: "inside", xAxisIndex: 0 }, { type: "slider", xAxisIndex: 0, height: 14, bottom: 8 } ],
      series: [
        { name: "日成交额(亿)", type: "bar", data: amounts, itemStyle: { color: "rgba(76,123,243,0.6)" } },
        { name: "收盘价", type: "line", yAxisIndex: 1, data: closes, showSymbol: false,
          lineStyle: { width: 1.6, color: C.orange }, itemStyle: { color: C.orange } },
        { name: "净流入估算(亿)", type: "scatter", data: est, symbolSize: 7,
          itemStyle: { color: C.red } }
      ]
    }, true);
    setTimeout(function () { c.resize(); }, 260);
  }

  /* ============================================================
     第二部分 · 放量信号
     ============================================================ */
  function dailyMaps() {
    var m = { amount: {}, netflow: {} };
    if (S.daily) {
      S.daily.dates.forEach(function (d, i) {
        m.amount[d] = S.daily.amount[i];
        m.netflow[d] = S.daily.netflow[i];
      });
    }
    return m;
  }

  /* 最近 N 个有成交额的交易日（含今日，成交额来自 daily，盘后/盘中均已落库） */
  function trailingDates(n) {
    var out = [];
    if (!S.daily) return out;
    var ds = S.daily.dates, amt = S.daily.amount;
    for (var i = ds.length - 1; i >= 0 && out.length < n; i--) {
      if (amt[i] != null) out.push(ds[i]);
    }
    return out.reverse();
  }

  /* 「最新值」浮层标签：钉在图内右上角，任何取值都不遮挡柱子（沿用原版思路） */
  function latestValueTag(v) {
    var txt = "最新值 " + fmt(v, 1) + "亿";
    var w = 0;
    for (var i = 0; i < txt.length; i++) w += (txt.charCodeAt(i) > 255 ? 12 : 6.6);
    w = Math.ceil(w) + 20;
    return {
      type: "group", right: 14, top: 26, z: 120,
      children: [
        { type: "rect", shape: { width: w, height: 24, r: 4 },
          style: { fill: "rgba(255,255,255,0.96)", stroke: "#e0c48a", lineWidth: 1,
                   shadowBlur: 4, shadowColor: "rgba(0,0,0,0.14)" } },
        { type: "text", style: { text: txt, x: 10, y: 12, fill: "#8a5a00",
                                 font: "500 12px Arial,sans-serif",
                                 align: "left", verticalAlign: "middle" } }
      ]
    };
  }

  function drawSupport() {
    var D = S.supData;
    if (!D) return;
    var maps = dailyMaps();
    var recent = trailingDates(3);
    var recentSet = {};
    recent.forEach(function (d) { recentSet[d] = 1; });

    /* 横轴 = 放量日 ∪ 赎回日 ∪ 最近3个交易日，升序；两图共用，严格对齐 */
    var supMap = {}, outMap = {};
    (D.days || []).forEach(function (r) { supMap[r.date] = r; });
    (D.outflowDays || []).forEach(function (r) { outMap[r.date] = r; });
    var cats = [];
    (D.days || []).forEach(function (r) { cats.push(r.date); });
    (D.outflowDays || []).forEach(function (r) { if (!supMap[r.date]) cats.push(r.date); });
    recent.forEach(function (d) { if (!supMap[d] && !outMap[d]) cats.push(d); });
    cats.sort();

    function build(metric, baseColor) {
      var vals = [], pendDates = [];
      cats.forEach(function (dt) {
        var v;
        if (supMap[dt]) v = supMap[dt][metric];
        else if (outMap[dt]) v = outMap[dt][metric];
        else v = maps[metric === "amount" ? "amount" : "netflow"][dt];
        /* 放量日红 / 赎回日绿（净流入图）+ 最近3个交易日黄柱叠加（黄优先） */
        var color = recentSet[dt] ? C.yellow :
          (outMap[dt] && metric === "netflow" ? C.green : baseColor);
        if (v == null) {
          if (recentSet[dt]) pendDates.push(dt);
          vals.push({ value: null, itemStyle: { color: color } });
        } else {
          vals.push({ value: v, itemStyle: { color: color } });
        }
      });
      return { vals: vals, pendDates: pendDates };
    }

    var nSup = (D.days || []).length, nOut = (D.outflowDays || []).length;
    function drawOne(id, metric, baseColor, title, yName) {
      var c = ensureChart(id);
      if (!c) return;
      var b = build(metric, baseColor);
      var pendArea = b.pendDates.length ? {
        silent: true,
        itemStyle: { color: "rgba(138,147,163,0.16)" },
        label: { show: true, position: "insideTop", distance: 5, formatter: "待公布",
                 color: "#8a93a3", fontSize: 11 },
        data: b.pendDates.map(function (dt) { return [{ xAxis: dt }, { xAxis: dt }]; })
      } : undefined;
      /* 最新值 = 序列中最后一个有值的项（净流入末日可能是「待公布」空位） */
      var lastVal = null;
      for (var li = b.vals.length - 1; li >= 0; li--) {
        if (b.vals[li].value != null) { lastVal = b.vals[li].value; break; }
      }
      var ml = [], gfx = [];
      if (lastVal != null) {
        ml.push({ yAxis: lastVal, lineStyle: { type: "dashed", color: "#b07a1a", width: 1.5 },
                  label: { show: false } });
        gfx.push(latestValueTag(lastVal));
      }
      c.setOption({
        title: { text: title + "（" + nSup + "个放量日" +
                   (nOut ? " + " + nOut + "个赎回日" : "") +
                   " + 最近3个交易日黄柱）· 时间序",
                 left: 8, top: 4, padding: 0, textStyle: { fontSize: 14 } },
        grid: { top: 62, left: 16, right: 8, bottom: 48, containLabel: true },
        tooltip: { trigger: "axis", formatter: function (ps) {
          var x = ps[0];
          var tag = recentSet[x.axisValue] ? "（近期）" :
            (outMap[x.axisValue] ? "（赎回）" : "");
          var isPend = b.pendDates.indexOf(x.axisValue) >= 0;
          var v = isPend ? "待公布" : (x.value == null ? "--" : fmt(x.value, 1) + " 亿");
          return [x.axisValue + tag, yName + "：" + v].join("<br/>");
        } },
        xAxis: { type: "category", data: cats, axisLabel: { hideOverlap: true, rotate: 40 } },
        yAxis: { type: "value", name: "亿元", scale: true, nameTextStyle: { align: "left" } },
        dataZoom: [ { type: "inside", xAxisIndex: 0 }, { type: "slider", xAxisIndex: 0, height: 14, bottom: 12 } ],
        series: [ { type: "bar", data: b.vals,
                    markLine: { symbol: "none", label: { show: false }, data: ml },
                    markArea: pendArea } ],
        graphic: gfx
      }, true);
    }

    drawOne("chartSupAmt", "amount", C.blue, "日度成交额", "当日成交额");
    drawOne("chartSupNf", "netflow", C.red, "日度净流入", "当日净流入");
    renderSupportTable();
    var csv = $("supportCsv");
    if (csv) csv.href = "/api/export/support.csv?mode=" + S.supMode;
  }

  function renderSupportTable() {
    var tb = $("supportTable");
    if (!tb || !S.supData) return;
    var D = S.supData;
    /* 赎回阈值用响应里的 outflowWatch，勿硬编码（缺字段时兜底 -50） */
    var ow = D.outflowWatch != null ? Number(D.outflowWatch) : -50;
    var title = $("supportTableTitle");
    if (title) {
      title.textContent = "放量日 / 赎回日列表（放量阈值见口径切换，赎回阈值 " + fmt(ow, 0) +
        "亿；点击日期可在第一部分累计线图中加载该日）";
    }
    var note = $("supportCountNote");
    if (note) {
      note.textContent = "放量日 " + (D.days || []).length + " 个 · 赎回日 " + (D.outflowDays || []).length + " 个";
    }
    /* 放量日 + 赎回日合并，按日期降序（最新在前）；两类在净流入符号上互斥，不会撞日期 */
    var rows = [];
    (D.days || []).forEach(function (r) {
      rows.push({ date: r.date, amount: r.amount, netflow: r.netflow, threshold: r.threshold, kind: "surge" });
    });
    (D.outflowDays || []).forEach(function (r) {
      rows.push({ date: r.date, amount: r.amount, netflow: r.netflow, threshold: ow, kind: "out" });
    });
    rows.sort(function (a, b) { return a.date < b.date ? 1 : (a.date > b.date ? -1 : 0); });
    var html = "";
    rows.forEach(function (r) {
      var badge = r.kind === "surge"
        ? "<span class='reason r-red'>放量</span>"
        : "<span class='reason r-green'>赎回</span>";
      html += "<tr class='link' data-date='" + r.date + "'><td>" + r.date + "</td>" +
        "<td>" + badge + "</td>" +
        "<td class='num'>" + fmt(r.amount, 1) + "</td>" +
        "<td class='num' style='color:" + (r.netflow > 0 ? C.red : C.green) + "'>" + sign(r.netflow, 1) + "</td>" +
        "<td class='num'>" + fmt(r.threshold, 1) + "</td></tr>";
    });
    tb.innerHTML = html || "<tr><td colspan='5'>当前口径下暂无放量日 / 赎回日</td></tr>";
    Array.prototype.forEach.call(tb.querySelectorAll("tr.link"), function (tr) {
      on(tr, "click", function () {
        /* 联动：第一部分累计线图加载该日 */
        loadCumDate(tr.getAttribute("data-date"));
        var el = $("chartCum");
        if (el && el.scrollIntoView) el.scrollIntoView({ behavior: "smooth", block: "center" });
      });
    });
    collapseList(tb, 10);
  }

  function loadSupport() {
    return fetchJSON("/api/support?mode=" + S.supMode)
      .then(function (d) { S.supData = d; clearError("chartSupAmt"); drawSupport(); })
      .catch(function (e) { flagError("chartSupAmt", e.message); });
  }

  Array.prototype.forEach.call(document.querySelectorAll("input[name='supMode']"), function (r) {
    on(r, "change", function () {
      if (r.checked) switchFlowMode(r.value);   // 与出货信号监测的口径切换联动
    });
  });

  /* ---------- 双向提醒（opt-in 浏览器通知，护盘放量 / 出货嫌疑各自当日不重复） ---------- */
  function currentThreshold() {
    if (S.supMode === "static") return cfg().surgeStatic || 100;
    var days = (S.supData && S.supData.days) || [];
    return days.length ? days[days.length - 1].threshold : (cfg().surgeStatic || 100);
  }
  /* 当前口径的反向（出货）阈值：static 用 outflowStatic，rolling 用最新反向放量日的动态阈值 */
  function currentOutflowThreshold() {
    var th = distThresholds();
    if (S.distMode === "static") return th.outflowStatic != null ? th.outflowStatic : -100;
    var days = (S.distData && S.distData.outflow) || [];
    return days.length ? days[days.length - 1].threshold : (th.outflowStatic != null ? th.outflowStatic : -100);
  }
  function latestNetflow() {
    var st = S.status;
    if (!st || !S.daily) return null;
    var ds = S.daily.dates, nf = S.daily.netflow;
    for (var i = ds.length - 1; i >= 0; i--) {
      if (nf[i] != null) return { date: ds[i], value: nf[i] };
    }
    return null;
  }
  function latestPremium() {
    var P = S.distData && S.distData.premium;
    if (!P || !P.dates.length) return null;
    for (var i = P.weighted.length - 1; i >= 0; i--) {
      if (P.weighted[i] != null) return { date: P.dates[i], value: P.weighted[i] };
    }
    return null;
  }
  function todayAmount() {
    var st = S.status;
    if (!st) return null;
    if (S.minuteDate === st.now && S.minuteBars.length) {
      var sum = 0;
      S.minuteBars.forEach(function (b) { sum += b; });
      return sum;
    }
    if (S.daily && S.daily.dates.length && S.daily.dates[S.daily.dates.length - 1] === st.now) {
      return S.daily.amount[S.daily.amount.length - 1];
    }
    return null;
  }
  function checkSurgeAlert() {
    if (!S.alertOn || typeof Notification === "undefined" || Notification.permission !== "granted") return;
    var st = S.status;
    if (!st) return;
    var amt = todayAmount();
    var th = currentThreshold();
    if (amt != null && th != null && amt > th && S.alertedDay !== st.now) {
      S.alertedDay = st.now;
      try {
        new Notification("护盘放量提醒", {
          body: st.now + " 20只ETF成交额已达 " + fmt(amt, 1) + " 亿，超过当前口径阈值 " + fmt(th, 1) + " 亿"
        });
      } catch (e) {}
    }
    /* 出货嫌疑：最新一日净流入 ≤ 反向阈值，或最新加权折溢价 ≤ 折价警戒线 */
    if (S.alertedDownDay === st.now) return;
    var outTh = currentOutflowThreshold();
    var nf = latestNetflow();
    var prem = latestPremium();
    var premWarn = distThresholds().premiumWarn;
    var hits = [];
    if (nf && outTh != null && nf.value <= outTh) {
      hits.push(nf.date + " 净流入 " + sign(nf.value, 1) + " 亿，低于反向阈值 " + fmt(outTh, 1) + " 亿");
    }
    if (prem && premWarn != null && prem.value <= premWarn) {
      hits.push(prem.date + " 加权折溢价 " + sign(prem.value, 2) + "%，触及折价警戒线 " + fmt(premWarn, 1) + "%");
    }
    if (hits.length) {
      S.alertedDownDay = st.now;
      try {
        new Notification("出货嫌疑提醒", { body: hits.join("；") });
      } catch (e) {}
    }
  }
  on($("btnAlert"), "click", function () {
    var btn = this;
    if (S.alertOn) {
      S.alertOn = false;
      btn.textContent = "开启放量/出货提醒";
      btn.className = "";
      return;
    }
    if (typeof Notification === "undefined") {
      btn.textContent = "此浏览器不支持通知";
      return;
    }
    Notification.requestPermission().then(function (p) {
      if (p === "granted") {
        S.alertOn = true;
        btn.textContent = "放量/出货提醒已开启";
        btn.className = "on";
        checkSurgeAlert();
      } else {
        btn.textContent = "通知权限被拒绝";
      }
    });
  });

  /* ============================================================
     第三部分 · 出货信号监测
     ============================================================ */
  function distThresholds() {
    return (S.distData && S.distData.thresholds) ||
      { outflowStatic: -100, premiumWarn: -0.3, amountP90: null, tailP90: null };
  }

  /* 图1：日度净流入红/绿柱（复用 /api/daily），反向放量日加深色描边 */
  function drawDistNf() {
    var D = S.daily, F = S.distData;
    if (!D || !D.dates || !D.dates.length || !F) return;
    var c = ensureChart("chartDistNf");
    if (!c) return;
    var source = D.source || [];
    var outSet = {};
    (F.outflow || []).forEach(function (r) { outSet[r.date] = 1; });
    var ow = outflowWatch();
    var data = D.netflow.map(function (v, i) {
      var st = { color: v == null ? "#c3cad4" : (v >= 0 ? C.red : C.green) };
      if (outSet[D.dates[i]]) { st.borderColor = C.ink; st.borderWidth = 1.5; }
      else if (v != null && v <= ow) { st.borderColor = "#065f46"; st.borderWidth = 2; }
      return { value: v, itemStyle: st };
    });
    c.setOption({
      grid: { top: 34, left: 16, right: 8, bottom: 56, containLabel: true },
      tooltip: { trigger: "axis", formatter: function (ps) {
        var i = ps[0].dataIndex, p = ps[0];
        var badge = source[i] === "official" ? "Choice官方"
                  : source[i] === "est" ? "份额估算" : "";
        var out = [p.axisValue + (outSet[p.axisValue] ? "（反向放量日）" : "")];
        out.push("净流入：" + (p.value == null ? "待公布" : sign(p.value, 2) + " 亿") +
                 (badge ? "　<span style='color:#8a93a3'>[" + badge + "]</span>" : ""));
        if (p.value != null && p.value <= ow) out.push(outflowWatchWarn());
        return out.join("<br/>");
      } },
      xAxis: { type: "category", data: D.dates, axisLabel: { hideOverlap: true } },
      yAxis: { type: "value", name: "亿元", scale: true, nameTextStyle: { align: "left" } },
      dataZoom: [ { type: "inside", xAxisIndex: 0, moveOnMouseMove: false, zoomOnMouseWheel: true },
                  { type: "slider", xAxisIndex: 0, height: 16, bottom: 14 } ],
      series: [ { name: "日度净流入", type: "bar", data: data, markLine: outflowWatchMarkLine() } ]
    }, true);
  }

  /* 图2：篮子折溢价率，weighted 实线 + equal 浅色虚线 + 0 轴与折价警戒线 */
  function drawDistPrem() {
    var F = S.distData;
    if (!F || !F.premium || !F.premium.dates.length) return;
    var c = ensureChart("chartDistPrem");
    if (!c) return;
    var P = F.premium, warn = distThresholds().premiumWarn;
    c.setOption({
      legend: { data: ["加权折溢价", "等权折溢价"], left: 8, top: 4,
                itemWidth: 16, itemHeight: 10 },
      grid: { top: 62, left: 16, right: 8, bottom: 56, containLabel: true },
      tooltip: { trigger: "axis", formatter: function (ps) {
        var out = [ps[0].axisValue];
        ps.forEach(function (p) {
          out.push(p.seriesName + "：" + (p.value == null ? "--" : sign(p.value, 3) + "%"));
        });
        return out.join("<br/>");
      } },
      xAxis: { type: "category", data: P.dates, axisLabel: { hideOverlap: true } },
      yAxis: { type: "value", name: "%", scale: true, nameTextStyle: { align: "left" } },
      dataZoom: [ { type: "inside", xAxisIndex: 0 }, { type: "slider", xAxisIndex: 0, height: 16, bottom: 14 } ],
      series: [
        { name: "加权折溢价", type: "line", data: P.weighted, connectNulls: true,
          showSymbol: true, symbolSize: 5,
          lineStyle: { width: 1.8, color: C.blue },
          /* 触及折价警戒线的点标红 */
          itemStyle: { color: function (p) {
            return (p.value != null && p.value <= warn) ? C.red : C.blue;
          } },
          markLine: { symbol: "none", data: [
            { yAxis: 0, lineStyle: { type: "dashed", width: 1, color: "#8a93a3" }, label: { show: false } },
            { yAxis: warn, lineStyle: { type: "dashed", width: 1.5, color: C.red },
              label: { formatter: "折价警戒线", position: "insideEndTop", color: C.red } }
          ] } },
        { name: "等权折溢价", type: "line", data: P.equal, connectNulls: true,
          showSymbol: false, lineStyle: { width: 1.2, color: "#a8c0f0", type: "dashed" },
          itemStyle: { color: "#a8c0f0" } }
      ]
    }, true);
  }

  /* 图3：尾盘成交占比，超 P90 的柱子换橙色；前面 null 区间裁剪掉 */
  function drawDistTail() {
    var F = S.distData;
    if (!F || !F.tail || !F.tail.dates.length) return;
    var c = ensureChart("chartDistTail");
    if (!c) return;
    var T = F.tail, p90 = (T.p90 != null ? T.p90 : distThresholds().tailP90);
    var start = 0;
    while (start < T.ratio.length && T.ratio[start] == null) start++;
    var dates = T.dates.slice(start);
    var p90pct = p90 != null ? p90 * 100 : null;
    var bars = T.ratio.slice(start).map(function (v) {
      if (v == null) return { value: null };
      var pct = v * 100;
      var hot = p90pct != null && pct > p90pct;
      return { value: +pct.toFixed(2), itemStyle: { color: hot ? C.orange : C.blue } };
    });
    c.setOption({
      grid: { top: 34, left: 16, right: 8, bottom: 56, containLabel: true },
      tooltip: { trigger: "axis", formatter: function (ps) {
        var p = ps[0];
        return [p.axisValue, "尾盘占比：" + (p.value == null ? "--" : fmt(p.value, 1) + "%") +
                (p90pct != null && p.value > p90pct ? "（超 P90）" : "")].join("<br/>");
      } },
      xAxis: { type: "category", data: dates, axisLabel: { hideOverlap: true } },
      yAxis: { type: "value", name: "%", min: 0, nameTextStyle: { align: "left" } },
      dataZoom: [ { type: "inside", xAxisIndex: 0 }, { type: "slider", xAxisIndex: 0, height: 16, bottom: 14 } ],
      series: [ { name: "尾盘成交占比", type: "bar", data: bars,
                  markLine: p90pct != null ? { symbol: "none", data: [
                    { yAxis: +p90pct.toFixed(2),
                      lineStyle: { type: "dashed", width: 1.5, color: C.orange },
                      label: { formatter: "P90 " + p90pct.toFixed(1) + "%", position: "insideEndTop",
                               color: "#b36a00" } }
                  ] } : undefined } ]
    }, true);
  }

  /* 嫌疑日表格 + 阈值说明 */
  function reasonBadge(r) {
    var cls = "r-gray";
    if (r.indexOf("大额净流出") >= 0) cls = "r-red";
    else if (r.indexOf("折价") >= 0 || r.indexOf("赎回超") >= 0) cls = "r-orange";
    return "<span class='reason " + cls + "'>" + r + "</span>";
  }
  function renderDistTable() {
    var F = S.distData, tb = $("distTable");
    if (!F || !tb) return;
    var th = F.thresholds || {};
    var note = $("distThreshNote");
    if (note) {
      note.textContent = "当前阈值：" +
        (F.mode === "rolling" ? "净流出 < 滚动P5（动态）" : "净流出 < " + fmt(th.outflowStatic, 1) + " 亿") +
        " ｜ 成交额P90 ≥ " + fmt(th.amountP90, 1) + " 亿" +
        " ｜ 折价 ≤ " + fmt(th.premiumWarn, 1) + "%" +
        (th.tailP90 != null ? " ｜ 尾盘占比P90 = " + (th.tailP90 * 100).toFixed(1) + "%" : "");
    }
    var html = "";
    (F.suspects || []).forEach(function (r) {
      var srcBadge = r.source === "official" ? "<span class='badge official'>Choice官方</span>"
                   : r.source === "est" ? "<span class='badge est'>份额估算</span>" : "--";
      /* 纯展示层补充：该日净流出超赎回监控线、而后端原因里还没有「大额净流出」时，
         追加橙色「赎回超50亿」标签（阈值取 config.outflowWatch） */
      var reasons = (r.reasons || []).slice();
      if (r.netflow != null && r.netflow <= outflowWatch() &&
          reasons.indexOf("大额净流出") < 0) {
        reasons.push("赎回超" + Math.abs(outflowWatch()) + "亿");
      }
      html += "<tr><td>" + r.date + "</td>" +
        "<td class='num'>" + fmt(r.amount, 1) + "</td>" +
        "<td class='num' style='color:" + (r.netflow > 0 ? C.red : C.green) + "'>" + sign(r.netflow, 1) + "</td>" +
        "<td class='num' style='color:" + (r.premiumW != null && r.premiumW <= (th.premiumWarn || 0) ? C.red : "inherit") + "'>" +
          (r.premiumW == null ? "--" : sign(r.premiumW, 3)) + "</td>" +
        "<td class='num'>" + (r.tailRatio == null ? "--" : (r.tailRatio * 100).toFixed(1)) + "</td>" +
        "<td>" + srcBadge + "</td>" +
        "<td>" + reasons.map(reasonBadge).join("") + "</td></tr>";
    });
    tb.innerHTML = html || "<tr><td colspan='7'>当前口径下暂无嫌疑日</td></tr>";
    collapseList(tb, 10);
    var csv = $("distCsv");
    if (csv) csv.href = "/api/export/distflow.csv?mode=" + S.distMode;
  }

  function drawDistflow() {
    drawDistNf();
    drawDistPrem();
    drawDistTail();
    renderDistTable();
  }

  function loadDistflow() {
    return fetchJSON("/api/distflow?mode=" + S.distMode)
      .then(function (d) { S.distData = d; clearError("chartDistNf"); drawDistflow(); })
      .catch(function (e) { flagError("chartDistNf", e.message); });
  }

  /* 两处口径切换器联动：放量信号与出货信号同步切换 */
  function syncModeRadios(mode) {
    Array.prototype.forEach.call(document.querySelectorAll("input[name='supMode'], input[name='distMode']"),
      function (r) { r.checked = (r.value === mode); });
  }
  function switchFlowMode(mode) {
    S.supMode = mode;
    S.distMode = mode;
    syncModeRadios(mode);
    loadSupport();
    loadDistflow();
  }
  Array.prototype.forEach.call(document.querySelectorAll("input[name='distMode']"), function (r) {
    on(r, "change", function () { if (r.checked) switchFlowMode(r.value); });
  });


  /* ============================================================
     第四部分 · 日度资金全景
     ============================================================ */
  function drawDaily() {
    var D = S.daily;
    if (!D || !D.dates || !D.dates.length) return;
    var dates = D.dates, amount = D.amount, netflow = D.netflow, idx = D.idx, source = D.source || [];

    var cumArr = [], acc = 0;
    for (var i = 0; i < netflow.length; i++) {
      if (netflow[i] != null) acc += netflow[i];
      cumArr.push(+acc.toFixed(1));
    }
    var ow = outflowWatch();
    var nfData = netflow.map(function (v) {
      if (v == null) return { value: null };
      var st = { color: v >= 0 ? C.red : C.green };
      if (v <= ow) { st.borderColor = "#065f46"; st.borderWidth = 2; }
      return { value: v, itemStyle: st };
    });

    function baseOption(title, barName, barData, tipFn, barMarkLine) {
      return {
        title: { text: title, left: 8, top: 4, padding: 0, textStyle: { fontSize: 14 } },
        legend: { data: [barName, "上证综指"], left: 8, top: 26, type: "scroll",
                  height: 24, itemWidth: 16, itemHeight: 10 },
        grid: { top: 76, left: 16, right: 8, bottom: 56, containLabel: true },
        tooltip: { trigger: "axis", formatter: tipFn },
        xAxis: { type: "category", data: dates, axisLabel: { hideOverlap: true } },
        yAxis: [
          { type: "value", name: "亿元", scale: true, nameTextStyle: { align: "left" } },
          { type: "value", name: "上证综指（点）", scale: true, nameTextStyle: { align: "right" }, splitLine: { show: false } }
        ],
        dataZoom: [ { type: "inside", xAxisIndex: 0, moveOnMouseMove: false, zoomOnMouseWheel: true },
                    { type: "slider", xAxisIndex: 0, height: 16, bottom: 14 } ],
        series: [
          { name: barName, type: "bar", data: barData, markLine: barMarkLine },
          { name: "上证综指", type: "line", yAxisIndex: 1, data: idx, connectNulls: true,
            showSymbol: false, lineStyle: { width: 1.6, color: C.orange }, itemStyle: { color: C.orange } }
        ]
      };
    }

    var c1 = ensureChart("chartDAmt");
    if (c1) {
      c1.setOption(baseOption("20只ETF日度成交额与上证综指", "20只ETF日度成交额合计",
        amount.map(function (v) { return { value: v, itemStyle: { color: C.blue } }; }),
        function (ps) {
          var out = [ps[0].axisValue];
          ps.forEach(function (p) {
            if (p.seriesType === "bar") out.push("当日成交额：" + fmt(p.value, 2) + " 亿");
            else out.push("上证综指：" + fmt(p.value, 2));
          });
          return out.join("<br/>");
        }), true);
    }

    var c2 = ensureChart("chartDNf");
    if (c2) {
      c2.setOption(baseOption("20只ETF日度净流入与上证综指", "20只ETF日度净流入",
        nfData,
        function (ps) {
          var i = ps[0].dataIndex, out = [ps[0].axisValue];
          ps.forEach(function (p) {
            if (p.seriesType === "bar") {
              var estTag = source[i] === "est" ? "（份额估算）" : "";
              out.push("当日净流入：" + (p.value == null ? "待公布" : sign(p.value, 2) + " 亿" + estTag));
            } else out.push("上证综指：" + fmt(p.value, 2));
          });
          if (netflow[i] != null && netflow[i] <= ow) out.push(outflowWatchWarn());
          if (cumArr[i] != null) out.push("累计净流入：" + sign(cumArr[i], 1) + " 亿");
          return out.join("<br/>");
        }, outflowWatchMarkLine()), true);
    }
  }

  /* ---------- 全市场宽基堆积图 ---------- */
  var BROAD_COLORS = ["#4c7bf3", "#d93630", "#e8862e", "#0aa06e", "#7b61c9", "#f0b429",
                      "#2aa7b8", "#c94f8b", "#6b8e23", "#8a6d3b", "#5a8fd5", "#946b00"];
  function drawBroad() {
    var B = S.broad;
    if (!B || !B.dates || !B.dates.length) return;
    var c = ensureChart("chartBroad");
    if (!c) return;
    var series = (B.cats || []).map(function (cat, i) {
      return { name: cat, type: "bar", stack: "broad", data: B.series[cat],
               itemStyle: { color: BROAD_COLORS[i % BROAD_COLORS.length] } };
    });
    series.push({
      name: "累计净流入", type: "line", yAxisIndex: 1, data: B.totalCum,
      showSymbol: false, lineStyle: { width: 2.2, color: C.ink }, itemStyle: { color: C.ink }
    });
    c.setOption({
      legend: { top: 2, left: 8, type: "scroll", height: 24, itemWidth: 12, itemHeight: 10 },
      grid: { top: 62, left: 16, right: 16, bottom: 56, containLabel: true },
      tooltip: { trigger: "axis", formatter: function (arr) {
        var tot = 0, out = [arr[0].axisValue];
        arr.forEach(function (p) {
          if (p.seriesType !== "bar") return;
          tot += (p.value || 0);
          if (p.value) {
            out.push("<span style='display:inline-block;width:8px;height:8px;border-radius:50%;background:" +
                     p.color + ";margin-right:5px'></span>" + p.seriesName + "：" + sign(p.value, 1) + " 亿");
          }
        });
        out.push("当日合计：" + sign(tot, 1) + " 亿");
        arr.forEach(function (p) {
          if (p.seriesType === "line" && p.value != null) out.push("累计净流入：" + sign(p.value, 0) + " 亿");
        });
        return out.join("<br/>");
      } },
      xAxis: { type: "category", data: B.dates, axisLabel: { hideOverlap: true } },
      yAxis: [
        { type: "value", name: "当日净流入（亿元）", scale: true, nameTextStyle: { align: "left" } },
        { type: "value", name: "累计净流入（亿元）", scale: true, nameTextStyle: { align: "right" },
          splitLine: { show: false } }
      ],
      dataZoom: [ { type: "inside", xAxisIndex: 0, moveOnMouseMove: false, zoomOnMouseWheel: true },
                  { type: "slider", xAxisIndex: 0, height: 16, bottom: 14 } ],
      series: series
    }, true);
  }

  /* ---------- 近一月分类净流入条件格式表（最近 22 个交易日，按列绝对值归一） ---------- */
  function renderBroadTable() {
    var B = S.broad, el = $("broadTable");
    if (!B || !B.dates || !B.dates.length || !el) return;
    var RN = 22, rows = [];
    for (var ri = B.dates.length - 1; ri >= 0 && rows.length < RN; ri--) rows.push(ri);
    var cols = ["合计"].concat(B.cats || []);
    var colMax = cols.map(function (c) {
      var m = 0;
      rows.forEach(function (i) {
        var v = c === "合计" ? B.total[i] : B.series[c][i];
        if (v != null && Math.abs(v) > m) m = Math.abs(v);
      });
      return m || 1;
    });
    function cellStyle(v, k) {
      if (v == null || !v) return "";
      var t = Math.min(1, Math.abs(v) / colMax[k]);
      if (t < 0.02) return "";
      var a = (0.06 + 0.5 * t).toFixed(3);
      return " style='background:" + (v > 0 ? "rgba(217,54,48," : "rgba(10,160,110,") + a + ");'";
    }
    function cellTxt(v, dec) {
      if (v == null) return "--";
      return (v > 0 ? "+" : "") + Number(v).toFixed(dec);
    }
    var html = "<thead><tr><th>日期</th>" +
      cols.map(function (c) { return "<th class='num'>" + c + "</th>"; }).join("") + "</tr></thead><tbody>";
    rows.forEach(function (i) {
      html += "<tr><td>" + B.dates[i] + "</td>";
      cols.forEach(function (c, k) {
        var v = c === "合计" ? B.total[i] : B.series[c][i];
        html += "<td class='num'" + cellStyle(v, k) + ">" + cellTxt(v, c === "合计" ? 1 : 2) + "</td>";
      });
      html += "</tr>";
    });
    html += "</tbody>";
    el.innerHTML = html;
    var tb = el.querySelector("tbody");
    if (tb) collapseList(tb, 10);
  }

  /* ============================================================
     数据加载编排
     ============================================================ */
  function loadLive() {
    if (S.loading) return Promise.resolve();
    S.loading = true;
    var jobs = [
      fetchJSON("/api/status").then(function (d) { S.status = d; renderStatus(); }),
      fetchJSON("/api/live/minutes").then(function (d) {
        S.minuteDate = d.date || "";
        S.minuteTimes = d.times || [];
        S.minuteBars = d.bars || [];
        S.minuteCloses = d.closes || [];
        clearError("chartMinute");
      }).catch(function (e) { flagError("chartMinute", e.message); }),
      fetchJSON("/api/live/snapshot").then(function (d) {
        if (d.idx && d.idx.preclose) S.preClose = Number(d.idx.preclose);
        renderEtfTable(d.list || []);
        clearError("etfTable");
      }).catch(function (e) { flagError("etfTable", e.message); }),
      fetchJSON("/api/daily").then(function (d) {
        S.daily = d;
        clearError("chartDAmt");
        drawDaily();
        if (S.distData) drawDistNf();   /* 出货监测图1 复用 daily 的净流入序列 */
        renderStatus();           /* 断更判断依赖 daily 的交易日列表 */
      }).catch(function (e) { flagError("chartDAmt", e.message); }),
      loadSupport(),
      loadDistflow()
    ];
    return Promise.all(jobs).then(function () {
      drawMinute();
      drawCum();
      checkSurgeAlert();
      S.loading = false;
    }, function () {
      drawMinute();
      drawCum();
      S.loading = false;
    });
  }

  function loadStatics() {
    fetchJSON("/api/typcase").then(function (d) {
      S.typcase = d;
      if (S.ovSup || S.ovNor) drawMinute();   /* 叠加开启时均值数据就绪后重画 */
    }).catch(function () { /* 叠加数据缺失不阻塞主图 */ });
    fetchJSON("/api/broad").then(function (d) {
      S.broad = d; clearError("chartBroad"); drawBroad(); renderBroadTable();
    }).catch(function (e) { flagError("chartBroad", e.message); });
    initCumPicker();
    loadTasks();
    setInterval(loadTasks, 300000);   /* 任务状态每 5 分钟自检 */
  }

  /* ============================================================
     区间框选求和：按住左/右键拖出一段，松手显示该区间柱状合计。
     只累加 type==="bar" 的系列（排除指数点位、累计线等折线）。
     ============================================================ */
  function rangeBrush(containerId, label, unit) {
    var el = $(containerId);
    if (!el || !el.parentNode) return;
    var wrap = el.parentNode;
    if (wrap.style.position !== "relative" && wrap.style.position !== "absolute") {
      wrap.style.position = "relative";
    }
    var band = document.createElement("div");
    band.className = "brush-band";
    var tip = document.createElement("div");
    tip.className = "brush-tip";
    wrap.appendChild(band);
    wrap.appendChild(tip);

    var dragging = false, x0 = 0, x1 = 0, SLIDER_H = 44;

    function rect() { return el.getBoundingClientRect(); }
    function localX(e) { return e.clientX - rect().left; }
    function localY(e) { return e.clientY - rect().top; }
    function hide() { band.style.display = "none"; tip.style.display = "none"; }
    function offsetInWrap() {
      var wr = wrap.getBoundingClientRect(), er = rect();
      return { ox: er.left - wr.left, oy: er.top - wr.top };
    }
    function drawBand(a, b) {
      var o = offsetInWrap();
      band.style.display = "block";
      band.style.left = (o.ox + Math.min(a, b)) + "px";
      band.style.top = o.oy + "px";
      band.style.width = Math.abs(b - a) + "px";
      band.style.height = el.clientHeight + "px";
    }
    function num(v) {
      if (v == null) return null;
      if (typeof v === "object" && "value" in v) v = v.value;
      return (typeof v === "number" && isFinite(v)) ? v : null;
    }
    function idxAt(x) {
      var inst = echarts.getInstanceByDom(el);
      if (!inst) return null;
      var o = inst.getOption();
      var cats = (o.xAxis && o.xAxis[0] && o.xAxis[0].data) || [];
      if (!cats.length) return null;
      /* 必须用 gridIndex 作 finder：{xAxisIndex:0} 实测返回 null */
      var p = inst.convertFromPixel({ gridIndex: 0 }, [x, 0]);
      if (!p || !isFinite(p[0])) return null;
      return Math.max(0, Math.min(cats.length - 1, Math.round(p[0])));
    }
    function compute(a, b) {
      var inst = echarts.getInstanceByDom(el);
      if (!inst) return;
      var o = inst.getOption();
      var cats = (o.xAxis && o.xAxis[0] && o.xAxis[0].data) || [];
      var i0 = idxAt(Math.min(a, b)), i1 = idxAt(Math.max(a, b));
      if (i0 == null || i1 == null || !cats.length) return;
      var sum = 0, hit = 0;
      (o.series || []).forEach(function (s) {
        if (s.type !== "bar") return;
        var d = s.data || [];
        for (var i = i0; i <= i1; i++) {
          var v = num(d[i]);
          if (v != null) { sum += v; hit++; }
        }
      });
      if (!hit) return;
      var span = i1 - i0 + 1;
      var txt = label + "合计 " + sum.toFixed(1) + " 亿元";
      if (span > 1) txt += "｜" + cats[i0] + " ~ " + cats[i1] + "（" + span + " " + (unit || "项") + "）";
      else txt += "｜" + cats[i0];
      var o2 = offsetInWrap();
      tip.textContent = txt;
      tip.style.display = "block";
      tip.style.left = (o2.ox + (a + b) / 2) + "px";
      tip.style.top = (o2.oy + 4) + "px";
    }

    el.addEventListener("mousedown", function (e) {
      if (e.button !== 0 && e.button !== 2) return;
      if (localY(e) > el.clientHeight - SLIDER_H) return;   // 底部是 dataZoom 滑块，别抢
      dragging = true;
      x0 = x1 = localX(e);
      drawBand(x0, x1);
      tip.style.display = "none";
      e.preventDefault();
    });
    el.addEventListener("contextmenu", function (e) { e.preventDefault(); });
    window.addEventListener("mousemove", function (e) {
      if (!dragging) return;
      x1 = localX(e);
      drawBand(x0, x1);
    });
    window.addEventListener("mouseup", function () {
      if (!dragging) return;
      dragging = false;
      if (Math.abs(x1 - x0) < 4) { hide(); return; }
      compute(x0, x1);
    });
  }

  /* ============================================================
     启动
     ============================================================ */
  rangeBrush("chartMinute", "成交额", "分钟");
  rangeBrush("chartDAmt", "成交额", "交易日");
  rangeBrush("chartDNf", "净流入", "交易日");
  rangeBrush("chartDistNf", "净流入", "交易日");
  rangeBrush("chartBroad", "净流入", "交易日");

  loadLive().then(function () {
    resetRemain();
    loadStatics();
  });
  setInterval(tick, 1000);
})();
