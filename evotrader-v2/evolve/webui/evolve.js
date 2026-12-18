/* 进化交易员 EvoTrader · 页面逻辑（阶段 B） */
(function () {
  "use strict";

  var $ = function (id) { return document.getElementById(id); };
  var tokenInput = $("token");
  tokenInput.value = localStorage.getItem("evolve_token") || "";
  tokenInput.addEventListener("change", function () {
    localStorage.setItem("evolve_token", tokenInput.value.trim());
  });

  function headers() {
    var h = { "Content-Type": "application/json" };
    var own = tokenInput.value.trim();
    var consoleTok = localStorage.getItem("agent_token") || "";
    // 独立服务器用 X-Evolve-Token；挂载进控制台时用控制台 token（X-Agent-Token）。
    if (own) h["X-Evolve-Token"] = own;
    if (consoleTok) h["X-Agent-Token"] = consoleTok;
    else if (own) h["X-Agent-Token"] = own;
    return h;
  }

  function api(path, opts) {
    opts = opts || {};
    opts.headers = headers();
    return fetch(path, opts).then(function (resp) {
      return resp.json().catch(function () { return { ok: false, error: "HTTP " + resp.status }; })
        .then(function (data) {
          if (!resp.ok) throw new Error(data.error || ("HTTP " + resp.status));
          return data;
        });
    });
  }

  function esc(s) {
    return String(s === null || s === undefined ? "" : s)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
  }

  function fmt(v, digits) {
    if (v === null || v === undefined || v === "") return "-";
    if (typeof v === "number") return v.toFixed(digits === undefined ? 2 : digits);
    return String(v);
  }

  function fmtUsdt(v) {
    if (v === null || v === undefined || v === "" || !isFinite(v)) return "-";
    var n = Number(v);
    var a = Math.abs(n).toLocaleString("en-US",
      {minimumFractionDigits: 2, maximumFractionDigits: 2});
    return (n >= 0 ? "+" : "-") + a + " USDT";
  }

  function fmtCapital(v) {
    if (v === null || v === undefined || v === "" || !isFinite(v)) return "-";
    return Number(v).toLocaleString("en-US", {maximumFractionDigits: 2});
  }

  function signCls(v) {
    if (typeof v !== "number" || v === 0) return "";
    return v > 0 ? "pos" : "neg";
  }

  /* 控制台 API 的 pct/win_rate 是比例值（0.04），页面显示需换算成百分比。 */
  function ratioPct(v, digits) {
    if (typeof v !== "number" || !isFinite(v)) return null;
    var pct = Math.abs(v) <= 1 ? v * 100 : v;
    return Number(pct.toFixed(digits === undefined ? 2 : digits));
  }

  /* entry_gate 可能是字符串（旧版）或对象（当前 API），统一成一句可读文案。 */
  function gateText(v) {
    if (typeof v === "string") return v;
    if (typeof v === "boolean") return v ? "可开仓" : "拦截";
    if (!v || typeof v !== "object") return "";
    if (v.can_open === true) return "可开仓";
    var labels = [];
    (v.blocked || []).forEach(function (item) {
      if (typeof item === "string") { labels.push(item); return; }
      if (item && typeof item === "object") {
        var label = item.label || item.reason;
        if (label) labels.push(String(label));
      }
    });
    return labels.length ? "拦截：" + labels.join("、") : "拦截";
  }

  function fmtTime(ts) {
    if (!ts) return "-";
    if (typeof ts !== "number") return String(ts);
    var d = new Date(ts * 1000);
    return d.toLocaleString("zh-CN", { hour12: false });
  }

  var MODE_LABEL = { learning: "🧠 纯学习", paper: "🧪 模拟盘测试", live: "🔒 实盘交易" };
  var MODE_BANNER = {
    learning: "当前：纯学习 — 后台持续进化与纸面回测，不向任何盘下单。",
    paper: "当前：模拟盘测试 — 最优策略推至 8788 模拟盘验证，不动真钱。",
    live: "当前：实盘交易 — 冠军策略按最新信号真实下单（仍受 8787 总开关保护）。"
  };
  // 顶部三档切换器：档位 → 徽章文案 / 一句话白话说明
  var MODE_META = {
    learning: { badge: "当前：🧠 纯学习", desc: "仅在后台进化攒策略，不对外下单" },
    paper:    { badge: "当前：🧪 模拟盘测试", desc: "最优策略推到 8788 模拟盘，不动真钱" },
    live:     { badge: "当前：🔒 实盘交易", desc: "策略可真实下单，仍受 8787 双重开关保护" }
  };
  var PHASE_LABEL = {
    idle: "空闲", running: "运行中", stopping: "停止中…", stopped: "已停止"
  };
  var MARK_LABEL = { useful: "有用", ignored: "忽略", star: "星标" };

  function applyMode(mode) {
    var badge = $("mode-badge");
    badge.className = "badge badge-" + mode;
    badge.textContent = MODE_LABEL[mode] || mode;
    $("risk-banner").textContent = MODE_BANNER[mode] || "";
    // 顶部三档切换器：大号徽章 + 一句话说明 + 当前档高亮
    var meta = MODE_META[mode] || { badge: "当前：" + mode, desc: "" };
    $("mode-dock-badge").textContent = meta.badge;
    $("mode-dock-badge").className = "dock-badge badge-" + mode;
    $("mode-dock-desc").textContent = meta.desc;
    ["learning", "paper", "live"].forEach(function (m) {
      var btn = $("tier-" + m);
      if (!btn) return;
      btn.classList.toggle("active", m === mode);
      btn.setAttribute("aria-pressed", m === mode ? "true" : "false");
    });
    // 模拟盘测试 / 实盘交易档位下高亮推荐「持续挂机进化」
    var recommended = (mode === "paper" || mode === "live");
    $("continuous-row").classList.toggle("recommended", recommended);
    $("continuous-reco").classList.toggle("hidden", !recommended);
    // 「live 真实下单 / paper 纸面成交」与顶部三档切换器严格联动，
    // 消除下单配置区与档位显示打架。
    var orderState = $("order-mode-state");
    var orderOn = $("in-order-enabled");
    if (mode === "learning") {
      orderState.textContent = "当前：🧠 纯学习 · 不下单（纸面推演仅在 paper 档启用）";
      orderOn.disabled = true;
    } else if (mode === "paper") {
      orderState.textContent = "当前：🧪 模拟盘测试 · paper 模拟盘真实下单（api-sim，免 LIVE 确认词）";
      orderOn.disabled = true;
    } else {
      orderState.textContent = "当前：🔒 实盘交易 · live 真实下单（需确认词 LIVE + broker 可用）";
      orderOn.disabled = false;
    }
  }

  function geneText(champion) {
    if (!champion || !champion.gene) return "尚未产生冠军";
    var g = champion.gene;
    var lines = [];
    lines.push("名称: " + (g.name || "-"));
    lines.push("入场: " + g.entry.type + "  " + JSON.stringify(g.entry.params));
    lines.push("方向: " + g.direction + "   风险/笔: " + (g.sizing ? g.sizing.risk_pct : "-") + "%");
    var x = g.exit || {};
    lines.push("出场: 止损 " + x.sl_pct + "% · 止盈 " + x.tp_pct +
      "% · 追踪 " + x.trail_pct + "% · 最长持仓 " + x.max_hold_bars + " 根");
    var m = champion.metrics || {};
    lines.push("训练段: 平均收益 " + fmt(m.avg_return_pct) + "% · 胜率 " +
      fmt(m.win_rate_pct) + "% · 最大回撤 " + fmt(m.max_dd_pct) + "% · 交易 " +
      fmt(m.trades, 0) + " 笔 · 得分 " + fmt(champion.fitness, 3));
    var v = (champion.valid && champion.valid.metrics) || {};
    if (v.trades !== undefined) {
      lines.push("验证段(样本外): 平均收益 " + fmt(v.avg_return_pct) + "% · 胜率 " +
        fmt(v.win_rate_pct) + "% · 回撤 " + fmt(v.max_dd_pct) + "% · 交易 " +
        fmt(v.trades, 0) + " 笔 · 得分 " +
        fmt(champion.valid && champion.valid.fitness, 3));
    }
    lines.push("产生于第 " + (champion.generation || "-") + " 代 · " + fmtTime(champion.ts));
    return lines.join("\n");
  }

  /* ---------------- 实时事件（深色时间线） ---------------- */
  var EV = { seq: 0, timer: null, inflight: false, series: [], best: null, wasActive: false };

  function appendLog(text, cls) {
    var box = $("live-log");
    var nearBottom = box.scrollTop + box.clientHeight > box.scrollHeight - 40;
    var line = document.createElement("span");
    line.className = "ev-line " + (cls || "");
    line.textContent = text;
    box.appendChild(line);
    while (box.children.length > 260) box.removeChild(box.firstChild);
    if (nearBottom) box.scrollTop = box.scrollHeight;
  }

  function eventLine(e) {
    var t = e.type;
    if (t === "run_start") {
      var how = e.continuous
        ? "持续挂机进化（每轮 " + e.target_generations + " 代，直到手动停止）"
        : "单次批处理 目标 " + e.target_generations + " 代";
      return ["▶ 开始运行：" + how + " · 模式 " +
        (MODE_LABEL[e.mode] || e.mode) + " · LLM " +
        (e.llm_enabled ? "启用（max_tokens=" + e.llm_max_tokens + "）" : "关闭"), "ev-run"];
    }
    if (t === "round_start") {
      return ["↻ 第 " + e.round + " 轮开始（本轮 " + e.target_generations + " 代）", "ev-run"];
    }
    if (t === "round_end") {
      return ["✓ 第 " + e.round + " 轮完成：" + e.generations + " 代 · 累计 " +
        e.total_generations + " 代，自动进入下一轮", "ev-gen"];
    }
    if (t === "population_ready") {
      return ["种群初始化：共 " + e.population_size + " 个候选", "ev-gen"];
    }
    if (t === "generation_start") {
      return ["— 第 " + e.generation + " 代开始（" + e.population_size + " 个候选待回测）", "ev-gen"];
    }
    if (t === "candidate") {
      var s = "  第 " + e.generation + " 代 [" + e.index + "/" + e.total + "] " +
        (e.name || "-") + (e.origin ? "(" + e.origin + ")" : "") +
        " 得分 " + fmt(e.fitness, 3) +
        " · 收益 " + fmt(e.avg_return_pct) + "%" +
        " · 胜率 " + fmt(e.win_rate_pct) + "%" +
        " · 回撤 " + fmt(e.max_dd_pct) + "%" +
        " · 交易 " + fmt(e.trades, 0);
      return [s, "ev-cand"];
    }
    if (t === "llm") {
      return ["  LLM[" + llmLabel(e.provider) + "] " + (e.ok ? "成功" : "失败") +
        " · 候选 " + (e.candidates || 0) +
        (e.error ? " · " + e.error : ""), e.ok ? "ev-ok" : "ev-warn"];
    }
    if (t === "generation_end") {
      return ["✓ 第 " + e.generation + " 代完成：冠军 " + (e.champion || "-") +
        " · 得分 " + fmt(e.fitness, 3) +
        (e.llm_provider ? " · LLM " + llmLabel(e.llm_provider) : ""), "ev-ok"];
    }
    if (t === "generation_aborted") {
      return ["✕ 第 " + e.generation + " 代中止：已评估 " + e.scored + "/" + e.total +
        "（停止请求）", "ev-warn"];
    }
    if (t === "stop_requested") {
      return ["⏹ 收到停止请求，等当前原子小步完成…", "ev-warn"];
    }
    if (t === "run_end") {
      return ["■ 运行结束" + (e.stopped ? "（已停止）" : "") +
        " · 完成 " + e.generation + " 代 · 最佳得分 " + fmt(e.best_fitness, 3) +
        (e.error ? " · 错误：" + e.error : ""), "ev-run"];
    }
    if (t === "error") {
      return ["!! 错误[" + (e.stage || "run") + "]：" + (e.message || "未知错误"), "ev-err"];
    }
    if (t === "data_loaded") {
      var errs = (e.errors || []);
      return ["◈ 行情加载：" + (e.source || "-") + " / " + (e.interval || "-") +
        " / " + (e.symbols || []).join(",") + " · 可用 " + (e.usable || 0) + " 个标的" +
        (errs.length ? " · 警告 " + errs.join("；") : ""), "ev-gen"];
    }
    if (t === "data_config") {
      return ["⚙ 数据配置切换：" + (e.source || "-") + " / " + (e.interval || "-") +
        " / " + (e.symbols || []).join(",") + " · " + (e.bars || "-") + " 根", "ev-gen"];
    }
    if (t === "decision") {
      return ["◆ 决策卡：第 " + e.generation + " 代 · " + (e.champion || "-") +
        " · 得分 " + fmt(e.fitness, 3) + (e.provider ? " · LLM " + llmLabel(e.provider) : ""), "ev-ok"];
    }
    if (t === "experience") {
      return ["▣ 经验卡：" + (e.title || e.id || "-"), "ev-ok"];
    }
    return ["· " + t + " " + JSON.stringify(e), "ev-dim"];
  }

  function drawSpark() {
    var canvas = $("live-spark");
    var dpr = window.devicePixelRatio || 1;
    var w = canvas.clientWidth || 400;
    var h = 56;
    canvas.width = Math.round(w * dpr);
    canvas.height = Math.round(h * dpr);
    var ctx = canvas.getContext("2d");
    if (!ctx) return;
    ctx.scale(dpr, dpr);
    ctx.clearRect(0, 0, w, h);
    var data = EV.series;
    if (data.length < 2) return;
    var min = Math.min.apply(null, data);
    var max = Math.max.apply(null, data);
    var span = (max - min) || 1;
    var pad = 6;
    var stepX = (w - pad * 2) / (data.length - 1);
    function x(i) { return pad + i * stepX; }
    function y(v) { return h - pad - ((v - min) / span) * (h - pad * 2); }
    ctx.beginPath();
    ctx.moveTo(x(0), y(data[0]));
    for (var i = 1; i < data.length; i++) ctx.lineTo(x(i), y(data[i]));
    ctx.strokeStyle = "#4fd1c5";
    ctx.lineWidth = 1.5;
    ctx.stroke();
    var grad = ctx.createLinearGradient(0, 0, 0, h);
    grad.addColorStop(0, "rgba(79, 209, 197, .28)");
    grad.addColorStop(1, "rgba(79, 209, 197, 0)");
    ctx.lineTo(x(data.length - 1), h - pad);
    ctx.lineTo(x(0), h - pad);
    ctx.closePath();
    ctx.fillStyle = grad;
    ctx.fill();
    var last = data[data.length - 1];
    ctx.beginPath();
    ctx.arc(x(data.length - 1), y(last), 2.5, 0, Math.PI * 2);
    ctx.fillStyle = "#4fd4c5";
    ctx.fill();
  }

  function applyEvent(e) {
    if (!e || typeof e !== "object") return;
    if (e.type === "run_start") {
      EV.best = null;
      EV.series = [];
      $("live-log").innerHTML = "";
      $("live-best").textContent = "-";
      $("live-candidate").textContent = "-";
      $("live-bar").style.width = "0%";
      $("live-gen").textContent = "-";
      $("live-llm").textContent = "-";
    }
    if (e.type === "candidate") {
      if (typeof e.fitness === "number") {
        EV.series.push(e.fitness);
        if (EV.series.length > 400) EV.series = EV.series.slice(-400);
        drawSpark();
        if (EV.best === null || e.fitness > EV.best) {
          EV.best = e.fitness;
          $("live-best").textContent = fmt(EV.best, 3);
        }
      }
      var total = e.total || 0;
      if (total > 0) $("live-bar").style.width = Math.round(100 * e.index / total) + "%";
      $("live-candidate").textContent = e.index + " / " + total;
      $("live-gen").textContent = String(e.generation || "-");
    }
    if (e.type === "llm") {
      $("live-llm").textContent = llmLabel(e.provider) + " · " +
        (e.ok ? "成功 · 候选 " + (e.candidates || 0) : "失败");
    }
    if (e.type === "run_end") {
      $("live-bar").style.width = "100%";
      setTimeout(refreshAll, 600);
    }
    if (e.type === "decision" || e.type === "experience") {
      setTimeout(loadDecisions, 600);
    }
    var line = eventLine(e);
    appendLog(line[0], line[1]);
  }

  function pollEvents() {
    if (EV.inflight) return;
    EV.inflight = true;
    api("/api/evolve/events?since_seq=" + encodeURIComponent(EV.seq) + "&limit=200")
      .then(function (d) {
        (d.events || []).forEach(applyEvent);
        if (typeof d.latest_seq === "number" && d.latest_seq > EV.seq) {
          EV.seq = d.latest_seq;
        }
        $("live-seq").textContent = "seq " + EV.seq;
      })
      .catch(function (e) {
        appendLog("!! 事件拉取失败：" + e.message, "ev-err");
      })
      .then(function () { EV.inflight = false; });
  }

  function startEventPolling() {
    if (EV.timer) return;
    pollEvents();
    EV.timer = setInterval(pollEvents, 1500);
  }

  function stopEventPolling(finalFetch) {
    if (EV.timer) {
      clearInterval(EV.timer);
      EV.timer = null;
    }
    if (finalFetch) pollEvents();
  }

  function syncPolling(st) {
    var active = !!st.running || st.phase === "running" || st.phase === "stopping";
    if (active) {
      EV.wasActive = true;
      startEventPolling();
    } else {
      stopEventPolling(EV.wasActive);
      EV.wasActive = false;
      // 页面刷新/极短运行结束时事件轮询尚未启动：按服务端 seq 补拉一次，
      // 保证时间线与结果不是空的。
      if (typeof st.event_seq === "number" && st.event_seq > EV.seq && !EV.inflight) {
        pollEvents();
      }
    }
    var dot = $("live-dot");
    dot.className = "live-dot" + (st.phase === "running" ? " on" :
      (st.phase === "stopping" ? " stopping" : ""));
    $("live-phase").textContent = PHASE_LABEL[st.phase] || st.phase || "-";
    if (typeof st.current_generation === "number" && st.current_generation > 0) {
      $("live-gen").textContent = String(st.current_generation);
    }
    $("btn-start").disabled = active;
    $("btn-stop").disabled = !active;
  }

  /* ---------------- 状态 / 表单 ---------------- */
  var llmTouched = false;
  var dataTouched = false;
  var liveTouched = false;
  var assistReady = false;
  var continuousSwitching = false;   // 开关请求在途时，不让状态轮询回弹勾选

  function providerStateText(llm) {
    var lines = [];
    (llm.providers || []).forEach(function (p) {
      var role = p.role === "fallback" ? "兜底" : "主端点";
      var state = !p.enabled ? "未启用" : (p.configured ? "已配置" : "未配置");
      var key = p.has_key ? ("Key " + (p.key_mask || "已设置")) : "无 Key";
      var active = p.active ? " · 本次使用" : "";
      lines.push(role + " " + llmLabel(p.name) + "：" + state +
        (p.base_url ? " · " + p.base_url : "") +
        (p.model ? " · " + p.model : "") +
        " · " + key + active +
        (p.last_error ? " · 最近错误：" + p.last_error : ""));
    });
    if (llm.latest_provider) {
      lines.push("最近一次成功 provider：" + llmLabel(llm.latest_provider));
    }
    return lines.join("\n");
  }

  function fillLlmForm(llm) {
    // 在线端点 / Key / 分级模型已收口到个人中心，此处不再有对应输入框。
    // 只保留进化引擎专属超参。
    $("in-timeout").value = llm.timeout_sec || 60;
    $("in-max-tokens").value = llm.max_tokens || 4096;
    $("in-per-round").value = (llm.generate_per_round === undefined
      ? 2 : llm.generate_per_round);
    $("in-llm-enabled").checked = !!llm.enabled;
  }

  function fillProfileLink(p) {
    var dot = $("plb-dot"), text = $("plb-text"), box = $("profile-readout");
    if (!p || !p.linked) {
      dot.className = "plb-dot off";
      text.textContent = (p && p.message) || "个人中心未配置大模型";
      box.hidden = true;
      return;
    }
    dot.className = "plb-dot " + (p.enabled ? "on" : "warn");
    text.textContent = p.message || "已联动个人中心大模型配置";
    box.hidden = false;
    $("pr-base").textContent = p.base_url || "-";
    $("pr-model").textContent = p.model || "-";
    $("pr-fast").textContent = p.effective_fast || "-";
    $("pr-reason").textContent = p.effective_reasoning || "-";
    $("pr-local").textContent = p.local_base_url
      ? (p.local_base_url + (p.local_model ? " · " + p.local_model : ""))
      : "未配置（仅在线）";
    $("pr-key").textContent = p.api_key_set ? (p.api_key_masked || "已设置") : "未设置";
  }

  function fillDataForm(d) {
    $("sel-source").value = d.source || "binance";
    $("sel-interval").value = d.interval || "15m";
    $("in-symbols").value = (d.symbols || []).join(",");
    $("in-bars").value = d.bars || 7200;
    $("in-console-dir").value = d.console_data_dir || "";
  }

  function fillLiveForm(lv) {
    if (!lv) return;
    $("in-paper-enabled").checked = !!lv.paper_enabled;
    // 账户权益自动同步（去掉写死 1000）：只有 learning 离线推演且外部账户
    // 连不上时，才允许使用可编辑的回退值 1000。
    var acct = lv.account || {};
    var src = $("equity-source");
    var eqInput = $("in-paper-equity");
    if (acct.ok && acct.equity) {
      eqInput.value = Math.round(acct.equity * 100) / 100;
      eqInput.readOnly = true;
      src.textContent = "🟢 " + (acct.label || ("自动同步自 " + acct.source)) +
        " · 权益 " + fmt(acct.equity, 2) + " / 可用 " +
        fmt(acct.available || acct.equity, 2) + " USDT";
    } else if (acct.fallback_allowed) {
      eqInput.readOnly = false;
      eqInput.value = acct.fallback_equity || 1000;
      src.textContent = "⚪ learning 离线推演 · 外部账户不可读，可编辑回退值 1000";
    } else {
      eqInput.readOnly = true;
      src.textContent = "🔴 账户权益同步失败：" + (acct.error || "未知原因");
    }
    $("in-order-enabled").checked = !!lv.order_enabled;
    $("in-live-symbol").value = lv.symbol || "BTC/USDT:USDT";
    $("in-live-leverage").value = lv.leverage || 5;
    $("in-live-notional").value = lv.notional_usdt || 50;
    $("in-live-maxnotional").value = Math.round((lv.max_notional_pct || 0.2) * 100);
    $("in-live-maxpos").value = lv.max_positions || 3;
    $("in-live-maxdd").value = Math.round((lv.max_daily_loss_pct || 0.06) * 100);
  }

  function renderStatus(st) {
    applyMode(st.mode);
    $("st-phase").textContent = PHASE_LABEL[st.phase] || st.phase || "-";
    $("st-gen").textContent = st.generation;
    $("st-best").textContent = fmt(st.best_fitness, 3);
    $("st-exec").textContent = st.executor_ready
      ? ("已接入" + (st.broker && st.broker.env ? " · " + st.broker.env : ""))
      : "未接入（不会下单）";
    var d = st.data || {};
    $("st-source").textContent = (d.source || "-") + " / " +
      (d.symbols || []).join(",") + " / " + (d.interval || "-") + " / " +
      fmt(d.bars, 0) + " 根";
    var n = st.notify || {};
    $("st-notify").textContent = n.enabled
      ? ("已启用 → " + (n.targets || 0) + " 个目标")
      : ("未启用" + (n.reason ? "（" + n.reason + "）" : ""));
    var err = $("st-error");
    if (st.last_error) {
      err.textContent = "最近错误：" + st.last_error;
      err.classList.remove("hidden");
    } else {
      err.classList.add("hidden");
    }
    $("champion-box").textContent = geneText(st.champion);
    if (EV.best === null && typeof st.best_fitness === "number") {
      $("live-best").textContent = fmt(st.best_fitness, 3);
    }

    var llm = st.llm || {};
    if (!llmTouched) fillLlmForm(llm);
    $("llm-state").textContent = llm.ready
      ? "已就绪" + (llm.has_key ? " · Key " + llm.key_mask : " · 无 Key")
      : "未就绪" + (llm.last_error ? "：" + llm.last_error : "");
    $("llm-provider-state").textContent = providerStateText(llm);

    var dataChip = $("data-state");
    if (d.loaded) {
      dataChip.textContent = "已加载 " + (d.train_segments || 0) + " 个训练段";
      dataChip.className = "chip ok";
    } else {
      dataChip.textContent = "未加载";
      dataChip.className = "chip";
    }
    if (!dataTouched) fillDataForm(d);
    if (!liveTouched) fillLiveForm(st.live);

    var assist = st.assist || {};
    assistReady = !!(assist.enabled && assist.llm_ready);
    var aChip = $("assist-state");
    if (!assist.enabled) {
      aChip.textContent = "已关闭";
      aChip.className = "chip warn";
    } else if (assist.llm_ready) {
      aChip.textContent = "就绪";
      aChip.className = "chip ok";
    } else {
      aChip.textContent = "需配置 LLM";
      aChip.className = "chip warn";
    }
    $("btn-assist").disabled = !assistReady;

    $("btn-stop").textContent = (st.phase === "stopping") ? "停止中…" : "停止";

    // 运行方式状态区：单次 N 代（剩余 X 代）/ 持续挂机（第 X 轮 · 累计 Y 代）
    var active = !!st.running || st.phase === "running" || st.phase === "stopping";
    if (!continuousSwitching) {
      $("in-continuous").checked = !!(st.continuous && active);
    }
    var stateEl = $("run-mode-state");
    if (active && st.continuous) {
      stateEl.textContent = "当前：持续挂机进化中（第 " + (st.round || 0) +
        " 轮 / 累计 " + (st.total_generations || 0) + " 代）";
      stateEl.className = "run-state";
    } else if (active) {
      stateEl.textContent = "当前：单次 " + (st.target_generations || 0) +
        " 代（剩余 " + (st.remaining_generations || 0) + " 代）";
      stateEl.className = "run-state";
    } else {
      stateEl.textContent = "当前：未运行" +
        (st.continuous ? "（上次为持续挂机进化）" : "");
      stateEl.className = "run-state idle";
    }
    syncPolling(st);
  }

  function renderResults(data) {
    var rows = (data.results || []).slice().reverse();
    var tbody = $("results-body");
    if (!rows.length) {
      tbody.innerHTML = '<tr><td colspan="11" class="empty">暂无数据</td></tr>';
      return;
    }
    tbody.innerHTML = rows.map(function (r) {
      var c = r.champion || {};
      var m = c.metrics || {};
      var vf = c.valid && c.valid.fitness;
      var origin = (c.gene && c.gene.meta && c.gene.meta.origin) || "-";
      return "<tr>" +
        "<td>" + esc(r.generation) + "</td>" +
        "<td>" + esc(fmtTime(r.ts)) + "</td>" +
        "<td>" + esc(c.name || "-") + "</td>" +
        "<td>" + esc(fmt(c.fitness, 3)) + "</td>" +
        "<td class=\"" + signCls(m.avg_return_pct) + "\">" + esc(fmt(m.avg_return_pct)) + "</td>" +
        "<td>" + esc(fmt(m.win_rate_pct)) + "</td>" +
        "<td>" + esc(fmt(m.max_dd_pct)) + "</td>" +
        "<td>" + esc(fmt(m.trades, 0)) + "</td>" +
        "<td>" + esc(fmt(vf, 3)) + "</td>" +
        "<td>" + esc(origin) + "</td>" +
        "<td>" + esc(llmLabel(r.llm_provider)) + "</td>" +
        "</tr>";
    }).join("");
  }

  function renderPopulation(data) {
    var items = data.population || [];
    var tbody = $("pop-body");
    if (!items.length) {
      tbody.innerHTML = '<tr><td colspan="7" class="empty">暂无数据</td></tr>';
      return;
    }
    tbody.innerHTML = items.map(function (it) {
      var g = it.gene || {};
      var m = it.metrics || {};
      var origin = (g.meta && g.meta.origin) || "-";
      return "<tr>" +
        "<td>" + esc(g.name || "-") + "</td>" +
        "<td>" + esc(origin) + "</td>" +
        "<td>" + esc(fmt(it.fitness, 3)) + "</td>" +
        "<td class=\"" + signCls(m.avg_return_pct) + "\">" + esc(fmt(m.avg_return_pct)) + "</td>" +
        "<td>" + esc(fmt(m.win_rate_pct)) + "</td>" +
        "<td>" + esc(fmt(m.max_dd_pct)) + "</td>" +
        "<td>" + esc(fmt(m.trades, 0)) + "</td>" +
        "</tr>";
    }).join("");
  }

  /* ---------------- 决策卡 ---------------- */
  /* ---------------- E1/E4/E5 新增渲染辅助（优雅降级：字段缺失返回空串，不报错） ---------------- */
  function hasNum(v) { return typeof v === "number" && isFinite(v); }
  function hasText(v) { return v !== null && v !== undefined && v !== ""; }

  /* E1: 最差品种收益 / 收益差，渲染为 mini-kv 表格行（有字段才显示） */
  function e1Row(c) {
    var worst = hasNum(c.worst_symbol_return_pct) ? fmt(c.worst_symbol_return_pct) : null;
    var spread = hasNum(c.return_spread_pct) ? fmt(c.return_spread_pct) : null;
    if (!worst && !spread) return "";
    var label = (worst && spread) ? "最差品种 / 收益差"
      : (worst ? "最差品种收益" : "收益差");
    var parts = [];
    if (worst) parts.push("最差品种收益 " + worst + "%");
    if (spread) parts.push("收益差 " + spread + "%");
    return '<tr><td>' + esc(label) + '</td><td>' +
      esc(parts.join(" · ")) + '</td></tr>';
  }

  /* E4: 已评估 N 个基因，渲染为 dcard-meta 小字（有才显示） */
  function e4Span(c) {
    if (!hasNum(c.evaluated_count)) return "";
    return '<span>已评估 ' + esc(fmt(c.evaluated_count, 0)) + ' 个基因</span>';
  }

  /* E5: 数据指纹/种子/代码版本/run_id + 血统，渲染为 dcard-meta tooltip 小字（有才显示） */
  function fpText(v) {
    if (!hasText(v)) return "";
    if (typeof v === "object") {
      try { return JSON.stringify(v); } catch (e) { return ""; }
    }
    return String(v);
  }
  function e5Span(c) {
    var parts = [];
    var fp = fpText(c.dataset_fingerprint);
    if (fp) parts.push("指纹 " + fp);
    if (hasText(c.seed)) parts.push("种子 " + c.seed);
    if (hasText(c.code_version)) parts.push("版本 " + c.code_version);
    if (hasText(c.run_id)) parts.push("run_id " + c.run_id);
    if (!parts.length) return "";
    return '<span class="nowrap" title="' + esc(parts.join(" | ")) + '">' +
      esc(parts[0]) + '</span>';
  }
  function lineageSpan(c) {
    var g = c.gene;
    var p = g && g.meta && g.meta.parents;
    if (!hasText(p)) return "";
    var txt = Array.isArray(p) ? p.join("、") : String(p);
    return '<span class="nowrap" title="血统: ' + esc(txt) + '">血统 ' + esc(txt) + '</span>';
  }

  /* E7: test 段 metrics（最终样本外三段），渲染为 mini-kv 表格行（有字段才显示） */
  function e7Row(c) {
    var t = c.test;
    if (!t || typeof t !== "object") return "";
    var avg = hasNum(t.avg_return_pct) ? fmt(t.avg_return_pct) : null;
    var trades = hasNum(t.trades) ? fmt(t.trades, 0) : null;
    var fit = hasNum(t.fitness) ? fmt(t.fitness, 3) : null;
    if (!avg && !trades && !fit) return "";
    var parts = [];
    if (avg) parts.push("收益 " + avg + "%");
    if (trades) parts.push("交易 " + trades + " 笔");
    if (fit) parts.push("得分 " + fit);
    var win = hasNum(t.win_rate_pct) ? fmt(t.win_rate_pct) : null;
    var dd = hasNum(t.max_dd_pct) ? fmt(t.max_dd_pct) : null;
    if (win) parts.push("胜率 " + win + "%");
    if (dd) parts.push("回撤 " + dd + "%");
    return '<tr><td>样本外 test（三段）</td><td>' + esc(parts.join(" · ")) + '</td></tr>';
  }

  /* E7: valid_gate 门槛标记（{passed, reason}）+ 未过原因，渲染为 dcard-meta 小字（有才显示） */
  function e7ValidSpan(c) {
    if (!c.valid_gate || typeof c.valid_gate.passed !== "boolean") return "";
    var badge = c.valid_gate?.passed
      ? '<span class="chip ok">验证通过</span>'
      : '<span class="chip warn">验证未过</span>';
    var reason = hasText(c.valid_gate?.reason) ? esc(c.valid_gate?.reason) : "";
    var title = reason ? ' title="' + reason + '"' : "";
    return '<span class="nowrap"' + title + '>' + badge +
      (reason ? '（' + reason + '）' : '') + '</span>';
  }

  /* E6: walk-forward 各折结果列表（有字段才显示），渲染为 dcard-meta 多行小字 */
  function e6WalkHtml(c) {
    var wf = c.walk_forward;
    if (!Array.isArray(wf) || !wf.length) return "";
    var items = wf.filter(function (f) {
      return f && typeof f === "object";
    }).map(function (f) {
      var parts = ["折 " + (hasText(f.fold) ? f.fold : "-")];
      if (hasNum(f.train_fitness)) parts.push("训 " + fmt(f.train_fitness, 3));
      if (hasNum(f.valid_fitness)) parts.push("验 " + fmt(f.valid_fitness, 3));
      if (hasNum(f.test_fitness)) parts.push("test " + fmt(f.test_fitness, 3));
      return esc(parts.join(" · "));
    });
    if (!items.length) return "";
    return '<div class="wf-list" style="grid-column:1/-1;font-size:.8em;color:#94a3b8;">' +
      '<b>walk-forward 各折：</b>' + items.join("　") + '</div>';
  }

  /* E8: 成本压力测试，读 c.cost_stress = {train_ret, stressed_ret, decay_pct}，
     渲染为 dcard-meta 小字 "成本压力：正常 X% → 2×成本 Y%（衰减 Z%）"（有才显示） */
  function e8CostSpan(c) {
    var cs = c.cost_stress;
    if (!cs || typeof cs !== "object") return "";
    var normal = hasNum(cs.train_ret) ? fmt(cs.train_ret) : null;
    var stressed = hasNum(cs.stressed_ret) ? fmt(cs.stressed_ret) : null;
    var decay = hasNum(cs.decay_pct) ? fmt(cs.decay_pct) : null;
    if (!normal && !stressed && !decay) return "";
    var parts = [];
    if (normal) parts.push("正常 " + normal + "%");
    if (stressed) parts.push("2×成本 " + stressed + "%");
    if (decay) parts.push("衰减 " + decay + "%");
    return '<span class="nowrap" title="' + esc(parts.join(" | ")) + '">' +
      esc("成本压力：" + parts.join(" → ")) + '</span>';
  }

  /* E9: 种群多样性统计，读 c.population_diversity = {n, unique_shapes, avg_distance,
     min_distance, max_distance}，渲染为 dcard-meta tooltip 小字（有才显示） */
  function e9DivSpan(c) {
    var dv = c.population_diversity;
    if (!dv || typeof dv !== "object") return "";
    var n = hasNum(dv.n) ? fmt(dv.n, 0) : null;
    var us = hasNum(dv.unique_shapes) ? fmt(dv.unique_shapes * 100, 1) + "%" : null;
    var avg = hasNum(dv.avg_distance) ? fmt(dv.avg_distance, 3) : null;
    var minD = hasNum(dv.min_distance) ? fmt(dv.min_distance, 3) : null;
    var maxD = hasNum(dv.max_distance) ? fmt(dv.max_distance, 3) : null;
    if (!us && !avg) return "";
    var parts = [];
    if (us) parts.push("唯一形状 " + us);
    if (avg) parts.push("平均距离 " + avg);
    if (minD) parts.push("最近 " + minD);
    if (maxD) parts.push("最远 " + maxD);
    var title = n ? "多样性 n=" + n : "";
    return '<span class="nowrap" title="' + esc(title + (parts.length ? " | " + parts.join(" | ") : "")) + '">' +
      esc("多样性 " + parts.join(" · ")) + '</span>';
  }

  // 统一 LLM 标签中文映射（仅渲染层，不改后端枚举值/落盘日志原文）
  // local_ollama/primary -> 本地 Qwen3:14B
  // online_fallback/fallback/online -> 在线兜底 (DeepSeek)
  // rule_fallback -> 纯规则/随机变异；disabled/未开启 -> 已暂停 AI
  function llmLabel(v) {
    if (!hasText(v)) return "已暂停 AI";
    var s = String(v).trim();
    var l = s.toLowerCase();
    if (l === "local_ollama" || l === "primary") return "本地 Qwen3:14B";
    if (l === "online_fallback" || l === "fallback" || l === "online") return "在线兜底 (DeepSeek)";
    if (l === "rule_fallback") return "纯规则/随机变异";
    if (l === "disabled" || l === "off" || l === "none" || l === "未开启") return "已暂停 AI";
    return s;
  }

  function renderDecisions(d) {
    var cards = d.cards || [];
    $("dec-count").textContent = d.total || cards.length;
    var grid = $("decisions-grid");
    if (!cards.length) {
      grid.innerHTML = '<p class="empty">暂无决策卡，运行一代后自动生成。</p>';
      return;
    }
    grid.innerHTML = cards.map(function (c) {
      var train = c.train || {};
      var valid = c.valid || {};
      var data = c.data || {};
      var hasUsdt = [c.expected_return_usdt, c.train_return_usdt,
                     c.valid_return_usdt].some(function (v) {
        return v !== null && v !== undefined;
      });
      var usdtNote = c.usdt_note ||
        (hasUsdt ? "USDT 按原始精度收益换算" : "");
      return '<article class="dcard">' +
        '<div class="dcard-top">' +
          '<span class="dcard-gen">第 ' + esc(c.generation) + ' 代</span>' +
          '<span class="tag">' + esc(c.mode || "-") + '</span>' +
          '<span class="dcard-time">' + esc(fmtTime(c.ts)) + '</span>' +
        '</div>' +
        '<h3>' + esc(c.champion || "-") +
          '<span class="origin">来源 ' + esc(c.origin || "随机") + '</span></h3>' +
        '<div class="dcard-fit">得分 ' + esc(fmt(c.fitness, 3)) +
          '<span class="valid">样本外 ' + esc(fmt(valid.fitness, 3)) + '</span>' +
          (c.champion_changed === false ? '<span class="valid">冠军延续</span>' : '') +
          '</div>' +
        '<table class="mini-kv">' +
          '<tr><td>预期收益（' + esc(c.expected_return_basis || "回测") + '）</td><td class="' +
            signCls(c.expected_return_pct) + '">' +
            esc(fmt(c.expected_return_pct)) + '%' +
            (c.expected_return_usdt !== null && c.expected_return_usdt !== undefined
              ? '<span class="nowrap">（≈ ' + esc(fmtUsdt(c.expected_return_usdt)) + '）</span>' : '') +
            '</td></tr>' +
          '<tr><td>训练收益</td><td class="' + signCls(train.avg_return_pct) + '">' +
            esc(fmt(train.avg_return_pct)) + '%' +
            (c.train_return_usdt !== null && c.train_return_usdt !== undefined
              ? '<span class="nowrap">（≈ ' + esc(fmtUsdt(c.train_return_usdt)) + '）</span>' : '') +
            '</td></tr>' +
          '<tr><td>训练胜率 / 回撤</td><td>' +
            esc(fmt(train.win_rate_pct)) + '% / ' +
            esc(fmt(train.max_dd_pct)) + '%</td></tr>' +
          '<tr><td>交易（训练 / 样本外）</td><td>' +
            esc(fmt(train.trades, 0)) + ' / ' + esc(fmt(valid.trades, 0)) + ' 笔</td></tr>' +
          '<tr><td>样本外收益</td><td class="' + signCls(valid.avg_return_pct) + '">' +
            esc(fmt(valid.avg_return_pct)) + '%' +
            (c.valid_return_usdt !== null && c.valid_return_usdt !== undefined
              ? '<span class="nowrap">（≈ ' + esc(fmtUsdt(c.valid_return_usdt)) + '）</span>' : '') +
            '</td></tr>' +
          (c.best_new ? '<tr><td>本代最佳新个体</td><td>' + esc(c.best_new.name) +
            '（' + esc(c.best_new.origin || "随机") + '）得分 ' +
            esc(fmt(c.best_new.fitness, 3)) + '</td></tr>' : '') +
          e1Row(c) +
          e7Row(c) +
        '</table>' +
        '<p class="dcard-sum">' + esc(c.summary || "") + '</p>' +
        '<div class="dcard-meta">' +
          '<span>' + esc(data.source || "-") + ' · ' + esc(data.interval || "-") +
          ' · ' + esc((data.symbols || []).join(",")) + '</span>' +
          (c.initial_capital !== null && c.initial_capital !== undefined
            ? '<span>本金 ' + esc(fmtCapital(c.initial_capital)) + ' USDT</span>' : '') +
          (usdtNote ? '<span>' + esc(usdtNote) + '</span>' : '') +
          '<span>种群指纹 ' + esc(c.population_sig || "-") + '</span>' +
          e4Span(c) +
          e8CostSpan(c) +
          e5Span(c) +
          lineageSpan(c) +
          e7ValidSpan(c) +
          e9DivSpan(c) +
          '<span>LLM ' + esc(llmLabel(c.llm_provider)) + '</span>' +
          (hasText(c.ai_mode)
            ? '<span title="该代实际生效链路">AI ' + esc(llmLabel(c.ai_mode)) + '</span>'
            : '') +
          e6WalkHtml(c) +
        '</div>' +
      '</article>';
    }).join("");
  }

  function loadDecisions() {
    api("/api/evolve/decisions?limit=12").then(renderDecisions).catch(function () {});
  }

  /* ---------------- 经验卡库 ---------------- */
  var EX = { offset: 0, limit: 10, mark: "", loaded: [], total: 0 };

  function expCardHtml(c) {
    var mark = c.mark || "";
    var tags = (c.tags || []).map(function (t) {
      return '<span class="tag">' + esc(t) + '</span>';
    }).join("");
    var marks = ["useful", "star", "ignored"].map(function (m) {
      return '<button class="btn mini' + (mark === m ? " active" : "") +
        '" data-id="' + esc(c.id) + '" data-mark="' + m + '">' + MARK_LABEL[m] + '</button>';
    }).join("");
    return '<article class="ecard">' +
      '<div class="ecard-top"><b>' + esc(c.title || "-") + '</b>' +
        (mark ? '<span class="chip">' + esc(MARK_LABEL[mark] || mark) + '</span>' : "") +
      '</div>' +
      '<p class="ecard-market">' + esc(c.market || "") + '</p>' +
      '<dl>' +
        '<dt>观察</dt><dd>' + esc(c.observation || "-") + '</dd>' +
        '<dt>动作</dt><dd>' + esc(c.action || "-") + '</dd>' +
        '<dt>结果</dt><dd>' + esc(c.result || "-") + '</dd>' +
      '</dl>' +
      (tags ? '<div class="tags">' + tags + '</div>' : "") +
      '<div class="marks">' + marks +
        '<button class="btn mini" data-id="' + esc(c.id) + '" data-mark="">清除</button>' +
      '</div>' +
    '</article>';
  }

  function renderExperience(append) {
    var list = $("exp-list");
    if (!append) list.innerHTML = "";
    if (!EX.loaded.length) {
      list.innerHTML = '<p class="empty">暂无经验卡' +
        (EX.mark ? "（当前筛选）" : "") + '。</p>';
    } else {
      list.innerHTML = EX.loaded.map(expCardHtml).join("");
    }
    $("exp-count").textContent = EX.total;
    $("btn-exp-more").classList.toggle("hidden", EX.loaded.length >= EX.total);
  }

  function loadExperience(reset) {
    if (reset) {
      EX.offset = 0;
      EX.loaded = [];
    }
    var qs = "?limit=" + EX.limit + "&offset=" + EX.offset +
      "&mark=" + encodeURIComponent(EX.mark);
    api("/api/evolve/experience" + qs).then(function (d) {
      EX.total = d.total || 0;
      var cards = d.cards || [];
      EX.loaded = EX.loaded.concat(cards);
      EX.offset += cards.length;
      renderExperience(false);
    }).catch(function () {});
  }

  $("btn-exp-more").addEventListener("click", function () {
    loadExperience(false);
  });

  $("sel-exp-mark").addEventListener("change", function () {
    EX.mark = this.value;
    loadExperience(true);
  });

  $("exp-list").addEventListener("click", function (ev) {
    var btn = ev.target.closest("button[data-mark]");
    if (!btn) return;
    var id = btn.getAttribute("data-id");
    var mark = btn.getAttribute("data-mark");
    api("/api/evolve/experience/mark", {
      method: "POST",
      body: JSON.stringify({ id: id, mark: mark })
    }).then(function () {
      loadExperience(true);
    }).catch(function (e) { alert("标记失败：" + e.message); });
  });

  /* ---------------- 控制台账户概览 ---------------- */
  function cstatHtml(label, value, cls) {
    return '<div class="cstat"><span>' + esc(label) + '</span><b class="' +
      (cls || "") + '">' + esc(value) + '</b></div>';
  }

  /* 多段数值各自按正负上色（用于「已实现 / 未实现」这类组合指标）。 */
  function cstatPairHtml(label, parts) {
    var html = parts.map(function (p) {
      var cls = p.cls || "";
      return '<span class="' + cls + '">' + esc(p.text) + '</span>';
    }).join('<span class="cstat-sep"> / </span>');
    return '<div class="cstat"><span>' + esc(label) + '</span><b>' + html + '</b></div>';
  }

  var lastConsole = null;
  var consoleTab = "trades";  // trades=成交明细（默认） | overview=账户概览

  function reasonLabel(reason) {
    var map = {
      take_profit: "策略止盈", tp1_partial: "策略止盈(部分)",
      take_profit_gap: "策略止盈", tp1_partial_gap: "策略止盈(部分)",
      stop_loss: "策略止损", stop_gap: "策略止损",
      signal_flip: "信号反手平仓", max_hold: "超时平仓",
      manual: "手动平仓", close_flip: "信号反手平仓"
    };
    return map[reason] || (reason ? "自动平仓(" + reason + ")" : "自动平仓");
  }

  function renderConsole(c) {
    lastConsole = c;
    drawConsoleBody();
  }

  function drawConsoleBody() {
    var c = lastConsole;
    var chip = $("console-state");
    var body = $("console-body");
    var tabs = document.querySelectorAll("[data-console-tab]");
    for (var ti = 0; ti < tabs.length; ti++) {
      tabs[ti].classList.toggle("active",
        tabs[ti].getAttribute("data-console-tab") === consoleTab);
    }
    if (!c || (c.ok === false && c.error)) {
      chip.textContent = "不可达";
      chip.className = "chip err";
      body.innerHTML = '<p class="hint">控制台聚合失败：' +
        esc((c && c.error) || "未知错误") + '</p>' +
        '<p class="hint">进化模块自身数据不受影响；控制台恢复后自动重连。</p>';
      return;
    }
    if (c.degraded) {
      chip.textContent = "部分降级";
      chip.className = "chip warn";
    } else {
      chip.textContent = "在线 · 只读" + (c.cached ? " · 缓存 " + c.age_sec + "s" : "");
      chip.className = "chip ok";
    }
    var errNote = "";
    if (c.errors && Object.keys(c.errors).length) {
      errNote = '<p class="hint">部分接口失败：' + esc(
        Object.keys(c.errors).map(function (k) {
          return k + "（" + c.errors[k] + "）";
        }).join("；")) + '</p>';
    }
    if (consoleTab === "trades") {
      drawTradesTab(c, body, errNote);
    } else {
      drawOverviewTab(c, body, errNote);
    }
  }

  // 持仓区：优先展示 8788 实时持仓，并标注当前出场规则（无分仓挂单）
  function consolePositionsHtml(c, full) {
    var state = c.state || {};
    var positions = state.positions || [];
    var rows = positions.map(function (p) {
      var side = p.side || p.position_side || "-";
      return "<tr><td>" + esc(p.symbol || "-") + "</td><td>" + esc(side) +
        "</td><td>" + esc(fmt(p.qty, 4)) + "</td><td>" + esc(fmt(p.entry, 2)) +
        "</td><td>" + esc(fmt(p.mark, 2)) +
        "</td><td class=\"" + signCls(p.unrealized) + "\">" +
        esc(fmt(p.unrealized, 2)) + "</td></tr>";
    }).join("");
    if (!rows) rows = '<tr><td colspan="6" class="empty">无持仓</td></tr>';
    var head = '<thead><tr><th>标的</th><th>方向</th><th>数量</th><th>开仓价</th>' +
      '<th>标记价</th><th>未实现</th></tr></thead><tbody>' + rows + '</tbody>';
    var note = '<p class="hint">当前未启用分仓挂单：SL 1.2% / TP 3.5% / 96 根超时 / 信号反手全平；' +
      '交易所无真实挂单，出场由回测逐根按价格判定。</p>';
    if (full) {
      return '<div><h4>持仓 · 8788 实时</h4><div class="table-wrap"><table>' +
        head + '</table></div>' + note + '</div>';
    }
    return '<div class="pos-strip"><b>持仓 · 8788 实时</b> ' +
      esc(positions.length) + ' 个 · ' + esc(fmt(
        positions.reduce(function (a, p) { return a + (Number(p.qty) || 0); }, 0), 4)) +
      ' 张</div>' + note;
  }

  // 成交明细（默认）：完整字段表格
  function drawTradesTab(c, body, errNote) {
    var trades = c.trades || {};
    var stats = trades.stats || {};
    var recent = trades.recent || [];
    var winPct = typeof stats.win_rate_pct === "number"
      ? stats.win_rate_pct : ratioPct(stats.win_rate, 1);
    var tradeCount = typeof stats.count === "number" ? stats.count : stats.trades;
    if (typeof tradeCount !== "number") tradeCount = recent.length;
    var summary = '<div class="console-stats">' +
      cstatHtml("总成交", fmt(tradeCount, 0) + " 笔") +
      cstatHtml("胜 / 负", fmt(stats.wins, 0) + " / " + fmt(stats.losses, 0)) +
      cstatHtml("胜率", (winPct === null ? "-" : fmt(winPct, 1) + "%")) +
      cstatHtml("净盈亏", fmt(stats.net, 2), signCls(stats.net)) +
      cstatHtml("已展示", fmt(recent.length, 0) + " / " + fmt(tradeCount, 0) + " 笔") +
      cstatHtml("数据源", "8788 模拟盘") + '</div>';

    var rows = recent.map(function (t) {
      var reason = t.reason_label || reasonLabel(t.reason);
      return "<tr><td>" + esc(t.symbol || "-") + "</td><td>" + esc(t.side || "-") +
        "</td><td>" + esc(fmt(t.qty, 4)) + "</td><td>" + esc(fmt(t.entry, 2)) +
        "</td><td>" + esc(fmt(t.exit, 2)) +
        "</td><td class=\"" + signCls(t.net) + "\">" + esc(fmt(t.net, 2)) +
        "</td><td>" + (t.win ? '<span class="pos">盈</span>' : '<span class="neg">亏</span>') +
        "</td><td>" + esc(reason) + "</td><td>" + esc(fmtTime(t.closed_at)) +
        "</td></tr>";
    }).join("");
    if (!rows) rows = '<tr><td colspan="9" class="empty">暂无成交明细</td></tr>';

    body.innerHTML = summary +
      consolePositionsHtml(c, false) +
      '<h4 class="trade-h">成交明细（最近 ' + esc(recent.length) + ' 笔）</h4>' +
      '<div class="table-wrap"><table class="trade-detail-table">' +
      '<thead><tr><th>标的</th><th>方向</th><th>数量</th><th>开仓价</th><th>平仓价</th>' +
      '<th>净盈亏</th><th>结果</th><th>平仓原因</th><th>时间</th></tr></thead>' +
      '<tbody>' + rows + '</tbody></table></div>' + errNote +
      '<p class="hint">聚合自 8788 只读接口（服务端带令牌，浏览器不可见），本页直接展示，无需跳转。</p>';
  }

  // 账户概览：统计卡 + 持仓 + 最近成交简表 + 风控说明
  function drawOverviewTab(c, body, errNote) {
    var state = c.state || {};
    var pnl = c.pnl || {};
    var trades = c.trades || {};
    var stats = trades.stats || {};
    var budget = c.risk_budget || {};
    var rules = c.risk_rules || {};
    var pnlPct = typeof pnl.pct_points === "number"
      ? pnl.pct_points : ratioPct(pnl.pct, 2);
    var budgetPct = typeof budget.pct_points === "number"
      ? budget.pct_points : ratioPct(budget.pct, 2);
    var winPct = typeof stats.win_rate_pct === "number"
      ? stats.win_rate_pct : ratioPct(stats.win_rate, 1);
    var tradeCount = typeof stats.count === "number" ? stats.count : stats.trades;
    var gate = rules.entry_gate_text || gateText(rules.entry_gate);

    var statsHtml = [
      cstatHtml("账户权益", fmt(state.equity, 2)),
      cstatHtml("总盈亏", fmt(pnl.total, 2) +
        (pnlPct !== null ? " (" + fmt(pnlPct, 2) + "%)" : ""), signCls(pnl.total)),
      cstatPairHtml("已实现 / 未实现", [
        { text: fmt(pnl.realized, 2), cls: signCls(pnl.realized) },
        { text: fmt(pnl.unrealized, 2), cls: signCls(pnl.unrealized) }
      ]),
      cstatHtml("风控预算", fmt(budget.amount, 2) +
        (budgetPct !== null ? " (" + fmt(budgetPct, 2) + "%)" : "")),
      cstatHtml("成交", fmt(tradeCount, 0) + " 笔 · 胜率 " +
        (winPct === null ? "-" : fmt(winPct, 1) + "%")),
      cstatHtml("持仓", String((state.positions || []).length), "")
    ].join("");

    var tradeRows = (trades.recent || []).slice(0, 10).map(function (t) {
      return "<tr><td>" + esc(t.symbol || "-") + "</td><td>" + esc(t.side || "-") +
        "</td><td class=\"" + signCls(t.net) + "\">" + esc(fmt(t.net, 2)) +
        "</td><td>" + (t.win ? '<span class="pos">盈</span>' : '<span class="neg">亏</span>') +
        "</td><td>" + esc(t.reason_label || reasonLabel(t.reason)) + "</td><td>" +
        esc(fmtTime(t.closed_at)) + "</td></tr>";
    }).join("");
    if (!tradeRows) tradeRows = '<tr><td colspan="6" class="empty">暂无成交</td></tr>';

    var ruleNote = "";
    if (rules && Object.keys(rules).length) {
      ruleNote = '<p class="hint">风控：主开关 ' +
        (rules.master_switch ? '<span class="neg">开</span>' : '<span class="pos">关</span>') +
        (gate ? " · 入场闸门 " + esc(gate) : "") +
        (budget.overridden ? " · 预算被覆盖" : "") +
        (rules.env ? " · env " + esc(rules.env) : "") + '</p>';
    }
    body.innerHTML = '<div class="console-stats">' + statsHtml + '</div>' +
      '<div class="console-grid">' +
        consolePositionsHtml(c, true) +
        '<div><h4>最近成交</h4><div class="table-wrap"><table>' +
          '<thead><tr><th>标的</th><th>方向</th><th>净盈亏</th><th>结果</th>' +
          '<th>原因</th><th>时间</th></tr></thead>' +
          '<tbody>' + tradeRows + '</tbody></table></div></div>' +
      '</div>' + ruleNote + errNote +
      '<p class="hint">聚合自控制台只读接口（服务端带令牌，浏览器不可见）；' +
      '基础地址 ' + esc(c.base_url || "-") +
      " · " + (c.has_token ? "服务端令牌已配置" : "服务端无令牌") + '</p>';
  }

  function refreshConsole() {
    api("/api/evolve/console").then(renderConsole).catch(function (e) {
      $("console-state").textContent = "不可达";
      $("console-state").className = "chip err";
      $("console-body").innerHTML = '<p class="hint">控制台聚合失败：' +
        esc(e.message) + '</p>';
    });
  }

  /* ---------------- ASSIST ---------------- */
  $("btn-assist").addEventListener("click", function () {
    var q = $("assist-q").value.trim();
    var out = $("assist-a");
    if (!q) {
      out.textContent = "请先输入问题。";
      out.className = "assist-a err";
      out.classList.remove("hidden");
      return;
    }
    var btn = $("btn-assist");
    btn.disabled = true;
    btn.textContent = "生成中…";
    api("/api/evolve/assist", {
      method: "POST",
      body: JSON.stringify({ question: q })
    }).then(function (d) {
      out.classList.remove("hidden");
      if (d.ok) {
        out.className = "assist-a";
        out.textContent = d.answer || "";
        var meta = document.createElement("p");
        meta.className = "assist-meta";
        meta.textContent = "provider " + (d.provider || "-") + " · " +
          (d.latency_ms || 0) + "ms · 未落盘";
        out.appendChild(meta);
      } else {
        out.className = "assist-a err";
        out.textContent = d.error || "请求失败";
      }
    }).catch(function (e) {
      out.classList.remove("hidden");
      out.className = "assist-a err";
      out.textContent = "请求失败：" + e.message;
    }).then(function () {
      btn.textContent = "提问";
      btn.disabled = !assistReady;
    });
  });

  /* ---------------- 数据源 / 模式 / 启动停止 ---------------- */
  $("btn-data-save").addEventListener("click", function () {
    var body = {
      source: $("sel-source").value,
      symbols: $("in-symbols").value.trim(),
      interval: $("sel-interval").value,
      bars: parseInt($("in-bars").value, 10),
      console_data_dir: $("in-console-dir").value.trim()
    };
    $("data-hint").textContent = "应用中…";
    api("/api/evolve/data", { method: "POST", body: JSON.stringify(body) })
      .then(function (d) {
        dataTouched = false;
        var rec = (d.data && d.data.recommended_sources) || [];
        $("data-hint").textContent = "已应用：" + d.data.source + " / " +
          d.data.interval + " / " + d.data.symbols.join(",") +
          (rec.length ? "（当前模式推荐 " + rec.join("/") + "）" : "");
        refreshAll();
      })
      .catch(function (e) {
        $("data-hint").textContent = "应用失败：" + e.message;
      });
  });

  /* ---------------- 下单配置（paper / live） ---------------- */
  $("btn-live-save").addEventListener("click", function () {
    var orderOn = $("in-order-enabled").checked;
    var body = {
      paper_enabled: $("in-paper-enabled").checked,
      paper_initial_equity: parseFloat($("in-paper-equity").value) || 1000,
      order_enabled: orderOn,
      symbol: $("in-live-symbol").value.trim(),
      leverage: parseInt($("in-live-leverage").value, 10) || 5,
      notional_usdt: parseFloat($("in-live-notional").value) || 20,
      max_notional_pct: (parseFloat($("in-live-maxnotional").value) || 20) / 100,
      max_positions: parseInt($("in-live-maxpos").value, 10) || 3,
      max_daily_loss_pct: (parseFloat($("in-live-maxdd").value) || 6) / 100,
      confirm: $("in-live-confirm").value.trim()
    };
    $("live-config-state").textContent = orderOn ? "开启真实下单，提交中…" : "保存中…";
    api("/api/evolve/live", { method: "POST", body: JSON.stringify(body) })
      .then(function (d) {
        liveTouched = false;
        var lv = d.live || {};
        // 已写入 evolve_config.json 并热更新运行中引擎内存态，下一代即刻生效
        $("live-config-state").textContent = orderOn
          ? ("已保存并生效（真实下单已开启" +
             (lv.broker && lv.broker.available ? " · broker 可用" : " · broker 不可用") + "）")
          : "已保存并生效（真实下单关闭）";
        refreshAll();
      })
      .catch(function (e) {
        $("live-config-state").textContent = "保存未生效：" + e.message;
      });
  });

  function markTouched(flagSetter) {
    return function () { flagSetter(true); };
  }
  ["sel-source", "sel-interval", "in-symbols", "in-bars", "in-console-dir"]
    .forEach(function (id) {
      $(id).addEventListener("input", markTouched(function (v) { dataTouched = v; }));
      $(id).addEventListener("change", markTouched(function (v) { dataTouched = v; }));
    });
  ["in-paper-enabled", "in-paper-equity", "in-order-enabled", "in-live-symbol",
   "in-live-leverage", "in-live-notional", "in-live-maxnotional", "in-live-maxpos",
   "in-live-maxdd"].forEach(function (id) {
    $(id).addEventListener("input", markTouched(function (v) { liveTouched = v; }));
    $(id).addEventListener("change", markTouched(function (v) { liveTouched = v; }));
  });
  ["in-timeout", "in-max-tokens", "in-per-round",
   "in-llm-enabled"].forEach(function (id) {
    $(id).addEventListener("input", markTouched(function (v) { llmTouched = v; }));
    $(id).addEventListener("change", markTouched(function (v) { llmTouched = v; }));
  });

  function updateSingleHint() {
    var gens = parseInt($("in-generations").value, 10) || 3;
    $("single-hint").textContent = "仅跑 " + gens + " 代后自动停止";
  }
  $("in-generations").addEventListener("input", updateSingleHint);
  $("in-generations").addEventListener("change", updateSingleHint);

  // 方式一：单次 N 代批处理（跑满即停）
  $("btn-start").addEventListener("click", function () {
    var gens = parseInt($("in-generations").value, 10) || 3;
    $("in-continuous").checked = false;
    EV.series = [];
    EV.best = null;
    $("live-log").innerHTML = "";
    appendLog("启动中（单次 " + gens + " 代）…", "ev-dim");
    api("/api/evolve/start", {
      method: "POST",
      body: JSON.stringify({ generations: gens, continuous: false })
    })
      .then(function () { refreshAll(); })
      .catch(function (e) {
        $("st-error").textContent = "启动失败：" + e.message;
        $("st-error").classList.remove("hidden");
      });
  });

  // 方式二：持续挂机进化开关（开启即滚动进化，关闭或点「停止」才结束）
  $("in-continuous").addEventListener("change", function () {
    var on = this.checked;
    continuousSwitching = true;
    if (on) {
      var gens = parseInt($("in-generations").value, 10) || 3;
      EV.series = [];
      EV.best = null;
      $("live-log").innerHTML = "";
      appendLog("启动持续挂机进化（每轮 " + gens + " 代，直到手动停止）…", "ev-dim");
      api("/api/evolve/start", {
        method: "POST",
        body: JSON.stringify({ generations: gens, continuous: true })
      })
        .then(function () { continuousSwitching = false; refreshAll(); })
        .catch(function (e) {
          continuousSwitching = false;
          $("in-continuous").checked = false;
          $("st-error").textContent = "启动持续挂机进化失败：" + e.message;
          $("st-error").classList.remove("hidden");
        });
    } else {
      api("/api/evolve/stop", { method: "POST", body: "{}" })
        .then(function () { continuousSwitching = false; refreshAll(); })
        .catch(function (e) {
          continuousSwitching = false;
          $("st-error").textContent = "停止失败：" + e.message;
          $("st-error").classList.remove("hidden");
        });
    }
  });

  $("btn-stop").addEventListener("click", function () {
    $("btn-stop").textContent = "停止中…";
    $("live-phase").textContent = PHASE_LABEL.stopping;
    $("live-dot").className = "live-dot stopping";
    api("/api/evolve/stop", { method: "POST", body: "{}" })
      .then(function () { refreshAll(); })
      .catch(function (e) {
        $("btn-stop").textContent = "停止";
        $("st-error").textContent = "停止失败：" + e.message;
        $("st-error").classList.remove("hidden");
      });
  });

  /* ---------------- 顶部三档切换器 ---------------- */
  function showSwitchError(msg) {
    $("st-error").textContent = "切换失败：" + msg;
    $("st-error").classList.remove("hidden");
  }
  function hideSwitchError() {
    $("st-error").classList.add("hidden");
    $("st-error").textContent = "";
  }
  // 直接切换（learning 无需确认词；paper 后端要求 confirm=PAPER）
  function switchMode(mode, confirm) {
    hideSwitchError();
    var body = { mode: mode };
    if (confirm) body.confirm = confirm;
    return api("/api/evolve/mode", {
      method: "POST", body: JSON.stringify(body)
    }).then(function (d) {
      if (d && d.ok === false) throw new Error(d.error || "后端拒绝切换");
      refreshAll();
      return d;
    }).catch(function (e) {
      showSwitchError(e.message);
      throw e;
    });
  }

  $("tier-learning").addEventListener("click", function () {
    switchMode("learning").catch(function () {});
  });
  $("tier-paper").addEventListener("click", function () {
    switchMode("paper", "PAPER").catch(function () {});
  });

  // 实盘档：默认上锁，必须过 4 位随机码（30 秒有效）才可提交
  var LIVE_PIN = { code: "", expire: 0, timer: null };
  function randomPin4() {
    // 用 crypto 安全随机；不可用时退化为 Math.random
    try {
      var arr = new Uint32Array(1);
      (window.crypto || window.msCrypto).getRandomValues(arr);
      return String(arr[0] % 10000).padStart(4, "0");
    } catch (e) {
      return String(Math.floor(Math.random() * 10000)).padStart(4, "0");
    }
  }
  function openLiveModal() {
    LIVE_PIN.code = randomPin4();
    LIVE_PIN.expire = Date.now() + 30000;
    $("live-pin-code").textContent = LIVE_PIN.code;
    $("live-pin-input").value = "";
    $("live-pin-ttl").textContent = "30";
    $("live-pin-error").classList.add("hidden");
    $("live-modal").classList.remove("hidden");
    if (LIVE_PIN.timer) clearInterval(LIVE_PIN.timer);
    LIVE_PIN.timer = setInterval(function () {
      var left = Math.max(0, Math.ceil((LIVE_PIN.expire - Date.now()) / 1000));
      $("live-pin-ttl").textContent = String(left);
      if (left <= 0) closeLiveModal(); // 超时自动关闭，确认码作废
    }, 1000);
  }
  function closeLiveModal() {
    $("live-modal").classList.add("hidden");
    if (LIVE_PIN.timer) { clearInterval(LIVE_PIN.timer); LIVE_PIN.timer = null; }
    LIVE_PIN.code = "";
    LIVE_PIN.expire = 0;
  }
  function submitLive() {
    var pinErr = $("live-pin-error");
    if (Date.now() > LIVE_PIN.expire) {
      pinErr.textContent = "确认码已过期，请重新获取。";
      pinErr.classList.remove("hidden"); return;
    }
    if (String($("live-pin-input").value).trim() !== LIVE_PIN.code) {
      pinErr.textContent = "确认码不正确，请核对后重试。";
      pinErr.classList.remove("hidden"); return;
    }
    closeLiveModal();
    // 前端 PIN 通过后，提交后端要求的确认词 LIVE（真正的双重批准在后端 + 8787 总开关）
    switchMode("live", "LIVE").catch(function () {});
  }
  $("tier-live").addEventListener("click", openLiveModal);
  $("live-modal-x").addEventListener("click", closeLiveModal);
  $("live-modal-cancel").addEventListener("click", closeLiveModal);
  $("live-modal-confirm").addEventListener("click", submitLive);
  $("live-pin-input").addEventListener("keydown", function (e) {
    if (e.key === "Enter") submitLive();
  });

  /* ---------------- 大模型（在线端点/Key/分级模型已收口到个人中心） ---------------- */
  $("btn-llm-save").addEventListener("click", function () {
    // 只提交进化引擎专属超参；base_url / api_key / 分级模型由个人中心管理，
    // 不在此处发送，避免把 evolve 变成第二份配置源。
    var body = {
      timeout_sec: parseInt($("in-timeout").value, 10) || 60,
      max_tokens: parseInt($("in-max-tokens").value, 10) || 4096,
      enabled: $("in-llm-enabled").checked,
      generate_per_round: parseInt($("in-per-round").value, 10)
    };
    api("/api/evolve/llm", { method: "POST", body: JSON.stringify(body) })
      .then(function () {
        llmTouched = false;
        refreshAll();
      })
      .catch(function (e) { $("llm-state").textContent = "保存失败：" + e.message; });
  });

  $("btn-llm-test").addEventListener("click", function () {
    $("llm-state").textContent = "测试中…";
    api("/api/evolve/llm/test", { method: "POST", body: "{}" })
      .then(function (d) {
        var items = d.providers || [];
        var parts = items.map(function (p) {
          return (p.name || "-") + "：" + (p.ok
            ? ("正常 " + (p.latency_ms || 0) + "ms" + (p.reply ? " · " + p.reply : ""))
            : ("失败 · " + (p.error || "未知错误")));
        });
        $("llm-state").textContent = (d.ok ? "至少一个端点可用 · " : "全部不可用 · ") +
          parts.join(" ｜ ");
      })
      .catch(function (e) { $("llm-state").textContent = "测试失败：" + e.message; });
  });

  /* ---------------- 刷新循环 ---------------- */
  function refreshAll() {
    api("/api/evolve/status").then(renderStatus).catch(function (e) {
      $("st-error").textContent = "状态读取失败：" + e.message;
      $("st-error").classList.remove("hidden");
    });
    api("/api/evolve/results?limit=30").then(renderResults).catch(function () {});
    api("/api/evolve/population").then(renderPopulation).catch(function () {});
    loadDecisions();
    // 个人中心联动摘要（只读）：让页面直观看到当前生效的端点与分级模型
    api("/api/evolve/profile").then(fillProfileLink).catch(function () {});
  }

  $("btn-refresh").addEventListener("click", function () {
    refreshAll();
    refreshConsole();
    loadExperience(true);
  });

  // 送进策略库：把当前冠军推送到 quant-agent 模拟盘策略库（三段式第 1 步）
  $("btn-deploy-lib").addEventListener("click", function () {
    var btn = $("btn-deploy-lib"), st = $("deploy-state");
    btn.disabled = true;
    st.textContent = "推送中…";
    api("/api/evolve/deploy", { method: "POST", body: "{}" })
      .then(function (d) {
        var name = (d.strategy && d.strategy.name) || "冠军";
        st.textContent = "已推送「" + name + "」到模拟盘策略库，请到 8788 策略库查看/晋升实盘";
        st.className = "hint ok";
        btn.disabled = false;
      })
      .catch(function (e) {
        st.textContent = "推送失败：" + e.message;
        st.className = "hint err";
        btn.disabled = false;
      });
  });

  var consoleTabs = document.querySelectorAll("[data-console-tab]");
  for (var ct = 0; ct < consoleTabs.length; ct++) {
    consoleTabs[ct].addEventListener("click", function () {
      consoleTab = this.getAttribute("data-console-tab");
      drawConsoleBody();
    });
  }

  refreshAll();
  refreshConsole();
  loadExperience(true);
  setInterval(refreshAll, 5000);
  setInterval(refreshConsole, 10000);
  window.addEventListener("resize", drawSpark);
})();
