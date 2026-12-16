/* TradeQuant 控制台前端：零依赖，轮询 /api/*。多槽位版。 */
(() => {
  "use strict";

  const POLL_MS = 3000;
  const $ = (id) => document.getElementById(id);
  let token = localStorage.getItem("agent_token") || "";
  let lastAlertId = 0;
  let chartData = [];
  let pendingCmd = null;
  let pendingExpected = "";
  let strategyDirty = false;
  let libData = null;
  let libFilter = "all";
  let slotsData = [];
  let selectedSlot = localStorage.getItem("slot_id") || "";
  let editing = null;

  // ------------------------------------------------------------ HTTP
  async function api(path, options = {}) {
    const headers = Object.assign({ "Content-Type": "application/json" }, options.headers || {});
    if (token) headers["X-Agent-Token"] = token;
    const resp = await fetch(path, Object.assign({}, options, { headers }));
    if (resp.status === 401) {
      if (!window.__authWarned) {
        window.__authWarned = true;
        console.warn("未鉴权：/api/* 返回 401（需要访问令牌）");
      }
      throw new Error("需要访问令牌");
    }
    const text = await resp.text();
    const data = text ? JSON.parse(text) : {};
    if (!resp.ok) throw new Error(data.error || `HTTP ${resp.status}`);
    return data;
  }

  // ------------------------------------------------------------ 格式
  const num = (v, digits = 2) =>
    v === null || v === undefined || Number.isNaN(Number(v))
      ? "--"
      : Number(v).toLocaleString("zh-CN", { minimumFractionDigits: digits, maximumFractionDigits: digits });

  const pnlClass = (v) => (Number(v) > 0 ? "up" : Number(v) < 0 ? "down" : "dim");
  const esc = (s) =>
    String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const pct = (v, digits = 2) => `${(Number(v || 0) * 100).toFixed(digits)}%`;

  // 资产类别标签：TC-14 只做标签不做筛选。
  // 统一 s.asset_class || "crypto"，保证旧 API 响应（无该字段）也能显示。
  // 值先归一化成安全 class 名（字母数字下划线），避免被当作用户输入注入。
  const assetTag = (ac) => {
    const key = String(ac || "crypto").toLowerCase().replace(/[^a-z0-9_]/g, "") || "crypto";
    const isStock = key === "stock";
    const label = isStock ? "股票" : "加密货币";
    const color = isStock ? "#d93026" : "#2a5bd7";
    const bg = isStock ? "#fdecea" : "#eef2ff";
    return `<span class="asset-tag ${esc(key)}" style="display:inline-block;padding:1px 6px;margin-left:6px;border-radius:4px;font-size:10px;font-weight:600;line-height:16px;vertical-align:middle;background:${bg};color:${color};">${label}</span>`;
  };

  function fmtUptime(sec) {
    if (!sec && sec !== 0) return "--";
    const d = Math.floor(sec / 86400);
    const h = Math.floor((sec % 86400) / 3600);
    const m = Math.floor((sec % 3600) / 60);
    if (d > 0) return `${d}天${h}时`;
    if (h > 0) return `${h}时${m}分`;
    return `${m}分`;
  }

  function setPill(el, text, cls) {
    el.textContent = text;
    el.className = "pill " + (cls || "");
  }

  // ------------------------------------------------------------ 渲染状态
  function renderState(s) {
    const running = (s.slots || []).filter((x) => x.enabled).length;
    $("subtitle").innerHTML = `${esc(s.symbol)}${assetTag(s.asset_class || "crypto")} · 日初 ${num(s.day_start_equity)} · ${running}/${(s.slots || []).length} 槽运行`;

    // 「盈亏」是真钱还是噪音，第一眼必须能看出来，所以标记优先于 dry_run
    const src = s.data_source || "live";
    let modeText, modeCls;
    if (src === "demo") {
      modeText = "演示数据 · 合成K线，盈亏是假的";
      modeCls = "bad";
    } else if (src === "paper") {
      modeText = s.dry_run ? "模拟盘 · 真实行情未下单" : "模拟盘 · 本地撮合";
      modeCls = "info";
    } else if (src === "sim") {
      // 交易所仿真盘（WEEX api-sim）的 source 就是 "sim"。
      // 原来的 else-if 链只认 demo/paper，sim 会落进 dry_run/live 分支，
      // 非 DRY-RUN 时被误写成「实盘运行」。
      modeText = s.dry_run ? "模拟盘 · sim · DRY-RUN" : "模拟盘 · sim";
      modeCls = "info";
    } else if (s.dry_run) {
      modeText = "DRY-RUN · 真实行情不下单";
      modeCls = "warn";
    } else {
      modeText = "实盘运行";
      modeCls = "ok";
    }
    setPill($("pill-mode"), modeText, modeCls);

    // 横幅：光靠一个小标签不够，合成数据的盈亏必须整条压过去
    const banner = $("src-banner");
    if (src === "demo") {
      banner.hidden = false;
      banner.className = "src-banner demo";
      banner.innerHTML =
        "⚠ <b>这不是实盘，也不是模拟盘</b> —— 当前 K 线由数学函数合成，" +
        "权益是 <code>128.42 + 随机数</code> 抖出来的，" +
        "持仓里的盈亏是写死的常量。<b>页面上的任何盈亏数字都不能当参考。</b>";
    } else if (src === "paper") {
      banner.hidden = false;
      banner.className = "src-banner paper";
      banner.innerHTML =
        "ℹ <b>模拟盘</b> —— 行情是真的，成交与盈亏由本地撮合产生，没有真实资金变动。";
    } else if (src === "sim") {
      banner.hidden = false;
      banner.className = "src-banner paper";
      banner.innerHTML =
        "ℹ <b>模拟盘 · sim</b> —— 交易所仿真环境，成交不涉及真实资金。" +
        (s.dry_run ? " 当前 DRY-RUN：只记录，不下单。" : "");
    } else if (s.dry_run) {
      banner.hidden = false;
      banner.className = "src-banner warn";
      banner.innerHTML =
        "ℹ <b>DRY-RUN</b> —— 接的是交易所真实行情与真实账户权益，" +
        "但所有开仓/平仓/补挂止损都只记录不下单，仓位不会真的变化。";
    } else {
      banner.hidden = true;
      banner.innerHTML = "";
    }
    setPill($("pill-link"), s.degraded ? "链路降级" : "链路正常", s.degraded ? "bad" : "ok");
    const breaker = s.breaker || {};
    setPill($("pill-breaker"), breaker.tripped ? "熔断中" : "风控正常", breaker.tripped ? "bad" : "info");
    setPill(
      $("pill-slots"),
      s.strategy_enabled ? `${running}/${(s.slots || []).length} 槽运行` : "全部停用",
      s.strategy_enabled ? "info" : "warn"
    );

    const equity = Number(s.equity);
    const start = Number(s.day_start_equity);
    $("kpi-equity").textContent = num(equity);
    // 今日盈亏 KPI 不再由 renderState 写——它和 renderTrades 的 today_net
    // 是两个口径（权益差 vs 已实现流水），同时写同一个元素会来回跳。
    // 统一由 renderTrades 用 stats.today_net（已实现盈亏）唯一写入。
    // 这里只维护百分比徽章（基于日初权益），数字本体交给流水。
    const p = start ? ((equity - start) / start) * 100 : 0;
    const pnl = equity - start;
    $("kpi-pnl-pct").textContent = start ? `${pnl > 0 ? "+" : ""}${num(p)}%` : "—";
    $("kpi-pnl-pct").className = "kpi-unit " + pnlClass(pnl);

    const pf = s.portfolio || {};
    const used = Number(pf.risk_used_pct || 0);
    const cap = Number(pf.max_total_risk || 0);
    $("kpi-risk").textContent = num(Number(pf.risk_used || 0));
    $("kpi-risk").className = "kpi-value " + (cap && used / cap > 0.8 ? "up" : "");
    $("kpi-risk-cap").textContent = `上限 ${(cap * 100).toFixed(1)}%（${num(cap * (equity || 0))}U）`;
    $("kpi-slots").textContent = `${running}/${(s.slots || []).length}`;
    $("kpi-uptime-wrap").textContent = `运行 ${fmtUptime(s.uptime_sec)}`;

    renderRiskBar(pf, equity);
    renderSlots(s.slots || [], s.positions || []);
    renderPositions(s.positions || [], s.slots || []);
    renderLimits(s.limits || {}, pf);
    if (Array.isArray(s.equity_history)) {
      chartData = s.equity_history;
      drawChart();
    }
    // 槽位参数面板跟随轮询刷新，但用户正在编辑时不覆盖输入
    const cur = (s.slots || []).find((x) => x.id === selectedSlot) || (s.slots || [])[0];
    if (cur) {
      selectedSlot = cur.id;
      renderEditor(cur, s.strategy_enabled);
    }
  }

  function renderRiskBar(pf, equity) {
    const used = Number(pf.risk_used || 0);
    const cap = Number(pf.max_total_risk || 0) * (Number(equity) || 0);
    const ratio = cap > 0 ? Math.min(used / cap, 1) : 0;
    $("riskbar-text").textContent = cap
      ? `${num(used)} / ${num(cap)} USDT（${(ratio * 100).toFixed(0)}%）`
      : `${num(used)} USDT`;
    const fill = $("riskbar-fill");
    fill.style.width = `${(ratio * 100).toFixed(1)}%`;
    fill.className = ratio > 0.85 ? "hot" : ratio > 0.6 ? "warm" : "";
  }

  // ------------------------------------------------------------ 槽位卡片
  function renderSlots(slots, positions) {
    slotsData = slots;
    syncBtSlots(slots);
    const grid = $("slot-grid");
    if (!slots.length) {
      grid.innerHTML = '<div class="empty">没有配置槽位</div>';
      return;
    }
    grid.innerHTML = slots
      .map((s) => {
        const pos = s.position;
        const live = positions.find((p) => keyOf(p.symbol) === keyOf(pos && pos.symbol));
        const liveHasNet = live && live.unrealized_net !== undefined && live.unrealized_net !== null;
        const liveUpl = live ? (liveHasNet ? live.unrealized_net : live.unrealized) : null;
        const st = s.stats || {};
        const posHtml = pos
          ? `<div class="slot-pos">
               <span class="tag ${pos.side === "long" ? "long" : "short"}">${pos.side === "long" ? "多" : "空"}</span>
               <span class="mono">${num(pos.qty, 4)} @ ${num(pos.entry)}</span>
               <span class="mono dim">止损 ${num(pos.stop)}</span>
               <span class="mono ${pnlClass(liveUpl)}"${liveHasNet ? ' title="净额：已扣开平双边手续费与滑点缓冲"' : ""}>${live ? num(liveUpl, 2) : "—"} U</span>
             </div>`
          : '<div class="slot-pos dim">空仓等待信号</div>';
        return `<div class="slot-card ${s.enabled ? "" : "off"} ${s.id === selectedSlot ? "sel" : ""}" data-slot="${esc(s.id)}">
          <div class="slot-top">
            <div>
              <strong>${esc(s.id)}</strong>
              <span class="slot-sym mono">${esc(s.symbol)}${assetTag(s.asset_class || "crypto")}</span>
            </div>
            <span class="dot ${s.enabled ? "on" : "off"}"></span>
          </div>
          <div class="slot-mid">
            <span class="tag ${esc(s.category)}">${esc(s.category_label)}</span>
            <b>${esc(s.title)}</b>
          </div>
          <div class="slot-meta mono">
            ${esc(s.timeframe)} · 止损 ${pct(s.stop_pct)} · 风险 ${pct(s.risk_pct, 1)}
          </div>
          ${tpCardSummary(s)}
          ${posHtml}
          <div class="slot-stats mono dim">
            信号 ${st.signals || 0} · 开仓 ${pos ? 1 : (st.entries || 0)} · 拒单 ${st.rejects || 0}
          </div>
          <div class="slot-actions">
            <button class="ghost" data-act="edit">编辑</button>
            <button class="ghost" data-act="toggle"
                    title="${s.slot_enabled ? "仅停止开新仓，不平仓；持仓与止损保留" : "启用槽位"}">${s.slot_enabled ? "停用" : "启用"}</button>
            ${s.slot_enabled ? `<button class="ghost danger-text" data-act="disable-close" title="市价平掉该槽位持仓并停用，需要 4 位确认码">停用并平仓</button>` : ""}
            <button class="ghost danger-text" data-act="close" ${pos ? "" : "disabled"}>平仓</button>
          </div>
        </div>`;
      })
      .join("");
  }

  function keyOf(sym) {
    let s = String(sym || "").toUpperCase().replace(/[^A-Z0-9]/g, "");
    const quotes = ["USDT", "USDC", "BUSD", "USD", "BTC", "ETH", "PERP"];
    let changed = true;
    while (changed) {
      changed = false;
      for (const q of quotes) {
        if (s.endsWith(q) && s.length > q.length) {
          s = s.slice(0, -q.length);
          changed = true;
          break;
        }
      }
    }
    return s;
  }

  // 槽位卡片上的紧凑档位说明：显示止盈档位（价格浮盈% → 累计平仓%）。
  // null=跟随全局（用全局默认 +1/+2/+3 并标注）；[]=关闭；list=自定义。
  function tpCardSummary(s) {
    const tp = s.tp_roi;
    let tiers = null, global = false;
    if (tp === null || tp === undefined) {
      tiers = [{ pct: 1, close: 0.3 }, { pct: 2, close: 0.6 }, { pct: 3, close: 1 }];
      global = true;
    } else if (Array.isArray(tp) && tp.length) {
      tiers = tp;
    } else if (Array.isArray(tp) && tp.length === 0) {
      return '<div class="slot-tp-summary dim">止盈：关闭</div>';
    }
    if (!tiers) return "";
    const rows = tiers.map((t, i) => {
      const pct = Number(t.pct) || 0;
      const close = Number(t.close) || 0;
      const c = close >= 0.999 ? "清仓" : `平${(close * 100).toFixed(0)}%`;
      return `<span class="tp-chip"><b>+${pct.toFixed(1)}%</b>→${c}</span>`;
    }).join("");
    return `<div class="slot-tp-summary">${global ? "跟随全局 · " : ""}${rows}</div>`;
  }

  function selectSlot(id) {
    // 不能在这里短路返回：页面加载时 renderState 已把第一个槽位置为
    // selectedSlot 并设了 editing，导致再点"编辑"直接 return、零反馈。
    // 点编辑必须总是重新填充右侧参数面板。
    selectedSlot = id || "";
    localStorage.setItem("slot_id", selectedSlot);
    strategyDirty = false;
    const s = slotsData.find((x) => x.id === selectedSlot);
    if (s) renderEditor(s, true);
    renderSlots(slotsData, []);
    loadStrategies();
  }

  // ------------------------------------------------------------ 槽位参数
  function renderEditor(slot, masterEnabled) {
    editing = slot;
    $("st-slot").textContent = slot.id;
    $("st-cat").textContent = slot.category_label || slot.category;
    $("st-cat").className = "tag " + (slot.category || "");
    $("st-symbol").textContent = `${slot.symbol} · ${slot.enabled ? "运行中" : "已停用"}${masterEnabled ? "" : "（总开关关闭）"}`;
    $("st-title").textContent = slot.title || slot.name || "—";
    $("st-desc").textContent = slot.desc || "";
    $("st-risk").textContent = slot.risk_note ? "风险：" + slot.risk_note : "";
    $("slot-toggle").checked = !!slot.slot_enabled;
    $("lib-target").textContent = slot.id;

    if (!strategyDirty) {
      if (slot.timeframe) $("f-tf").value = slot.timeframe;
      $("f-stop").value = ((slot.stop_pct ?? 0) * 100).toFixed(2);
      $("f-risk").value = ((slot.risk_pct ?? 0) * 100).toFixed(2);
    }
    renderParamFields(slot);
    renderTpFields(slot);
  }

  function renderParamFields(slot) {
    const box = $("param-fields");
    const schema = slot.param_schema || [];
    const key = `${slot.id}|${slot.name}|${schema.map((p) => p.key + ":" + p.type).join(",")}`;
    if (box.dataset.key !== key) {
      box.dataset.key = key;
      box.innerHTML = schema
        .map((p) => {
          // 后端 Param 类型里字符串是 "str"（如 AlphaMaster 的 am_url）。
          // 这类参数不能用 number 输入，否则浏览器会先清空 URL。
          const text = p.type === "str";
          const attrs = text
            ? ' autocomplete="off" spellcheck="false"'
            : ` min="${p.min}" max="${p.max}" step="${p.step}"`;
          return `<label title="${esc(p.desc)}">${esc(p.label)}
            <input type="${text ? "text" : "number"}" data-param="${esc(p.key)}"${attrs}
                   value="${esc(slot.params?.[p.key] ?? p.default)}" />
          </label>`;
        })
        .join("");
      box.querySelectorAll("input").forEach((el) =>
        el.addEventListener("input", () => {
          strategyDirty = true;
        })
      );
    } else if (!strategyDirty) {
      schema.forEach((p) => {
        const el = box.querySelector(`[data-param="${p.key}"]`);
        if (el) el.value = slot.params?.[p.key] ?? p.default;
      });
    }
  }

  // 止盈模式预设：bag=落袋为安型（紧档，适合震荡策略）；trend=吃趋势型（宽档，适合趋势策略）。
  // 档位定义：pct=浮盈百分比触发，close=累计平仓比例（0~1），最后一档 close=1.0 是清仓档。
  const TP_TIERS = [
    { id: "f-tp1-pct", closeId: "f-tp1-close", dPct: 1.0, dClose: 0.3 },
    { id: "f-tp2-pct", closeId: "f-tp2-close", dPct: 2.0, dClose: 0.6 },
    { id: "f-tp3-pct", closeId: "f-tp3-close", dPct: 3.0, dClose: 1.0 },
  ];

  // 按策略类别推荐止盈预设：趋势/突破类吃趋势(宽)，回归/震荡类落袋为安(紧)。
  // category 来自策略库 spec.category，前端渲染槽位时已带上。
  const TP_RECOMMEND = {
    trend: "trend",
    breakout: "trend",
    momentum: "trend",
    trend_follow: "trend",
    mean_reversion: "bag",
    reversion: "bag",
    range: "bag",
    scalping: "bag",
    grid: "bag",
  };
  function tpRecommendFor(slot) {
    if (!slot) return null;
    const cat = String(slot.category || "").toLowerCase();
    return TP_RECOMMEND[cat] || null;
  }

  const TP_PRESETS = {
    bag: {
      label: "落袋为安型",
      desc: "收益率刚达到 +1% 就先平 30%、+2% 平到 60%、+3% 全部清仓。仓位一赚就跑，落袋为安。适合震荡回归、网格类策略——胜率高但单次赚得少。弱点：大单边行情会提前离场，吃不到后面的利润。",
      tiers: [{ pct: 1.0, close: 0.3 }, { pct: 2.0, close: 0.6 }, { pct: 3.0, close: 1.0 }],
    },
    trend: {
      label: "吃趋势型",
      desc: "要收益率跑到 +5% 才平 30%、+8% 平到 60%、+12% 才清仓。仓位拿得住，让利润多跑。适合通道突破、趋势跟随策略——大单边行情能吃到更多。弱点：震荡市里价格常在档位间来回，可能最后空手而归。",
      tiers: [{ pct: 5.0, close: 0.3 }, { pct: 8.0, close: 0.6 }, { pct: 12.0, close: 1.0 }],
    },
  };

  function renderTpFields(slot) {
    const box = $("tp-fields");
    const modeSel = $("f-tp-mode");
    if (!box || !modeSel) return;
    const tp = slot.tp_roi;
    if (!strategyDirty) {
      // tp_roi 反向映射：null→global；[]→off；匹配预设→bag/trend；其他→custom
      modeSel.value = (tp === null || tp === undefined) ? "global"
        : (Array.isArray(tp) && tp.length === 0) ? "off"
        : (Array.isArray(tp) && JSON.stringify(tp) === JSON.stringify(TP_PRESETS.bag.tiers)) ? "bag"
        : (Array.isArray(tp) && JSON.stringify(tp) === JSON.stringify(TP_PRESETS.trend.tiers)) ? "trend"
        : "custom";
      const items = Array.isArray(tp) ? tp : (TP_PRESETS[modeSel.value] ? TP_PRESETS[modeSel.value].tiers : null);
      TP_TIERS.forEach((t, i) => {
        const pctEl = $(t.id);
        const closeEl = $(t.closeId);
        const item = items ? items[i] : null;
        const d = TP_PRESETS[modeSel.value] ? TP_PRESETS[modeSel.value].tiers[i] : null;
        if (pctEl) pctEl.value = (item && item.pct != null) ? item.pct : (d ? d.pct : t.dPct);
        if (closeEl) closeEl.value = ((item && item.close != null) ? item.close * 100 : ((d ? d.close : t.dClose) * 100)).toFixed(1);
      });
    }
    syncTpVisibility();
  }

  function syncTpVisibility() {
    const box = $("tp-fields");
    const modeSel = $("f-tp-mode");
    if (!box || !modeSel) return;
    const mode = modeSel.value;
    // 只有自定义档位才展开可编辑面板；预设只读展示，改预设用选自定义。
    box.style.display = mode === "custom" ? "" : "none";
    const hintEl = $("tp-hint");
    if (!hintEl) return;
    const COMMON = "（模拟盘与实盘同样生效）";
    if (mode === "bag") {
      hintEl.textContent = "🎯 落袋为安型：" + TP_PRESETS.bag.desc + COMMON;
    } else if (mode === "trend") {
      hintEl.textContent = "📈 吃趋势型：" + TP_PRESETS.trend.desc + COMMON;
    } else if (mode === "global") {
      hintEl.textContent = "跟随全局止盈——用系统风控里全局配置的收益率档位（当前 +1%/+2%/+3%），"
        + "所有槽位统一管理。" + COMMON;
    } else if (mode === "off") {
      hintEl.textContent = "🚫 关闭本槽位止盈——持仓收益率涨到多少都不自动平仓，"
        + "只靠止损、追踪止损或你手动平仓离场。" + COMMON;
    } else {
      hintEl.textContent = "⚙️ 自定义档位：三档依次填「持仓收益率% 触发」和「平仓%」，"
        + "档3 建议填 100% 作为清仓档。" + COMMON;
    }
    // 逐档说明：每档「价格浮盈% 触发 → 累计平仓%」+ 对应 5x 下的保证金收益率
    const noteEl = $("tp-tiers-note");
    if (noteEl) {
      let tiers = null;
      if (mode === "bag") tiers = TP_PRESETS.bag.tiers;
      else if (mode === "trend") tiers = TP_PRESETS.trend.tiers;
      else if (mode === "custom") {
        tiers = [1, 2, 3].map(i => ({
          pct: Number(($("f-tp" + i + "-pct") || {}).value || 0),
          close: Number(($("f-tp" + i + "-close") || {}).value || 0) / 100,
        })).filter(t => t.pct > 0);
      } else if (mode === "global") {
        tiers = (editing && editing.tp_roi) || null;
      }
      if (tiers && tiers.length) {
        const rows = tiers.map((t, i) => {
          const pct = Number(t.pct) || 0;
          const close = Number(t.close) || 0;
          const lev = (editing && editing.position && editing.position.leverage) || 5;
          const marginRet = (pct * lev).toFixed(1);
          const closeTxt = close >= 0.999 ? "全部清仓" : `累计平 ${(close * 100).toFixed(0)}%`;
          return `<div class="tier-note-row">
            <span class="tier-idx">档${i + 1}</span>
            <span class="tier-cond">持仓收益率 ≥ <b>+${pct.toFixed(1)}%</b></span>
            <span class="tier-arrow">→</span>
            <span class="tier-act">${closeTxt}</span>
            <span class="tier-hint">≈保证金 +${marginRet}%</span>
          </div>`;
        }).join("");
        noteEl.hidden = false;
        noteEl.innerHTML = '<div class="tiers-title">档位说明：持仓收益率达到多少触发</div>' + rows;
      } else {
        noteEl.hidden = true;
        noteEl.innerHTML = "";
      }
    }
    // 追加智能推荐：依据当前槽位策略类别提示该选哪个预设
    const rec = tpRecommendFor(editing);
    const catLabel = editing && (editing.category_label || editing.category);
    const recEl = $("tp-recommend");
    if (recEl) {
      if (rec) {
        const recLabel = TP_PRESETS[rec] ? TP_PRESETS[rec].label : rec;
        recEl.hidden = false;
        recEl.textContent = "💡 推荐：" + catLabel + " 类策略 → " + recLabel
          + "（点击可一键套用）";
        recEl.dataset.rec = rec;
      } else {
        recEl.hidden = true;
        recEl.textContent = "";
        delete recEl.dataset.rec;
      }
    }
  }

  // 点推荐 → 一键套用该预设
  if ($("tp-recommend")) {
    $("tp-recommend").addEventListener("click", () => {
      const rec = $("tp-recommend").dataset.rec;
      if (rec && TP_PRESETS[rec]) {
        $("f-tp-mode").value = rec;
        strategyDirty = true;
        syncTpVisibility();
      }
    });
  }

  // ------------------------------------------------------------ 持仓
  function renderPositions(positions, slots) {
    const tbody = document.querySelector("#pos-table tbody");
    $("pos-count").textContent = `${positions.length} 个仓位 / 上限 ${(window.__limits || {}).max_open_positions ?? "—"}`;
    if (!positions.length) {
      tbody.innerHTML = '<tr><td colspan="9" class="empty">当前空仓</td></tr>';
      return;
    }
    const owner = {};
    slots.forEach((s) => {
      if (s.position) owner[keyOf(s.position.symbol)] = s;
    });
    tbody.innerHTML = positions
      .map((p) => {
        const s = owner[keyOf(p.symbol)];
        const side = p.position_side === "long" ? "多" : "空";
        const cls = p.position_side === "long" ? "long" : "short";
        const hasNet = p.unrealized_net !== undefined && p.unrealized_net !== null;
        const upl = hasNet ? p.unrealized_net : p.unrealized;
        const uplTitle = hasNet ? ' title="净额：已扣开平双边手续费与滑点缓冲"' : "";
        return `<tr>
          <td>${s ? `<span class="mono">${esc(s.id)}</span>` : '<span class="dim">未认领</span>'}</td>
          <td>${esc(p.symbol)}</td>
          <td><span class="tag ${cls}">${side}</span></td>
          <td>${num(p.qty, 4)}</td>
          <td>${num(p.entry)}</td>
          <td>${num(p.mark)}</td>
          <td>${num(s && s.position ? s.position.stop : null)}</td>
          <td>${num(p.liq_price)}</td>
          <td class="${pnlClass(upl)}"${uplTitle}>${num(upl, 4)}</td>
        </tr>`;
      })
      .join("");
  }

  function renderLimits(limits, pf) {
    window.__limits = limits;
    const rows = [
      ["杠杆硬上限", `${limits.max_leverage ?? "--"}x`],
      ["单笔风险上限", pct(limits.risk_per_trade, 1)],
      ["日回撤熔断", pct(limits.max_daily_drawdown, 1)],
      ["并发持仓上限", `${limits.max_open_positions ?? "--"}`],
      ["组合总风险", `${pct(pf.max_total_risk, 1)}`],
      ["组合保证金上限", `${pct(pf.max_gross_margin_pct, 0)}`],
      ["槽位数量上限", `${pf.max_slots ?? "--"}`],
    ];
    $("limits").innerHTML = rows.map(([k, v]) => `<div><dt>${k}</dt><dd>${v}</dd></div>`).join("");
  }

  // ------------------------------------------------------------ 策略库
  function catLabel(cat) {
    return (libData && libData.categories && libData.categories[cat]) || (cat === "evotrader" ? "进化交易员" : cat);
  }

  // 实时信号徽章：卡片上显示"这个策略现在对着自己的标的/周期，做多/做空/观望"。
  function signalBadge(sig) {
    if (!sig) return "";
    const side = String(sig.side || "flat");
    const cls = side === "long" ? "long" : side === "short" ? "short" : "flat";
    const txt = side === "long" ? "🟢 做多" : side === "short" ? "🔴 做空" : "⚪ 观望";
    const age = sig.at ? ageText(Date.now() / 1000 - sig.at) : "";
    const reason = sig.reason ? esc(String(sig.reason).slice(0, 60)) : "";
    return `<div class="lib-signal ${cls}">
      <b>${txt}</b>${age ? `<span class="ago">${esc(age)}</span>` : ""}
      ${reason ? `<div class="sig-reason">${reason}</div>` : ""}
    </div>`;
  }

  // 中文策略解释块（进化策略专用，对齐内置策略的 desc/risk_note）。
  function explainBlock(it) {
    if (it.source !== "evotrader" && it.category !== "evotrader") return "";
    const ex = it.explain || {};
    const cmp = (ex.params_vs_default || []).map((r) =>
      `<span class="cmp-row">${esc(r.label)} ${esc(r.value)}<i>(${esc(r.delta)})</i></span>`
    ).join("");
    return `<div class="lib-explain">
      <div class="ex-line"><b>适用行情：</b>${esc(ex.market || "趋势")}</div>
      <div class="ex-line"><b>原理：</b>${esc(ex.principle || it.desc || "")}</div>
      <div class="ex-line"><b>参数对比默认：</b>${cmp || "—"}</div>
      <div class="ex-line"><b>风控：</b>${esc(ex.risk_rule || "")}</div>
    </div>`;
  }

  // 模拟盘实战战绩条 + 操作按钮（晋升至实盘 / 装载到槽位）。
  function statsBlock(it) {
    const st = it.stats || {};
    const pnl = Number(st.pnl || 0);
    const pnlCls = pnl > 0 ? "pos" : pnl < 0 ? "neg" : "";
    const wr = st.trades ? (Number(st.wins || 0) / st.trades * 100).toFixed(0) : "—";
    const isEvo = it.source === "evotrader" || it.category === "evotrader";
    let btns = "";
    if (isEvo) {
      btns = `<div class="lib-actions">
        <button class="btn-mini load-slot" data-name="${esc(it.name)}">装载到槽位</button>
        <button class="btn-mini promote" data-name="${esc(it.name)}">晋升至实盘</button>
      </div>`;
    }
    return `<div class="lib-stats">
      <span>成交 <b>${st.trades || 0}</b></span>
      <span>胜率 <b>${wr}%</b></span>
      <span>净盈亏 <b class="${pnlCls}">${pnl >= 0 ? "+" : ""}${pnl.toFixed(2)}U</b></span>
      ${btns}
    </div>`;
  }

  function renderLibFilter(categories) {
    const box = $("lib-filter");
    const entries = [["all", "全部"]].concat(Object.entries(categories || {}));
    box.innerHTML = entries
      .map(
        ([k, v]) =>
          `<button class="chip ${libFilter === k ? "active" : ""}" data-filter="${esc(k)}">${esc(v)}</button>`
      )
      .join("");
  }

  // 打分徽章：卡片上直接显示"这个策略跑我现在这个标的/周期得多少分"。
  // 打分面板在页面下方，用户看策略库时没有上下文；把分数贴到卡片上，
  // 点哪张就是看哪张 —— 这是这一步的全部目的。
  function scoreBadge(sc) {
    if (!sc) {
      return `<div class="lib-score"><span class="na">未打分</span></div>`;
    }
    if (sc.error) {
      return `<div class="lib-score d"><span class="na">${esc(sc.error)}</span></div>`;
    }
    const g = String(sc.grade || "").toLowerCase();
    const cls = ["a", "b", "c", "d"].indexOf(g) >= 0 ? g : "";
    const score = isFinite(sc.score) ? Number(sc.score).toFixed(1) : "--";
    const r = isFinite(sc.r_mean) ? `${sc.r_mean >= 0 ? "+" : ""}${Number(sc.r_mean).toFixed(2)}R` : "";
    const age = sc.at ? ageText(Date.now() / 1000 - sc.at) : "";
    return `<div class="lib-score ${cls}" title="按当前槽位的标的与周期打分">
      <b>${score}</b><span>${esc(sc.grade || "")} 级</span>
      ${r ? `<span>· ${r}</span>` : ""}
      ${sc.trades ? `<span>· ${sc.trades} 笔</span>` : ""}
      ${age ? `<span class="ago">${esc(age)}</span>` : ""}
    </div>`;
  }

  function ageText(sec) {
    if (!isFinite(sec) || sec < 0) return "";
    if (sec < 60) return "刚刚";
    if (sec < 3600) return `${Math.floor(sec / 60)}分钟前`;
    if (sec < 86400) return `${Math.floor(sec / 3600)}小时前`;
    return `${Math.floor(sec / 86400)}天前`;
  }

  function renderLib(data) {
    libData = data;
    fillBtCompare(data.items);
    const items = data.items || [];
    const active = (items.find((i) => i.active) || {}).title || "—";
    const sc = data.scoring || {};
    $("lib-count").textContent = `${items.length} 个策略 · 槽位 ${data.slot || "—"} 当前 ${active}`;
    renderLibFilter(data.categories);
    const shown = items.filter((it) => libFilter === "all" || it.category === libFilter);
    $("strategy-lib").innerHTML = shown
      .map((it) => {
        const params = Object.entries(it.defaults || {})
          .map(([k, v]) => `${k}=${v}`)
          .join(" · ");
        const isEvo = it.source === "evotrader" || it.category === "evotrader";
        const evoBadge = isEvo
          ? '<span class="lib-evo-badge">🧬 进化交易员 / EvoTrader</span>'
          : "";
        return `<div class="lib-card ${it.active ? "active" : ""} ${isEvo ? "evo" : ""}" data-name="${esc(it.name)}">
          <div class="lib-top">
            <strong>${esc(it.title)}</strong>
            <span class="tag ${esc(it.category)}">${esc(catLabel(it.category))}</span>
          </div>
          ${evoBadge}
          <p class="lib-desc">${esc(it.desc)}</p>
          ${signalBadge(it.signal)}
          ${explainBlock(it)}
          ${statsBlock(it)}
          ${scoreBadge(it.score)}
          <div class="lib-meta">建议止损 ${(Number(it.stop_hint) * 100).toFixed(1)}%</div>
          <div class="lib-meta mono">${esc(params)}</div>
          ${it.active ? '<span class="lib-badge">该槽位运行中</span>' : ""}
        </div>`;
      })
      .join("");

    // 卡片头部的说明：告诉用户这个分数是哪来的、什么时候算的
    const hint = $("lib-score-hint");
    if (hint) {
      if (sc.at) {
        hint.textContent =
          `分数 ${ageText(Date.now() / 1000 - sc.at)} · ${sc.symbol || ""} ${sc.timeframe || ""}` +
          ` · ${sc.source || ""} ${sc.bars || 0} 根`;
        hint.hidden = false;
      } else {
        hint.textContent = "还没有打分 — 滚到下方「策略打分」跑一次，分数会自动贴到卡片上";
        hint.hidden = false;
      }
    }
  }

  async function loadStrategies() {
    try {
      const query = selectedSlot ? `?slot=${encodeURIComponent(selectedSlot)}` : "";
      renderLib(await api("/api/strategies" + query));
    } catch (err) {
      if (!/令牌/.test(err.message)) {
        $("lib-count").textContent = "策略库加载失败：" + err.message;
      }
    }
  }

  $("lib-filter").addEventListener("click", (ev) => {
    const btn = ev.target.closest("[data-filter]");
    if (!btn) return;
    libFilter = btn.dataset.filter;
    if (libData) renderLib(libData);
  });

  $("strategy-lib").addEventListener("click", async (ev) => {
    // 操作按钮（装载到槽位 / 晋升至实盘）优先处理
    const actBtn = ev.target.closest(".lib-actions button");
    if (actBtn) {
      const name = actBtn.dataset.name;
      if (!name) return;
      if (actBtn.classList.contains("promote")) {
        await doPromote(name);
        return;
      }
      if (actBtn.classList.contains("load-slot")) {
        await doLoadSlot(name);
        return;
      }
      return;
    }
    const card = ev.target.closest(".lib-card");
    if (!card || card.classList.contains("active") || !libData) return;
    const name = card.dataset.name;
    const spec = (libData.items || []).find((i) => i.name === name);
    if (!spec || !selectedSlot) return;
    try {
      const first = await api("/api/command", {
        method: "POST",
        body: JSON.stringify({ cmd: "switch_strategy", payload: { slot: selectedSlot, name } }),
      });
      openModal(
        `把 ${selectedSlot} 切换到「${spec.title}」`,
        `${first.message}　该槽位止损将设为建议值 ${(Number(spec.stop_hint) * 100).toFixed(1)}%，其他槽位不受影响。`,
        async (code) => {
          try {
            await api("/api/command", {
              method: "POST",
              body: JSON.stringify({ cmd: "switch_strategy", code }),
            });
            strategyDirty = false;
            await loadStrategies();
            poll();
          } catch (err) {
            alert("切换失败：" + err.message);
          }
        }
      );
    } catch (err) {
      alert("操作失败：" + err.message);
    }
  });

  // 装载进化策略到当前槽位（调用 /api/command switch_strategy）
  async function doLoadSlot(name) {
    if (!selectedSlot) { alert("请先选择一个槽位"); return; }
    try {
      const first = await api("/api/command", {
        method: "POST",
        body: JSON.stringify({ cmd: "switch_strategy", payload: { slot: selectedSlot, name } }),
      });
      openModal(
        `把 ${selectedSlot} 装载「${name}」`,
        `${first.message}　该槽位止损将设为建议值。`,
        async (code) => {
          try {
            await api("/api/command", {
              method: "POST",
              body: JSON.stringify({ cmd: "switch_strategy", code }),
            });
            strategyDirty = false;
            await loadStrategies();
            poll();
          } catch (err) { alert("装载失败：" + err.message); }
        }
      );
    } catch (err) { alert("装载失败：" + err.message); }
  }

  // 三段式晋升：模拟盘策略 → 复制到实盘库（人工确认，绝不覆盖运行中槽位）
  async function doPromote(name) {
    const spec = (libData.items || []).find((i) => i.name === name);
    if (!spec) return;
    const ok = confirm(
      `确认将「${spec.title}」晋升至实盘策略库？\n` +
      "这只复制到实盘库生成卡片，不会自动装载到运行中槽位。\n" +
      "你需要到实盘控制台（8787）再手动装载。"
    );
    if (!ok) return;
    try {
      const r = await api("/api/evo/promote", {
        method: "POST",
        body: JSON.stringify({ name }),
      });
      alert("晋升成功：" + (r.strategy ? r.strategy.name : name) + "（实盘库）");
    } catch (err) {
      alert("晋升失败：" + err.message);
    }
  }

  // ------------------------------------------------------------ 槽位卡片交互
  $("slot-grid").addEventListener("click", async (ev) => {
    const card = ev.target.closest(".slot-card");
    if (!card) return;
    const id = card.dataset.slot;
    const slot = slotsData.find((s) => s.id === id);
    const act = (ev.target.closest("[data-act]") || {}).dataset;
    if (!act || act.act === "edit") {
      selectSlot(id);
      // 点"编辑"时把右侧"槽位参数"面板滚动进视口并短暂高亮。
      // 面板在长页面下方，不滚过去用户以为"点了没用"。
      if (act && act.act === "edit") {
        const form = $("strategy-form");
        const panel = form && form.closest(".card");
        if (panel) {
          panel.scrollIntoView({ behavior: "smooth", block: "center" });
          panel.classList.add("edit-focus");
          setTimeout(() => panel.classList.remove("edit-focus"), 1200);
        }
      }
      return;
    }
    if (!slot) return;
    try {
      if (act.act === "toggle") {
        // 停用只停止开新仓，不市价平仓；平仓必须走下面的独立动作。
        await slotCommand(slot.slot_enabled ? "disable_slot" : "enable_slot", id);
        return;
      }
      if (act.act === "disable-close") {
        // 「停用并平仓」是独立动作，复用现有 4 位确认码流程。
        await slotCommand("disable_and_close_slot", id);
        return;
      }
      if (act.act === "close") {
        const first = await api("/api/command", {
          method: "POST",
          body: JSON.stringify({ cmd: "close_slot", payload: { slot: id } }),
        });
        openModal(`平掉 ${id} 的持仓`, first.message, async (code) => {
          try {
            const done = await api("/api/command", {
              method: "POST",
              body: JSON.stringify({ cmd: "close_slot", payload: { slot: id }, code }),
            });
            alert(done.result || "已提交，下一 tick 执行");
            poll();
          } catch (err) {
            alert("执行失败：" + err.message);
          }
        });
      }
    } catch (err) {
      alert("操作失败：" + err.message);
    }
  });

  // ------------------------------------------------------------ 图表
  function drawChart() {
    const canvas = $("equity-chart");
    const dpr = window.devicePixelRatio || 1;
    const cssW = canvas.clientWidth || 600;
    const cssH = 180;
    canvas.width = cssW * dpr;
    canvas.height = cssH * dpr;
    const ctx = canvas.getContext("2d");
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, cssW, cssH);

    const pad = { l: 8, r: 8, t: 12, b: 22 };
    const w = cssW - pad.l - pad.r;
    const h = cssH - pad.t - pad.b;

    const pts = chartData.filter((p) => Number.isFinite(p.v));
    if (pts.length < 2) {
      ctx.fillStyle = "#9aa2ad";
      ctx.font = "13px system-ui";
      ctx.textAlign = "center";
      ctx.fillText("等待净值采样（每 60 秒一个点）", cssW / 2, cssH / 2);
      $("equity-hint").textContent = "每分钟采样";
      return;
    }

    const vals = pts.map((p) => p.v);
    let min = Math.min(...vals);
    let max = Math.max(...vals);
    if (max - min < 1e-6) {
      max += 0.5;
      min -= 0.5;
    }
    const padV = (max - min) * 0.12;
    min -= padV;
    max += padV;

    const x = (i) => pad.l + (i / (pts.length - 1)) * w;
    const y = (v) => pad.t + h - ((v - min) / (max - min)) * h;

    ctx.strokeStyle = "#eef0f3";
    ctx.lineWidth = 1;
    for (let i = 0; i <= 3; i += 1) {
      const gy = pad.t + (h / 3) * i;
      ctx.beginPath();
      ctx.moveTo(pad.l, gy);
      ctx.lineTo(pad.l + w, gy);
      ctx.stroke();
    }

    const rising = vals[vals.length - 1] >= vals[0];
    const stroke = rising ? "#d93026" : "#0f9d58";

    const grad = ctx.createLinearGradient(0, pad.t, 0, pad.t + h);
    grad.addColorStop(0, rising ? "rgba(217,48,38,.16)" : "rgba(15,157,88,.16)");
    grad.addColorStop(1, "rgba(255,255,255,0)");
    ctx.beginPath();
    ctx.moveTo(x(0), pad.t + h);
    pts.forEach((p, i) => ctx.lineTo(x(i), y(p.v)));
    ctx.lineTo(x(pts.length - 1), pad.t + h);
    ctx.closePath();
    ctx.fillStyle = grad;
    ctx.fill();

    ctx.beginPath();
    pts.forEach((p, i) => (i === 0 ? ctx.moveTo(x(i), y(p.v)) : ctx.lineTo(x(i), y(p.v))));
    ctx.strokeStyle = stroke;
    ctx.lineWidth = 1.8;
    ctx.lineJoin = "round";
    ctx.stroke();

    const lastX = x(pts.length - 1);
    const lastY = y(vals[vals.length - 1]);
    ctx.beginPath();
    ctx.arc(lastX, lastY, 3, 0, Math.PI * 2);
    ctx.fillStyle = stroke;
    ctx.fill();

    ctx.fillStyle = "#8b929c";
    ctx.font = "11px system-ui";
    ctx.textAlign = "left";
    ctx.fillText(num(max, 2), pad.l, pad.t - 2);
    ctx.fillText(num(min, 2), pad.l, pad.t + h + 14);
    $("equity-hint").textContent = `${pts.length} 个采样点 · 最新 ${num(vals[vals.length - 1])}`;
  }

  // ------------------------------------------------------------ 告警
  function renderAlerts(alerts) {
    const feed = $("alert-feed");
    if (!alerts.length && !feed.children.length) {
      feed.innerHTML = '<li class="empty" style="grid-template-columns:1fr">暂无事件</li>';
      return;
    }
    if (feed.firstElementChild && feed.firstElementChild.classList.contains("empty")) {
      feed.innerHTML = "";
    }
    const icon = { info: "•", warn: "⚠", error: "⛔" };
    const cls = { info: "dim", warn: "up", error: "up" };
    alerts.forEach((a) => {
      const li = document.createElement("li");
      const t = (a.ts || "").slice(11, 19);
      li.innerHTML = `<time>${t}</time><span class="${cls[a.level] || "dim"}">${icon[a.level] || "•"}</span><span>${esc(a.text)}</span>`;
      feed.prepend(li);
    });
    while (feed.children.length > 200) feed.removeChild(feed.lastElementChild);
  }

  // ------------------------------------------------------------ 交易流水
  // 「每笔交易我盈利了多少 我亏了多少」——这是用户唯一会主动翻的表格。
  // 因此单独轮询、独立渲染：混进 poll() 会让它跟着 3 秒一次的全页刷新抖动，
  // 而交易本身几分钟才一笔，10 秒完全够。
  const TL_POLL_MS = 10000;

  const signed = (v, digits = 2) => {
    const n = Number(v);
    if (!Number.isFinite(n)) return "—";
    return (n > 0 ? "+" : n < 0 ? "−" : "") +
      Math.abs(n).toLocaleString("zh-CN", { minimumFractionDigits: digits, maximumFractionDigits: digits });
  };

  const money = (v, digits = 2) => {
    const n = Number(v);
    if (!Number.isFinite(n)) return "—";
    return n.toLocaleString("zh-CN", { minimumFractionDigits: digits, maximumFractionDigits: digits });
  };

  function fmtHold(sec) {
    const s = Number(sec) || 0;
    if (s <= 0) return "—";
    const d = Math.floor(s / 86400);
    const h = Math.floor((s % 86400) / 3600);
    const m = Math.floor((s % 3600) / 60);
    if (d) return `${d}天${h}时`;
    if (h) return `${h}时${m}分`;
    return `${Math.max(1, m)}分`;
  }

  function fmtTime(epoch) {
    const n = Number(epoch) || 0;
    if (!n) return "—";
    const d = new Date(n * 1000);
    const p = (x) => String(x).padStart(2, "0");
    return `${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
  }

  // 交易流水表格永远只画最近 40 行：500 条铺出来会把页面拖死，
  // 而真正要复盘的部分都在最近几十笔里。
  const TL_ROWS = 40;

  function renderTrades(d) {
    const st = d.stats || {};
    const rows = (d.trades || []).slice(0, TL_ROWS);
    const n = Number(st.trades) || 0;

    $("tl-hint").textContent = n
      ? `${n} 笔已平仓 · 今日 ${st.today_trades || 0} 笔`
      : "还没有平仓记录";
    if ($("tl-path") && d.journal) $("tl-path").textContent = d.journal.text_path || "data/trades.log";

    // ---- KPI 区 ----
    const net = Number(st.net) || 0;
    const heroCls = net > 0 ? " gain" : net < 0 ? " loss" : "";
    const todayNet = Number(st.today_net) || 0;
    const pf = st.profit_factor;
    const wr = st.win_rate;

    // 首页 KPI「今日盈亏」：流水轮询后覆盖权益差口径。
    // 权益差（equity - day_start_equity）会被 day_start_equity 污染归零，
    // 流水口径 today_net 才是真实已实现盈亏，这里同步回填。
    if ($("kpi-pnl") && st.today_trades !== undefined) {
      // 唯一写入点：今日盈亏 = 已实现流水口径（today_net）。
      const pnlEl2 = $("kpi-pnl");
      pnlEl2.textContent = (todayNet > 0 ? "+" : "") + num(todayNet) + " USDT";
      pnlEl2.className = "kpi-value " + pnlClass(todayNet);
    }

    const kpis = [
      `<div class="tl-kpi hero${heroCls}">
         <span>累计净盈亏（已扣手续费）</span>
         <strong class="${pnlClass(net)}">${net >= 0 ? "+" : "−"}${money(Math.abs(net))}</strong>
         <small>USDT · 共 ${n} 笔</small>
       </div>`,
      `<div class="tl-kpi">
         <span>今日净盈亏</span>
         <strong class="${pnlClass(todayNet)}">${todayNet >= 0 ? "+" : "−"}${money(Math.abs(todayNet))}</strong>
         <small>USDT · 今日 ${st.today_trades || 0} 笔 · ${esc(st.day_tag || "")} 起</small>
       </div>`,
      `<div class="tl-kpi">
         <span>胜率</span>
         <strong>${wr === null || wr === undefined ? "—" : (Number(wr) * 100).toFixed(1) + "%"}</strong>
         <small>盈 ${st.wins || 0} / 亏 ${st.losses || 0}${st.flat ? ` / 平 ${st.flat}` : ""}</small>
       </div>`,
      `<div class="tl-kpi">
         <span>盈亏比</span>
         <strong>${pf === null || pf === undefined ? "—" : Number(pf).toFixed(2)}</strong>
         <small>总盈利 ÷ 总亏损</small>
       </div>`,
      `<div class="tl-kpi">
         <span>期望值 / 笔</span>
         <strong class="${pnlClass(st.expectancy)}">${signed(st.expectancy)}</strong>
         <small>USDT · 平均 ${Number(st.expectancy_r || 0).toFixed(2)}R</small>
       </div>`,
    ];
    $("tl-kpis").innerHTML = n
      ? kpis.join("")
      : `<div class="tl-empty">还没有平仓记录。<b>第一笔平仓后</b>这里会出现「赚了多少 / 亏了多少」。</div>`;

    if (!n) {
      $("tl-split").innerHTML = "";
      $("tl-table").querySelector("tbody").innerHTML = "";
      return;
    }

    // ---- 拆分条：按槽位 / 按原因 / 最大单笔 ----
    const chips = [];
    const bySlot = st.by_slot || {};
    Object.entries(bySlot)
      .sort((a, b) => Number(b[1].net) - Number(a[1].net))
      .forEach(([slot, s]) => {
        const v = Number(s.net) || 0;
        chips.push(
          `<span class="tl-chip ${v > 0 ? "gain" : v < 0 ? "loss" : ""}" title="${esc(slot)} · ${s.trades} 笔 · 胜率 ${(Number(s.win_rate || 0) * 100).toFixed(0)}%">` +
          `${esc(slot)} <b class="${pnlClass(v)}">${signed(v)}</b></span>`
        );
      });
    const byReason = st.by_reason || {};
    const stopNet = byReason.stop ? Number(byReason.stop.net) : null;
    if (stopNet !== null) {
      chips.push(
        `<span class="tl-chip loss" title="止损单合计">止损 ${byReason.stop.trades} 笔 <b class="${pnlClass(stopNet)}">${signed(stopNet)}</b></span>`
      );
    }
    if (st.best) {
      chips.push(
        `<span class="tl-chip gain" title="${esc(st.best.symbol)} ${esc(st.best.side)}">` +
        `最大单笔盈利 <b>${signed(st.best.pnl_net)}</b>（${Number(st.best.r_multiple).toFixed(2)}R）</span>`
      );
    }
    if (st.worst) {
      chips.push(
        `<span class="tl-chip loss" title="${esc(st.worst.symbol)} ${esc(st.worst.side)}">` +
        `最大单笔亏损 <b>${signed(st.worst.pnl_net)}</b>（${Number(st.worst.r_multiple).toFixed(2)}R）</span>`
      );
    }
    const fee = Number(st.fee) || 0;
    if (fee) chips.push(`<span class="tl-chip">手续费合计 <b>${money(Math.abs(fee))}</b> USDT</span>`);
    $("tl-split").innerHTML = chips.join("");

    // ---- 明细表 ----
    $("tl-table").querySelector("tbody").innerHTML = rows
      .map((t) => {
        const v = Number(t.net) || 0;
        const cls = v > 0 ? "tl-gain" : v < 0 ? "tl-loss" : "";
        const sideCls = t.side === "long" ? "long" : "short";
        const sideText = t.side === "long" ? "多" : "空";
        const gross = Number(t.pnl) || 0;
        const fee1 = Number(t.fee) || 0;
        const r = Number(t.r_multiple) || 0;
        return `<tr class="${cls}">
          <td>${fmtTime(t.closed_at)}</td>
          <td>${esc(t.slot)}</td>
          <td>${esc(t.symbol)}</td>
          <td><span class="tag ${sideCls}">${sideText}</span></td>
          <td class="tl-num">${money(t.entry, 2)}</td>
          <td class="tl-num">${money(t.exit, 2)}${t.is_estimate ? '<span class="tl-est" title="平仓价取自最后一次标记价，不是成交价">估</span>' : ""}</td>
          <td class="tl-num">${Number(t.qty || 0).toFixed(4)}</td>
          <td class="tl-num tl-net ${pnlClass(v)}">${signed(v)}</td>
          <td class="tl-pair"><b class="${pnlClass(gross)}">${signed(gross)}</b> / ${money(fee1)}</td>
          <td class="tl-num ${pnlClass(r)}">${r >= 0 ? "+" : "−"}${Math.abs(r).toFixed(2)}R</td>
          <td class="tl-num dim">${fmtHold(t.hold_sec)}</td>
          <td><small>${esc(t.reason_label || "—")}</small></td>
        </tr>`;
      })
      .join("");
  }

  async function pollTrades() {
    if (!$("tl-kpis")) return;
    try {
      const d = await api(`/api/trades?limit=${TL_ROWS}`);
      keepScroll(() => renderTrades(d));
    } catch (e) {
      // 静默：交易流水拿不到不该盖掉主面板的报错
      $("tl-hint").textContent = "流水读取失败：" + e.message;
    }
  }

  async function pollAlerts() {
    try {
      const data = await api(`/api/alerts?since=${lastAlertId}`);
      const list = data.alerts || [];
      if (list.length) {
        lastAlertId = Math.max(lastAlertId, ...list.map((a) => a.id));
        renderAlerts(list);
      }
    } catch (e) {
      /* 静默，下一轮重试 */
    }
  }

  // ------------------------------------------------------------ 交互
  // 统一包住「会重建 DOM」的渲染，避免轮询把用户的滚动位置弹走。
  // 页面上的卡片是整块 innerHTML 替换的，替换瞬间容器高度会短暂变成 0，
  // 浏览器随即把 scrollY 夹到 0；恢复页面时不会自动回到原位。
  // 用户滚到底部看某笔亏损记录，每 3 秒被弹回顶部，这一块就没法用了。
  //
  // 要做两次恢复：同步一次 + 下一帧再一次。canvas 的 drawChart 走
  // requestAnimationFrame，真正的回流发生在下一帧 —— 只同步恢复的话，
  // 画面会在下一帧又被拉回去（实测表现为「滚下去又弹回来一点」）。
  function keepScroll(fn) {
    const y = window.scrollY;
    try {
      return fn();
    } finally {
      if (window.scrollY !== y) window.scrollTo(0, y);
      if (window.requestAnimationFrame) {
        requestAnimationFrame(() => {
          if (window.scrollY !== y) window.scrollTo(0, y);
        });
      }
    }
  }

  async function poll() {
    try {
      const state = await api("/api/state");
      keepScroll(() => renderState(state));
    } catch (err) {
      if (err && err.message === "需要访问令牌") {
        $("subtitle").textContent = "需要访问令牌：点右上角 🔑 设置";
        setPill($("pill-link"), "需要访问令牌", "warn");
      } else {
        $("subtitle").textContent = "连接失败：" + err.message;
        setPill($("pill-link"), "无法连接 Agent", "bad");
      }
    }
    pollAlerts();
  }

  function openModal(title, desc, onConfirm, expected = "") {
    $("modal-title").textContent = title;
    $("modal-desc").textContent = desc;
    const input = $("modal-input");
    input.value = "";
    input.maxLength = expected ? Math.max(4, expected.length) : 4;
    input.setAttribute("inputmode", expected ? "text" : "numeric");
    input.placeholder = expected ? `输入「${expected}」确认` : "4 位确认码";
    $("modal").hidden = false;
    input.focus();
    pendingCmd = onConfirm;
    pendingExpected = expected;
  }

  function closeModal() {
    $("modal").hidden = true;
    pendingCmd = null;
    pendingExpected = "";
  }

  $("modal-cancel").addEventListener("click", closeModal);
  $("modal-ok").addEventListener("click", async () => {
    const code = $("modal-input").value.trim();
    if (!pendingCmd) return;
    if (pendingExpected && code !== pendingExpected) {
      $("modal-desc").textContent = `输入不匹配：请完整输入「${pendingExpected}」后再确认。`;
      $("modal-input").focus();
      $("modal-input").select();
      return;
    }
    if (!pendingExpected && !code) {
      $("modal-desc").textContent = "请输入 4 位确认码后再确认。";
      $("modal-input").focus();
      return;
    }
    const fn = pendingCmd;
    closeModal();
    await fn(code);
  });

  const CMD_LABEL = {
    close_all: "全平所有仓位",
    disable_strategy: "全部槽位停用",
    enable_strategy: "全部槽位启用",
    reset_breaker: "复位熔断",
  };

  document.querySelectorAll("[data-cmd]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const cmd = btn.dataset.cmd;
      try {
        const first = await api("/api/command", {
          method: "POST",
          body: JSON.stringify({ cmd }),
        });
        openModal(CMD_LABEL[cmd] || cmd, first.message, async (code) => {
          try {
            const done = await api("/api/command", {
              method: "POST",
              body: JSON.stringify({ cmd, code }),
            });
            alert(done.result || "已执行");
            poll();
          } catch (err) {
            alert("执行失败：" + err.message);
          }
        });
      } catch (err) {
        alert("操作失败：" + err.message);
      }
    });
  });

  async function slotCommand(cmd, id) {
    try {
      const first = await api("/api/command", {
        method: "POST",
        body: JSON.stringify({ cmd, payload: { slot: id } }),
      });
      openModal(`${cmd} · ${id}`, first.message, async (code) => {
        try {
          const done = await api("/api/command", {
            method: "POST",
            body: JSON.stringify({ cmd, payload: { slot: id }, code }),
          });
          alert(done.result || "已执行");
          poll();
        } catch (err) {
          alert("执行失败：" + err.message);
        }
      });
    } catch (err) {
      alert("操作失败：" + err.message);
    }
  }

  $("btn-stop-slot").addEventListener("click", () => selectedSlot && slotCommand("disable_slot", selectedSlot));
  $("btn-start-slot").addEventListener("click", () => selectedSlot && slotCommand("enable_slot", selectedSlot));
  $("btn-close-slot").addEventListener("click", () => selectedSlot && slotCommand("close_slot", selectedSlot));

  // 槽位参数表单
  $("strategy-form").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    if (!editing) return;
    const params = {};
    const schema = new Map((editing.param_schema || []).map((p) => [p.key, p]));
    document.querySelectorAll("#param-fields input[data-param]").forEach((el) => {
      const key = el.dataset.param;
      const spec = schema.get(key);
      const raw = el.value;
      if (spec && spec.type === "str") {
        // 字符串参数保留原文；空值或与原配置相同则不提交，
        // 避免把 URL / 数据源代码 / 品种代码误写成 0 或空串。
        if (raw === "" || raw === String(editing.params?.[key] ?? "")) return;
        params[key] = raw;
        return;
      }
      if (raw === "") return;
      params[key] = Number(raw);
    });
    // 止盈档位：按 UI 模式构建 tp_roi 提交
    const tpMode = $("f-tp-mode") ? $("f-tp-mode").value : "global";
    let tp_roi;
    if (tpMode === "global") {
      tp_roi = null;
    } else if (tpMode === "bag") {
      tp_roi = JSON.parse(JSON.stringify(TP_PRESETS.bag.tiers));
    } else if (tpMode === "trend") {
      tp_roi = JSON.parse(JSON.stringify(TP_PRESETS.trend.tiers));
    } else if (tpMode === "off") {
      tp_roi = [];
    } else {
      tp_roi = [];
      TP_TIERS.forEach((t) => {
        const pctEl = $(t.id);
        const closeEl = $(t.closeId);
        if (!pctEl || !closeEl) return;
        const pct = Number(pctEl.value);
        const close = Number(closeEl.value) / 100;
        if (pct > 0 && close > 0) tp_roi.push({ pct, close });
      });
    }
    const payload = {
      slot: editing.id,
      name: editing.name,
      params,
      timeframe: $("f-tf").value,
      stop_pct: Number($("f-stop").value) / 100,
      risk_pct: Number($("f-risk").value) / 100,
      tp_roi,
    };
    const msg = $("strategy-msg");
    try {
      await api("/api/slot", { method: "POST", body: JSON.stringify(payload) });
      msg.textContent = `已保存到 ${editing.id}，下一 tick 生效`;
      strategyDirty = false;
      await loadStrategies();
      poll();
    } catch (err) {
      msg.textContent = "保存失败：" + err.message;
    }
  });

  ["f-tf", "f-stop", "f-risk"].forEach((id) =>
    $(id).addEventListener("input", () => {
      strategyDirty = true;
    })
  );

  // 止盈模式切换 → 显隐三档输入；任一输入变更都标记 dirty
  if ($("f-tp-mode")) {
    $("f-tp-mode").addEventListener("change", () => {
      strategyDirty = true;
      syncTpVisibility();
    });
  }
  document.querySelectorAll("#tp-fields input").forEach((el) =>
    el.addEventListener("input", () => {
      strategyDirty = true;
    })
  );

  $("slot-toggle").addEventListener("change", (ev) => {
    if (!editing) return;
    const enable = ev.target.checked;
    slotCommand(enable ? "enable_slot" : "disable_slot", editing.id);
    ev.target.checked = !enable;   // 等服务端确认后再由轮询刷新回真实状态
  });

  // ------------------------------------------------------------ 跨槽位回测
  // 这一块的唯一重点不是"哪个策略收益高"，而是"这几条腿有没有在赌同一件事"。
  // 所以相关性矩阵和 warnings 放在最显眼的位置，收益表反而靠后。
  const BT_COLORS = ["#2a5bd7", "#d64545", "#0f9d88", "#8a5cf6", "#e8a33d", "#0ea5e9", "#c026d3", "#65a30d"];
  let btChipsBuilt = "";
  let btLast = null;

  function syncBtSlots(slots) {
    const box = $("bt-slots");
    if (!box) return;
    const sig = (slots || []).map((s) => `${s.id}:${s.enabled}:${s.title}`).join("|");
    if (sig === btChipsBuilt) return;          // 同一批槽位不重绘，避免勾选状态被轮询冲掉
    btChipsBuilt = sig;
    box.innerHTML = (slots || [])
      .map(
        (s) => `<label class="bt-chip ${s.enabled ? "on" : ""}" title="${esc(s.risk_note || "")}">
          <input type="checkbox" value="${esc(s.id)}" ${s.enabled ? "checked" : ""} />
          ${esc(s.id)} ${assetTag(s.asset_class || "crypto")} <small>${esc(s.title)} · ${esc(s.timeframe)}</small>
        </label>`
      )
      .join("");
  }

  function fillBtCompare(items) {
    const sel = $("bt-compare");
    if (!sel) return;
    const keep = sel.value;
    sel.innerHTML =
      '<option value="">（不加）</option>' +
      (items || [])
        .map((it) => `<option value="${esc(it.name)}">${esc(it.title)}</option>`)
        .join("");
    if (keep && (items || []).some((it) => it.name === keep)) sel.value = keep;
  }

  function corrCell(v, isDiag) {
    if (isDiag) return `<td class="diag">1.00</td>`;
    const a = 0.06 + 0.34 * Math.min(1, Math.abs(Number(v) || 0));
    const bg = v >= 0 ? `rgba(214,69,69,${a})` : `rgba(15,157,136,${a})`;
    return `<td style="background:${bg}">${(Number(v) >= 0 ? "+" : "") + Number(v).toFixed(2)}</td>`;
  }

  function corrTable(title, labels, matrix) {
    const head = labels.map((l) => `<th>${esc(l)}</th>`).join("");
    const rows = matrix
      .map(
        (row, i) =>
          `<tr><th>${esc(labels[i])}</th>${row.map((v, j) => corrCell(v, i === j)).join("")}</tr>`
      )
      .join("");
    return `<div class="bt-chart-box"><h4>${esc(title)}</h4>
      <table class="corr-table"><thead><tr><th></th>${head}</tr></thead><tbody>${rows}</tbody></table></div>`;
  }

  function drawBtCurve(data) {
    const canvas = $("bt-portfolio");
    if (!canvas || !data || !data.length) return;
    const dpr = window.devicePixelRatio || 1;
    const w = canvas.clientWidth || 600;
    const h = 180;
    canvas.width = w * dpr;
    canvas.height = h * dpr;
    const ctx = canvas.getContext("2d");
    ctx.scale(dpr, dpr);
    ctx.clearRect(0, 0, w, h);

    const pad = { l: 46, r: 8, t: 10, b: 18 };
    const base = data[0] || 1;
    const pctData = data.map((v) => (v / base - 1) * 100);
    const lo = Math.min(0, ...pctData);
    const hi = Math.max(0, ...pctData);
    const span = hi - lo || 1;
    const x = (i) => pad.l + (i / Math.max(1, data.length - 1)) * (w - pad.l - pad.r);
    const y = (v) => pad.t + (1 - (v - lo) / span) * (h - pad.t - pad.b);

    ctx.strokeStyle = "#eef0f3";
    ctx.lineWidth = 1;
    for (let k = 0; k <= 4; k++) {
      const v = lo + (span * k) / 4;
      ctx.beginPath();
      ctx.moveTo(pad.l, y(v));
      ctx.lineTo(w - pad.r, y(v));
      ctx.stroke();
      ctx.fillStyle = "#8a93a3";
      ctx.font = "10px ui-monospace, monospace";
      ctx.textAlign = "right";
      ctx.fillText(`${v.toFixed(1)}%`, pad.l - 4, y(v) + 3);
    }

    const zeroY = y(0);
    ctx.strokeStyle = "#c9cfd8";
    ctx.beginPath();
    ctx.moveTo(pad.l, zeroY);
    ctx.lineTo(w - pad.r, zeroY);
    ctx.stroke();

    const last = pctData[pctData.length - 1];
    const color = last >= 0 ? "#d64545" : "#0f9d88";
    ctx.strokeStyle = color;
    ctx.lineWidth = 1.6;
    ctx.beginPath();
    pctData.forEach((v, i) => (i ? ctx.lineTo(x(i), y(v)) : ctx.moveTo(x(i), y(v))));
    ctx.stroke();

    ctx.fillStyle = color;
    ctx.globalAlpha = 0.06;
    ctx.lineTo(x(pctData.length - 1), zeroY);
    ctx.lineTo(x(0), zeroY);
    ctx.closePath();
    ctx.fill();
    ctx.globalAlpha = 1;
  }

  // ------------------------------------------------------------ 组合层风险预算
  const SCHEME_NAME = {
    equal: "等权（现在）",
    inv_vol: "逆波动",
    risk_parity: "纯风险平价",
    suggested: "建议（分组）",
  };

  function allocBox(a) {
    if (!a) return "";
    const inner = renderAlloc(a);
    return inner ? `<div id="alloc-slot">${inner}</div>` : "";
  }

  function renderAlloc(a) {
    if (!a) return "";
    if (a.ok === false) {
      return `<div class="alloc-box">
        <div class="alloc-head"><h4>组合层建议：按相关矩阵反推风险预算</h4></div>
        <ul class="alloc-notes"><li class="warn">${esc(a.error || "这次回测没有生成预算分配")}</li></ul>
      </div>`;
    }

    const pct = (v) => `${(Number(v) * 100).toFixed(2)}%`;
    const plan = a.plan || [];
    const peak = Math.max(0.0001, ...plan.map((p) => Math.max(Number(p.current || 0), Number(p.suggested || 0))));
    const groupSize = {};
    plan.forEach((p) => { groupSize[p.group] = (groupSize[p.group] || 0) + 1; });

    const rows = plan
      .map((p) => {
        const cur = Number(p.current || 0);
        const sug = Number(p.suggested || 0);
        const wCur = Math.max(0, Math.min(100, (cur / peak) * 100));
        const wSug = Math.max(0, Math.min(100, (sug / peak) * 100));
        const cls = sug < cur - 1e-9 ? "down" : sug > cur + 1e-9 ? "up" : "";
        const vcls = /^上调|波动最低/.test(p.verdict) ? "up" : /^下调|^封顶|建议停用/.test(p.verdict) ? "down" : "";
        const shared = groupSize[p.group] > 1;
        return `<tr>
          <td><div class="slot-name">
            <b>${esc(p.slot)}</b>
            <small><span class="alloc-group ${shared ? "shared" : ""}">G${p.group + 1}${shared ? " 同组" : ""}</span>
              平均相关 ${Number(p.avg_abs_corr || 0).toFixed(2)} · 波动 ${Number(p.vol || 0).toFixed(2)}</small>
          </div></td>
          <td class="num">${pct(cur)}</td>
          <td class="num" style="font-weight:600">${pct(sug)}</td>
          <td><div class="alloc-bar ${cls}" title="条形=建议 ${pct(sug)}，竖线=现在 ${pct(cur)}">
            <b style="width:${wSug}%"></b><i style="left:calc(${wCur}% - 1px)"></i>
          </div></td>
          <td class="num">${(Number(p.risk_contrib || 0) * 100).toFixed(0)}%</td>
          <td class="alloc-verdict ${vcls}">${esc(p.verdict || "")}</td>
        </tr>`;
      })
      .join("");

    const table = `<div class="bt-table-wrap"><table class="bt-table">
      <thead><tr><th>槽位</th><th>现 risk</th><th>建议 risk</th><th>条形=建议 / 竖线=现在</th><th>风险贡献</th><th>判定</th></tr></thead>
      <tbody>${rows}</tbody></table></div>`;

    const schemes = a.schemes || {};
    const srow = Object.keys(SCHEME_NAME)
      .filter((k) => schemes[k])
      .map((k) => {
        const s = schemes[k];
        const hl = k === "suggested" ? ' style="background:#f2f6ff;font-weight:600"' : "";
        return `<tr${hl}><td>${SCHEME_NAME[k]}</td>
          <td class="num">${Number(s.port_vol || 0).toFixed(4)}</td>
          <td class="num">${(Number(s.max_contrib || 0) * 100).toFixed(0)}%</td>
          <td class="num">${Number(s.effective || 0).toFixed(2)}</td></tr>`;
      })
      .join("");
    const schemeTable = srow
      ? `<div class="bt-table-wrap"><table class="bt-table">
           <thead><tr><th>方案（同总预算、同上限）</th><th>组合波动</th><th>最大单腿贡献</th><th>有效独立槽位</th></tr></thead>
           <tbody>${srow}</tbody></table></div>
         <div class="alloc-ctl" style="margin-top:2px">
           <span class="hint">组合波动按「相对总预算」算，花不满预算的方案数字会更低；
           有效独立槽位是真实分散度 —— 拿重复腿刷高它没有意义。</span>
         </div>`
      : "";

    const notes = (a.notes || [])
      .map((n) => `<li class="${/上限|不足|停用|放大/.test(n) ? "warn" : ""}">${esc(n)}</li>`)
      .join("");

    const groups = (a.groups || [])
      .filter((g) => (g.slots || []).length > 1)
      .map((g) => `${esc(g.slots.join(" + "))} 共 ${pct(g.budget)}`)
      .join("；");

    return `<div class="alloc-box">
      <div class="alloc-head">
        <h4>组合层建议：按相关矩阵反推风险预算</h4>
        <small>总预算 ${pct(a.total_risk)} · 单槽上限 ${pct(a.cap)} · 下限 ${pct(a.floor)} ·
          方法 ${esc(a.method === "grouped_risk_parity" ? "分组风险平价" : a.method)}</small>
      </div>
      ${groups ? `<div class="alloc-head" style="margin-top:4px"><small>同质腿合并：${groups}</small></div>` : ""}
      <ul class="alloc-notes">${notes}</ul>
      ${table}
      ${schemeTable}
      <div class="alloc-ctl">
        <label>总风险预算
          <input id="alloc-total" type="number" step="0.5" min="0.5"
                 max="${(Number(a.max_total_risk || 0.04) * 100).toFixed(1)}"
                 value="${(Number(a.total_risk || 0) * 100).toFixed(1)}">%
        </label>
        <button id="alloc-apply">按新预算重算</button>
        <span class="hint">不重跑回测，直接用同一份相关性矩阵重算</span>
      </div>
    </div>`;
  }

  async function recomputeAlloc() {
    const input = $("alloc-total");
    const btn = $("alloc-apply");
    if (!input || !btn) return;
    const total = Number(input.value);
    if (!(total > 0)) return;
    btn.disabled = true;
    btn.textContent = "重算中…";
    try {
      const data = await api("/api/portfolio/alloc", {
        method: "POST",
        body: JSON.stringify({ total_risk: total / 100 }),
      });
      const slot = $("alloc-slot");
      if (slot) slot.innerHTML = renderAlloc(data);
    } catch (err) {
      const slot = $("alloc-slot");
      if (slot) slot.innerHTML = `<div class="alloc-box"><ul class="alloc-notes"><li class="warn">${esc(err.message)}</li></ul></div>`;
    } finally {
      const b = $("alloc-apply");
      if (b) { b.disabled = false; b.textContent = "按新预算重算"; }
    }
  }

  function renderBacktest(res) {
    const body = $("bt-body");
    if (!body) return;
    if (!res || res.ok === false) {
      body.innerHTML = `<ul class="bt-warn"><li>${esc((res && res.error) || "还没有回测结果")}</li></ul>`;
      return;
    }
    const pf = res.portfolio || {};
    const corr = res.correlation || {};
    const win = res.window || {};
    $("bt-hint").textContent =
      `${win.bars || 0} 根 · 初始 ${win.initial_equity}U · 手续费 ${win.fee_bps}bp · 滑点 ${win.slippage_bps}bp · 不复利`;

    const metric = (label, value, cls) =>
      `<div class="bt-metric"><span>${esc(label)}</span><b class="${cls || ""}">${value}</b></div>`;

    const eff = Number(corr.effective_slots || 0);
    const maxC = Number(corr.max_abs_corr || 0);
    const effCls = eff < 1.6 ? "up" : eff >= 2.6 ? "down" : "";
    const maxCls = maxC >= Number(corr.threshold || 0.6) ? "up" : "";

    const summary = `<div class="bt-metrics">
      ${metric("组合收益", `${(Number(pf.return_pct || 0) * 100).toFixed(2)}%`, pnlClass(pf.return_pct))}
      ${metric("组合最大回撤", `${(Number(pf.max_drawdown_pct || 0) * 100).toFixed(2)}%`)}
      ${metric("组合夏普", Number(pf.sharpe || 0).toFixed(2))}
      ${metric("交易笔数", pf.trades || 0)}
      ${metric("有效独立槽位", `${eff.toFixed(2)} / ${(corr.labels || []).length}`, effCls)}
      ${metric("最大相关性", maxC.toFixed(2), maxCls)}
    </div>`;

    const rows = (res.slots || [])
      .map((s) => {
        const st = s.stats || {};
        return `<tr>
          <td><div class="slot-name"><b>${esc(s.slot)}</b><small>${esc(s.title)} · ${esc(s.timeframe)} · 止损 ${(Number(s.stop_pct) * 100).toFixed(1)}%</small></div></td>
          <td class="num ${pnlClass(st.return_pct)}">${(Number(st.return_pct) * 100).toFixed(2)}%</td>
          <td class="num">${(Number(st.max_drawdown_pct) * 100).toFixed(2)}%</td>
          <td class="num">${Number(st.sharpe || 0).toFixed(2)}</td>
          <td class="num">${st.trades || 0}</td>
          <td class="num">${((Number(st.win_rate) || 0) * 100).toFixed(1)}%</td>
          <td class="num">${Number(st.profit_factor || 0).toFixed(2)}</td>
          <td class="num">${((Number(st.exposure_pct) || 0) * 100).toFixed(1)}%</td>
          <td class="num dim">${st.rejected || 0}</td>
        </tr>`;
      })
      .join("");

    const table = `<div class="bt-table-wrap"><table class="bt-table">
      <thead><tr>
        <th>槽位</th><th>收益</th><th>最大回撤</th><th>夏普</th><th>交易</th>
        <th>胜率</th><th>盈亏比</th><th>持仓占比</th><th>拒单</th>
      </tr></thead><tbody>${rows}</tbody></table></div>`;

    const labels = corr.labels || [];
    const matrices =
      corr.return_matrix && corr.return_matrix.length
        ? `<div class="bt-metrics" style="grid-template-columns:1fr 1fr;gap:16px;align-items:start">
             ${corrTable("逐 bar 收益相关性（>阈值 = 分散无效）", labels, corr.return_matrix)}
             ${corrTable("持仓方向相关性（>0.8 = 赌同一件事）", labels, corr.position_matrix)}
           </div>
           <div class="bt-legend"><span>负相关</span><i style="background:linear-gradient(90deg,rgba(15,157,136,.55),#f6f8fb,rgba(214,69,69,.55))"></i><span>正相关</span></div>`
        : "";

    const pairs = (corr.pairs || [])
      .map(
        (p) => `<tr>
          <td>${esc(p.a)} / ${esc(p.b)}</td>
          <td class="num ${pnlClass(p.return_corr)}">${(p.return_corr >= 0 ? "+" : "") + Number(p.return_corr).toFixed(2)}</td>
          <td class="num">${(p.position_corr >= 0 ? "+" : "") + Number(p.position_corr).toFixed(2)}</td>
          <td class="dim">${esc((p.flags || []).join("；") || "—")}</td>
        </tr>`
      )
      .join("");
    const pairTable = pairs
      ? `<div class="bt-table-wrap"><table class="bt-table">
           <thead><tr><th>组合</th><th>收益相关</th><th>方向相关</th><th>判定</th></tr></thead>
           <tbody>${pairs}</tbody></table></div>`
      : "";

    const warns = (res.warnings || [])
      .map((w) => {
        const bad = /赌同一件事|分散无效|碰|亏/.test(w);
        return `<li class="${bad ? "bad" : ""}">${esc(w)}</li>`;
      })
      .join("");

    body.innerHTML =
      summary +
      `<ul class="bt-warn">${
        warns || '<li class="info">没有触发任何告警。注意：没有告警不等于策略有效，只说明样本里没暴露问题。</li>'
      }</ul>` +
      table +
      matrices +
      pairTable +
      allocBox(res.allocation) +
      `<div class="bt-chart-box"><h4>组合资金曲线（${(res.slots || []).length} 条腿 —— 假设同时运行）</h4>
         <canvas id="bt-portfolio" height="180"></canvas></div>`;

    btLast = res.portfolio_curve || [];
    drawBtCurve(btLast);
  }

  async function runBacktest() {
    const btn = $("bt-run");
    const ids = Array.from(document.querySelectorAll("#bt-slots input:checked")).map((el) => el.value);
    if (!ids.length) {
      $("bt-body").innerHTML = '<ul class="bt-warn"><li>先勾选至少一个槽位</li></ul>';
      return;
    }
    const body = {
      slots: ids,
      source: $("bt-source").value,
      regime: $("bt-regime").value,
      bars: Number($("bt-bars").value) || 1200,
      initial_equity: Number($("bt-equity").value) || 100,
      threshold: Number($("bt-threshold").value) || 0.6,
    };
    // 只在选了本地文件时才带上 file 字段，否则后端会误以为要用文件源
    const picked = $("bt-file") ? $("bt-file").value : "";
    if (body.source === "file" && picked) body.file = picked;

    // 对照槽位：拿第一个被勾选槽位的标的和周期，套一个不同策略，看它能不能真的分散
    const cmp = $("bt-compare").value;
    if (cmp) {
      const first = slotsData.find((s) => s.id === ids[0]);
      if (first) {
        body.compare = [
          {
            id: `whatif-${cmp}`,
            symbol: first.symbol,
            name: cmp,
            timeframe: first.timeframe,
            stop_pct: first.stop_pct,
            risk_pct: first.risk_pct,
          },
        ];
      }
    }

    btn.disabled = true;
    btn.textContent = "回测中…";
    try {
      renderBacktest(await api("/api/backtest", { method: "POST", body: JSON.stringify(body) }));
    } catch (err) {
      $("bt-body").innerHTML = `<ul class="bt-warn"><li class="bad">${esc(err.message)}</li></ul>`;
    } finally {
      btn.disabled = false;
      btn.textContent = "跑回测";
    }
  }

  $("bt-run").addEventListener("click", runBacktest);

  // 数据源 = 本地文件 时，才显示文件下拉，并去后端拉可用文件列表。
  // 之前这个联动完全没有：用户选了"本地文件"，页面上却没有任何地方
  // 能指定文件，后端只能按 <币种小写>_<周期>.csv 猜，而 fetch_history.py
  // 产出的是大写币种 → 永远"文件不存在"。
  async function syncBtSource() {
    const isFile = $("bt-source").value === "file";
    $("bt-file-wrap").style.display = isFile ? "" : "none";
    if (!isFile) return;
    const sel = $("bt-file");
    if (sel.dataset.loaded === "1") return;
    try {
      const d = await api("/api/backtest/data");
      const files = d.files || [];
      sel.innerHTML = '<option value="">（自动匹配）</option>' +
        files.map((f) => `<option value="${esc(f.name)}">${esc(f.name)} — ${f.size_kb} KB</option>`).join("");
      sel.dataset.loaded = "1";
      // 数据源本身也要提示：交易所只给 1000 根，长样本必须走本地文件
      if (!files.length) {
        sel.innerHTML = '<option value="">（还没有本地数据，先跑 tools/fetch_history.py）</option>';
      }
    } catch (err) {
      sel.innerHTML = `<option value="">读取文件列表失败：${esc(err.message)}</option>`;
    }
  }
  $("bt-source").addEventListener("change", syncBtSource);
  syncBtSource();

  // ------------------------------------------------------------ 策略打分
  // 和回测的分工：回测回答"我配的这 3 个槽位表现如何"（验证既有配置），
  // 打分回答"18 个策略里哪个该上"（发现新配置）。所以是两个独立面板。
  async function loadScoreFiles() {
    const sel = $("sc-file");
    if (!sel) return;
    try {
      const d = await api("/api/backtest/data");
      const files = d.files || [];
      sel.innerHTML = '<option value="">（自动匹配）</option>' +
        files.map((f) => `<option value="${esc(f.name)}">${esc(f.name)}</option>`).join("");
    } catch (_) { /* 文件列表拿不到就保持"自动匹配"，不影响打分 */ }
  }

  async function runScoring() {
    const btn = $("sc-run");
    const body = {
      source: $("sc-source").value,
      bars: Number($("sc-bars").value) || 1000,
      windows: Number($("sc-windows").value) || 3,
      max_slots: Number($("sc-max").value) || 3,
    };
    if ($("sc-align")) body.align = $("sc-align").value;
    const f = $("sc-file").value;
    if (body.source === "file" && f) body.file = f;

    btn.disabled = true;
    btn.textContent = "打分中…";
    const slotMode = (body.align || "slot") === "slot";
    $("sc-body").innerHTML = '<ul class="alloc-notes"><li>' +
      (slotMode
        ? "正在按每个槽位的标的+周期逐策略回测，分数会自动贴到策略库卡片上…"
        : "正在按各策略的建议周期逐策略回测，横向比较谁最强…") +
      "</li></ul>";
    try {
      const d = await api("/api/scoring", { method: "POST", body: JSON.stringify(body) });
      renderScoring(d);
      // 关键一步：打分结果要立刻贴回策略库卡片。
      // 服务端已经把快照存进 state，这里只要重新拉一次 /api/strategies，
      // 卡片上的分数就更新了 —— 用户不用自己去对照两张表。
      loadStrategies();
    } catch (err) {
      $("sc-body").innerHTML = `<ul class="bt-warn"><li class="bad">${esc(err.message)}</li></ul>`;
    } finally {
      btn.disabled = false;
      btn.textContent = "打分";
    }
  }

  // AI 复核区块。三种状态都要说清楚，不能"没有就什么都不显示"：
  //   1. 有意见 → 摊开 verdict / 认可 / 可疑 / 风险提示 / 建议
  //   2. 降级   → 说明为什么没生效（没开 / 没 key / 报错），并强调规则打分照常有效
  //   3. 未请求 → 什么都不显示（body.ai=false 时）
  function renderAiReview(ai) {
    if (!ai) return "";
    if (ai.ok && ai.review) {
      const r = ai.review;
      const conf = isFinite(r.confidence) ? `<span class="ai-conf">可信度 ${r.confidence}</span>` : "";
      const usage = ai.usage && ai.usage.total_tokens ? `${ai.usage.total_tokens} tokens` : "";
      const meta = [ai.provider || "", ai.model || "", ai.latency_ms ? `${(ai.latency_ms / 1000).toFixed(1)}s` : "", usage]
        .filter(Boolean).join(" · ");
      const list = (items, cls) => (items && items.length)
        ? `<ul class="ai-list ${cls}">${items.map((x) =>
            `<li><b>${esc(x.strategy)}</b>${x.reason ? ` — ${esc(x.reason)}` : ""}</li>`).join("")}</ul>`
        : "";
      return `<div class="ai-box">
        <div class="ai-head">
          <h4>AI 复核</h4>
          ${conf}
          <span class="ai-meta">${esc(meta)}</span>
        </div>
        ${r.verdict ? `<p class="ai-verdict">${esc(r.verdict)}</p>` : ""}
        ${r.approve && r.approve.length ? `<div class="ai-sec"><h5>认可</h5>${list(r.approve, "ok")}</div>` : ""}
        ${r.reject && r.reject.length ? `<div class="ai-sec"><h5>存疑</h5>${list(r.reject, "bad")}</div>` : ""}
        ${r.warnings && r.warnings.length
          ? `<div class="ai-sec"><h5>风险提示</h5><ul class="ai-list warn">${
              r.warnings.map((w) => `<li>${esc(w)}</li>`).join("")}</ul></div>` : ""}
        ${r.advice ? `<div class="ai-sec"><h5>建议</h5><p class="ai-advice">${esc(r.advice)}</p></div>` : ""}
        <p class="ai-foot">模型只做复核，不改分数、不改等级、不触发下单。分数与推荐仍由规则打分器决定。</p>
      </div>`;
    }
    // 降级：这不是错误，是设计好的退化路径，文案不能写得像故障
    const why = ai.error || "未启用";
    return `<div class="ai-box degraded">
      <div class="ai-head"><h4>AI 复核</h4><span class="ai-meta">未生效</span></div>
      <p class="ai-verdict">${esc(why)}</p>
      <p class="ai-foot">规则打分结果完全有效，AI 只是可选的第二意见。到
        <a href="/profile">个人中心 → AI 大模型</a> 配置并开启即可。</p>
    </div>`;
  }


  // ── 一键启用推荐 ──────────────────────────────────────────────────────────
  async function applyRecommendation() {
    const btn = $("sc-apply");
    if (!btn) return;
    btn.disabled = true;
    btn.textContent = "执行中…";
    try {
      const r = await api("/api/scoring/apply", { method: "POST", body: "{}" });
      const n = (r.applied || []).length;
      const errs = (r.errors || []).length;
      const skp = (r.skipped || []).length;
      const msgs = [];
      if (n) msgs.push(`✓ ${n} 个槽位已配置推荐策略`);
      if (errs) msgs.push(`⚠ ${errs} 个配置失败`);
      if (skp) msgs.push(`⊘ ${skp} 个跳过（槽位不足）`);
      if (!msgs.length) msgs.push("没有可用的推荐");
      const detail = (r.applied || []).map(a =>
        `${a.slot}: ${a.title || a.strategy}（${a.grade || "?"}级，${(a.risk_pct * 100).toFixed(2)}%风险，${a.timeframe}）`
      ).join("\n");
      const errMsgs = (r.errors || []).map(e =>
        `${e.slot || "?"}: ${e.error}`
      ).join("\n");
      const allMsg = [...msgs, "", detail, errMsgs].filter(Boolean).join("\n");
      // 点击即执行；失败时用普通提示框说明。
      // 全成功 → 按钮上短暂显示结果后自动恢复；有失败 → 才用普通提示框说明。
      const hasErr = errs > 0;
      const btn2 = $("sc-apply");
      if (hasErr) {
        alert("一键启用结果：\n" + allMsg);
      } else if (btn2) {
        const orig = "⚡ 一键运行推荐";
        btn2.textContent = "✓ " + (n || "已执行") + (skp ? ("，跳过 " + skp) : "");
        setTimeout(function() { btn2.textContent = orig; }, 4000);
      }
      // 刷新策略库
      await loadStrategies();
      poll();
    } catch (err) {
      alert("一键启用失败：" + err.message);
    } finally {
      btn.disabled = false;
      btn.textContent = "⚡ 一键运行推荐";
    }
  }

  function renderScoring(d) {
    const rec = d.recommendation || {};
    const scores = d.scores || [];
    const regimes = d.regimes || {};

    // 行情状态：ER 衡量趋势/震荡，直接决定"今天该用趋势策略还是回归策略"
    const regimeLine = Object.entries(regimes)
      .map(([tf, r]) =>
        `<span class="tag">${esc(tf)} ${esc(r.label)} <small>ER=${(r.er || 0).toFixed(2)}</small></span>`)
      .join(" ");

    const picks = rec.picks || [];
    const recHtml = picks.length
      ? `<ul class="alloc-notes">${picks.map((p) =>
          `<li><b>${esc(p.title)}</b>（${esc(p.grade)} 级 · ${pct(p.risk_pct)} 风险 · ` +
          `${esc(p.symbol)} ${esc(p.timeframe)}）<br>` +
          `<small>${(p.why || []).map(esc).join("；")}</small></li>`).join("")}</ul>`
      : `<ul class="alloc-notes"><li class="warn">${esc(rec.advice || "没有策略达到启用标准")}</li></ul>`;

    // 表格按分数降序，只显示前 20 行 —— 54 行全铺出来没人看
    const rows = scores.slice(0, 20).map((s) => {
      const cls = s.grade === "A" ? "good" : s.grade === "D" ? "bad" : "";
      const err = s.error ? `<span class="bad">${esc(s.error)}</span>` : "";
      return `<tr>
        <td>${esc(s.title)}<br><small>${esc(s.strategy)}</small></td>
        <td>${esc(s.symbol)} ${esc(s.timeframe)}</td>
        <td class="${cls}"><b>${s.score.toFixed(1)}</b></td>
        <td class="${cls}">${esc(s.grade)}</td>
        <td>${s.trades}</td>
        <td>${s.r_mean >= 0 ? "+" : ""}${s.r_mean.toFixed(2)}R</td>
        <td>${pct(s.worst_dd_pct)}</td>
        <td><small>${(s.reasons || []).slice(0, 2).map(esc).join("；")}${err}</small></td>
      </tr>`;
    }).join("");

    $("sc-body").innerHTML = `
      <div class="alloc">
        <div class="alloc-head"><h4>今日行情状态</h4></div>
        <div class="alloc-notes"><div>${regimeLine || "无数据"}</div></div>
        <div class="alloc-head"><h4>推荐启用</h4></div>
        ${recHtml}
        ${renderAiReview(d.ai_review)}
        <div class="alloc-head"><h4>全部组合（前 20 / 共 ${scores.length} 个，源=${esc(d.source)}，样本=${d.bars} 根）</h4></div>
        <div class="table-wrap">
          <table>
            <thead><tr>
              <th>策略</th><th>标的/周期</th><th>分数</th><th>等级</th>
              <th>笔数</th><th>平均R</th><th>最差回撤</th><th>依据</th>
            </tr></thead>
            <tbody>${rows}</tbody>
          </table>
        </div>
        <div class="alloc-notes"><small>
          笔数 &lt; 5 的策略等级强制为 D —— 一笔运气不能作为启用依据。
          震荡/趋势判别用 Kaufman 效率比 ER：≥0.35 趋势，≤0.15 震荡。
        </small></div>
      </div>`;
    $("sc-hint").textContent = `${scores.length} 个组合 · ${picks.length} 个推荐`;
  }

  if ($("sc-run")) {
    $("sc-run").addEventListener("click", runScoring);
    $("sc-apply").addEventListener("click", applyRecommendation);
    $("sc-source").addEventListener("change", (ev) => {
      const isFile = ev.target.value === "file";
      $("sc-file").parentElement.style.display = isFile ? "" : "none";
      if (isFile) loadScoreFiles();
      // 交易所只给 1000 根，切到 file 时把默认样本量调大
      $("sc-bars").value = isFile ? 2400 : 1000;
    });
    $("sc-file").parentElement.style.display = "none";
  }
  // 事件委托：预算区块每次重绘都会换掉 DOM，绑在容器上才不会失效
  $("bt-body").addEventListener("click", (ev) => {
    if (ev.target.closest("#alloc-apply")) recomputeAlloc();
  });

  window.addEventListener("resize", () => {
    drawChart();
    if (btLast) drawBtCurve(btLast);
  });

  poll();
  loadStrategies();
  pollTrades();
  setInterval(pollTrades, TL_POLL_MS);
  // 打开页面就显示上一次的回测结果（服务端有缓存，不会重跑）
  api("/api/backtest").then(renderBacktest).catch(() => {});
  setInterval(poll, POLL_MS);


  // ======================================================== 行情 K 线面板
  // 依赖 lightweight-charts v4（/vendor 本地部署）。数据来自 /api/backtest
  // 的 ohlc + indicators + trades 时间戳。涨=红(--up) 跌=绿(--down)。
  const KL = {
    chart: null,
    candle: null,
    indLines: [],        // 指标线 series，切换槽位/周期时先清
    curSlot: null,
    curTf: "1h",
    tabsReady: false,
  };

  function cssVar(name, fallback) {
    const v = getComputedStyle(document.documentElement).getPropertyValue(name).trim();
    return v || fallback;
  }

  function klineInit() {
    const box = $("kline-chart");
    if (!box || typeof LightweightCharts === "undefined") return null;
    if (KL.chart) return KL.chart;
    const txt = cssVar("--text", "#1b1f24");
    const line = cssVar("--line", "#e4e7ec");
    KL.chart = LightweightCharts.createChart(box, {
      width: box.clientWidth,
      height: box.clientHeight || 400,
      layout: {
        background: { type: "solid", color: "transparent" },
        textColor: txt,
        fontFamily: "system-ui, -apple-system, sans-serif",
      },
      grid: {
        vertLines: { color: line },
        horzLines: { color: line },
      },
      rightPriceScale: { borderColor: line },
      timeScale: { borderColor: line, timeVisible: true, secondsVisible: false },
      crosshair: { mode: LightweightCharts.CrosshairMode.Normal },
    });
    KL.candle = KL.chart.addCandlestickSeries({
      upColor: cssVar("--up", "#d93026"),       // 涨 = 红
      downColor: cssVar("--down", "#0f9d58"),   // 跌 = 绿
      borderVisible: false,
      wickUpColor: cssVar("--up", "#d93026"),
      wickDownColor: cssVar("--down", "#0f9d58"),
    });
    // 响应式：容器宽度变化时同步
    new ResizeObserver(() => {
      if (KL.chart) KL.chart.applyOptions({ width: box.clientWidth, height: box.clientHeight || 400 });
    }).observe(box);
    // 双击重置视图
    box.addEventListener("dblclick", () => {
      if (KL.chart) KL.chart.timeScale().fitContent();
    });
    return KL.chart;
  }

  function klineClearIndicators() {
    KL.indLines.forEach((s) => { try { KL.chart.removeSeries(s); } catch (e) {} });
    KL.indLines = [];
  }

  // 销毁整个 chart（解决 K 线空白：内联清空 box.innerHTML 会把 chart 的
  // canvas 从文档里摘走，但 KL.chart 仍引用旧实例，导致画到脱离文档的节点上。
  // 每次清空容器前必须先销毁并置空，让 klineInit 重新创建。）
  function klineDestroy() {
    try { if (KL.chart) KL.chart.remove(); } catch (e) {}
    KL.chart = null;
    KL.candle = null;
    KL.indLines = [];
    KL.tabsReady = false;
  }

  function klineAddIndicatorLine(name, color, data) {
    if (!KL.chart || !data || !data.length) return;
    const s = KL.chart.addLineSeries({
      color: color || cssVar("--text-dim", "#6b7280"),
      lineWidth: 1,
      priceLineVisible: false,
      lastValueVisible: false,
    });
    s.setData(data);
    KL.indLines.push(s);
  }

  function klineMarkers(trades, slotId) {
    const marks = [];
    (trades || []).filter((t) => !slotId || t.slot === slotId).forEach((t) => {
      const isLong = t.side === "long";
      marks.push({
        time: t.entry_time,
        position: isLong ? "belowBar" : "aboveBar",
        color: isLong ? cssVar("--down", "#0f9d58") : cssVar("--up", "#d93026"),
        shape: isLong ? "arrowUp" : "arrowDown",
        text: (isLong ? "开多 @" : "开空 @") + t.entry,
      });
      if (t.exit_time) {
        marks.push({
          time: t.exit_time,
          position: "aboveBar",
          color: cssVar("--text-dim", "#6b7280"),
          shape: "circle",
          text: "平仓 @" + t.exit + " (" + (t.pnl > 0 ? "+" : "") + t.pnl + ")",
        });
      }
    });
    marks.sort((a, b) => a.time - b.time);
    if (KL.candle) KL.candle.setMarkers(marks);
  }

  function klineRender(res, slotId) {
    const box = $("kline-chart");
    if (!box) return;
    const slot = (res.slots || []).find((s) => s.slot === slotId) || (res.slots || [])[0];
    if (!slot) {
      box.innerHTML = '<div class="kline-err">没有返回该槽位的回测数据</div>';
      return;
    }
    const ohlc = slot.ohlc || [];
    if (!ohlc.length) {
      box.innerHTML = '<div class="kline-err">该槽位暂无 K 线数据</div>';
      return;
    }
    // 清空前先销毁旧 chart，否则旧 canvas 已脱离文档、画不上去
    klineDestroy();
    box.innerHTML = "";
    // 重置 series（换槽位/周期时容器被清空，需重建 series）
    klineInit();
    klineClearIndicators();

    KL.candle.setData(ohlc.map((c) => ({
      time: c.time, open: c.open, high: c.high, low: c.low, close: c.close,
    })));

    // 指标线（按策略分支）
    const ind = slot.indicators || {};
    const gray = cssVar("--text-dim", "#6b7280");
    Object.keys(ind).forEach((name) => {
      const lines = ind[name];
      klineAddIndicatorLine(name + ".mid", gray, lines.mid);
      klineAddIndicatorLine(name + ".upper", gray, lines.upper);
      klineAddIndicatorLine(name + ".lower", gray, lines.lower);
    });

    // 交易标记
    klineMarkers(slot.trades || [], slotId);
    KL.chart.timeScale().fitContent();
  }

  async function klineLoad(slotId, tf) {
    const box = $("kline-chart");
    const hint = $("kline-hint");
    if (!box) return;
    if (!slotId) {
      box.innerHTML = '<div class="kline-empty">没有可用的槽位</div>';
      return;
    }
    KL.curSlot = slotId;
    KL.curTf = tf;
    // 加载前销毁旧 chart，避免 old canvas 挂在被清掉的容器上
    klineDestroy();
    box.innerHTML = '<div class="kline-empty">加载中…</div>';
    if (hint) hint.textContent = slotId + " · " + tf + " · 加载中…";
    const slot = slotsData.find((s) => s.id === slotId) || {};
    const body = {
      slots: [slotId],
      source: "broker",
      bars: 1200,
      initial_equity: 100,
      timeframe: tf,
    };
    try {
      const ctrl = new AbortController();
      const timer = setTimeout(() => ctrl.abort(), 30000);
      const res = await api("/api/backtest", { method: "POST", body: JSON.stringify(body), signal: ctrl.signal });
      clearTimeout(timer);
      if (!res || res.error) throw new Error(res && res.error ? res.error : "回测失败");
      klineRender(res, slotId);
      if (hint) hint.textContent = slotId + " · " + tf;
    } catch (err) {
      box.innerHTML = '<div class="kline-err">加载失败：' + esc(err.message || err) + '</div>';
      if (hint) hint.textContent = slotId + " · " + tf;
    }
  }

  function klineBuildTabs() {
    const wrap = $("kline-tabs");
    if (!wrap || !slotsData.length) return;
    wrap.innerHTML = "";
    const enabled = slotsData.filter((s) => s.enabled !== false);
    const list = enabled.length ? enabled : slotsData;
    list.forEach((s) => {
      const b = document.createElement("button");
      b.className = "chart-tab" + (s.id === KL.curSlot ? " active" : "");
      b.dataset.slot = s.id;
      b.textContent = s.symbol.replace("/USDT:USDT", "/USDT").replace(":USDT", "") + " · " + (s.timeframe || KL.curTf);
      b.addEventListener("click", () => {
        wrap.querySelectorAll(".chart-tab").forEach((x) => x.classList.remove("active"));
        b.classList.add("active");
        klineLoad(s.id, $("kline-tf").value);
      });
      wrap.appendChild(b);
    });
    KL.tabsReady = true;
    if (!KL.curSlot && list.length) {
      klineLoad(list[0].id, $("kline-tf").value);
    }
  }

  // 周期下拉
  const tfSel = $("kline-tf");
  if (tfSel) {
    tfSel.addEventListener("change", () => {
      if (KL.curSlot) klineLoad(KL.curSlot, tfSel.value);
    });
  }

  // slotsData 是异步 poll 来的：轮询直到拿到，再建 tabs
  (function klineWaitSlots() {
    if (slotsData.length) {
      klineBuildTabs();
    } else {
      setTimeout(klineWaitSlots, 500);
    }
  })();

  // ---------------------------------------------------------- EvoTrader nav
  // 「进化交易员」入口：仅在含 .topbar .pills 的控制台主页生效；
  // 若 index.html 已静态加入同 href 链接则自动跳过，避免重复。
  (function mountEvolveNav() {
    const mount = () => {
      const pills = document.querySelector("header.topbar .pills");
      if (!pills || pills.querySelector('a[href="/evolve"]')) return;
      const link = document.createElement("a");
      link.className = "ghost";
      link.href = "/evolve";
      link.title = "进化交易员 EvoTrader";
      link.textContent = "进化交易员";
      // 控制台 a.ghost 是 32px 图标位；文字导航放开宽度，避免 5 个字被挤压。
      link.style.width = "auto";
      link.style.padding = "0 10px";
      link.style.fontSize = "13px";
      const anchor = pills.querySelector("#btn-profile");
      if (anchor) pills.insertBefore(link, anchor);
      else pills.appendChild(link);
    };
    if (document.readyState === "loading") {
      document.addEventListener("DOMContentLoaded", mount, { once: true });
    } else {
      mount();
    }
  })();

})();
