/* 个人中心：/api/profile 一轮渲染，不依赖任何框架。
   数字一律走 money()：接口返回 null 就是「未知」，不能当 0 显示 ——
   那正是截图里 0.00 最坑的地方（没数据 和 真没钱 看起来一样）。 */
(() => {
  "use strict";

  const $ = (id) => document.getElementById(id);
  const state = { timer: 0, pnlTimer: 0, collapsed: false, data: null, pnlAt: Date.now(), pnlFails: 0 };

  const token = () => localStorage.getItem("agent_token") || "";

  // 内嵌 token 弹窗：替代 window.prompt（内嵌预览面板不支持 prompt）。
  // 返回 Promise，resolve 为 newToken（字符串）或 null（取消）。
  function askTokenModal(reason) {
    return new Promise((resolve) => {
      const modal = $("pf-token-modal");
      const input = $("pf-token-input");
      const note = $("pf-token-note");
      if (!modal || !input) { resolve(null); return; }
      if (note) {
        note.textContent = reason || "接口返回 401，需要访问令牌。";
        note.hidden = false;
        note.className = "pf-note warn";
      }
      input.value = token() || "";
      setSecretToolsVisible("pf-token-input", true);
      openModal("pf-token-modal");
      let done = false;
      const finish = (v) => {
        if (done) return;
        done = true;
        closeModal("pf-token-modal");
        resolve(v);
      };
      $("pf-token-ok").onclick = () => {
        const v = input.value.trim();
        if (v) localStorage.setItem("agent_token", v);
        else localStorage.removeItem("agent_token");
        finish(v || null);
      };
      $("pf-token-skip").onclick = () => finish(null);
      input.onkeydown = (e) => { if (e.key === "Enter") $("pf-token-ok").click(); };
    });
  }

  async function api(path, opts = {}) {
    const headers = { "Content-Type": "application/json" };
    const t = token();
    if (t) headers["X-Agent-Token"] = t;
    const res = await fetch(path, { ...opts, headers });
    if (res.status === 401) {
      const v = await askTokenModal();
      if (v && v.trim()) {
        localStorage.setItem("agent_token", v.trim());
        return api(path, opts);
      }
      throw new Error("未授权：需要访问令牌，但用户取消或环境不支持输入");
    }
    const body = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(body.error || `HTTP ${res.status}`);
    return body;
  }

  // ---------------- 格式化 ----------------
  const isNum = (v) => typeof v === "number" && isFinite(v);

  function money(v, digits = 2) {
    if (!isNum(v)) return "--.--";
    return v.toLocaleString("en-US", {
      minimumFractionDigits: digits,
      maximumFractionDigits: digits,
    });
  }

  function signed(v) {
    if (!isNum(v)) return "--";
    const s = money(Math.abs(v));
    if (v > 0) return "+" + s;
    if (v < 0) return "-" + s;
    return s;
  }

  function ago(sec) {
    if (!isNum(sec)) return "—";
    if (sec < 5) return "刚刚";
    if (sec < 60) return `${Math.floor(sec)} 秒前`;
    if (sec < 3600) return `${Math.floor(sec / 60)} 分钟前`;
    if (sec < 86400) return `${Math.floor(sec / 3600)} 小时前`;
    return `${Math.floor(sec / 86400)} 天前`;
  }

  function dur(sec) {
    if (!isNum(sec)) return "—";
    const d = Math.floor(sec / 86400);
    const h = Math.floor((sec % 86400) / 3600);
    const m = Math.floor((sec % 3600) / 60);
    if (d) return `${d}天 ${h}小时`;
    if (h) return `${h}小时 ${m}分`;
    return `${m}分钟`;
  }

  const esc = (s) =>
    String(s == null ? "" : s).replace(/[&<>"']/g, (c) => ({
      "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
    }[c]));

  // ---------------- 渲染：身份 ----------------
  function renderUser(user) {
    const av = $("pf-avatar");
    if (user.avatar) {
      av.innerHTML = `<img src="${esc(user.avatar)}" alt="" />`;
    } else {
      av.innerHTML = `<span>${esc(user.initial || "?")}</span>`;
    }
    $("pf-name").textContent = user.name || "—";
    $("pf-badges").innerHTML = (user.badges || [])
      .map((b) => `<span class="pf-badge ${esc(b.tone || "plain")}">${esc(b.text)}</span>`)
      .join("");
  }

  // ---------------- 渲染：今日盈亏 ----------------
  // 涨红跌绿（A 股/国内用户习惯），不是国际的绿涨红跌。
  function renderPnl(pnl) {
    const box = $("pf-pnl");
    const val = $("pf-pnl-val");
    const pct = $("pf-pnl-pct");
    const info = $("pf-pnl-info");
    // 今日盈亏主值：优先 today_net（今日策略平仓净额，按北京时间 00:00
    // 切日、次日自动归零）。没有该字段时退回权益差口径（旧数据兼容）。
    const main = isNum(pnl.today_net) ? pnl.today_net : pnl.total;
    if (!pnl || !pnl.ok || !isNum(main)) {
      box.hidden = false;
      val.textContent = "—";
      val.className = "pf-pnl-val";
      pct.textContent = "";
      info.textContent = pnl && pnl.error ? "流水接口未返回" : "";
      const live0 = $("pf-pnl-live");
      if (live0) live0.classList.add("stale");
      return;
    }
    const up = main > 0;
    const down = main < 0;
    box.hidden = false;
    val.textContent = (up ? "+" : "") + money(main);
    val.className = "pf-pnl-val " + (up ? "up" : down ? "down" : "flat");
    // 今日百分比：与主值同口径（today_pct = today_net / 日初权益），
    // 保证数字和百分比正负一致。无 today_pct 时退回账户流水 pct。
    const pctVal = isNum(pnl.today_pct) ? pnl.today_pct : pnl.pct;
    pct.textContent = isNum(pctVal)
      ? `(${pctVal > 0 ? "+" : ""}${(pctVal * 100).toFixed(2)}%)`
      : "";
    pct.className = "pf-pnl-pct " + (up ? "up" : down ? "down" : "flat");

    // 累计盈利：全部历史平仓净额，跨日累加、永不清零。
    const cum = $("pf-pnl-cum");
    const cumVal = $("pf-pnl-cum-val");
    const cumInfo = $("pf-pnl-cum-info");
    if (cum && cumVal) {
      if (isNum(pnl.cumulative_net)) {
        cum.hidden = false;
        cumVal.textContent = (pnl.cumulative_net > 0 ? "+" : "") + money(pnl.cumulative_net);
        cumVal.className = "pf-pnl-cum-val "
          + (pnl.cumulative_net > 0 ? "up" : pnl.cumulative_net < 0 ? "down" : "flat");
        cumInfo.textContent = pnl.cumulative_trades ? `${pnl.cumulative_trades} 笔` : "";
      } else {
        cum.hidden = true;
      }
    }

    // 把构成摊开：已实现 / 浮动 / 手续费 / 划转。
    // 只给一个总数，用户没法判断"赚的是交易还是刚划进来的钱"。
    const live = $("pf-pnl-live");
    if (live) {
      live.classList.remove("stale");
      live.title = `更新于 ${Math.round((Date.now() - state.pnlAt) / 1000)} 秒前`;
    }

    const bits = [];
    if (isNum(pnl.realized)) bits.push(`已实现 ${signed(pnl.realized)}`);
    if (isNum(pnl.unrealized) && pnl.unrealized !== 0) bits.push(`浮动 ${signed(pnl.unrealized)}`);
    if (isNum(pnl.fee) && pnl.fee > 0) bits.push(`手续费 ${money(pnl.fee)}`);
    if (isNum(pnl.transfer) && pnl.transfer !== 0) bits.push(`划转 ${signed(pnl.transfer)}(不计盈亏)`);
    if (isNum(pnl.today_trades)) bits.push(`今日 ${pnl.today_trades} 笔`);
    else if (pnl.trades) bits.push(`${pnl.trades} 笔`);
    info.textContent = bits.join(" · ");
  }

  // ---------------- 渲染：环境切换 ----------------
  // 环境判定只有一个来源：服务端算好的 runtime.env。
  // 以前这里靠 asset.net.env 推（桩 broker 不返回它，就落到"实盘"），
  // 于是顶部徽章写"模拟盘"、这个切换器高亮"实盘" —— 同一页面两种说法。
  function renderEnv(asset, rt) {
    const env = rt.env === "live" ? "live" : rt.env === "sim" ? "sim" : "sim";
    const wrap = $("pf-env");
    wrap.dataset.env = env;
    wrap.querySelectorAll(".pf-env-btn").forEach((b) => {
      b.classList.toggle("on", b.dataset.env === env);
    });
    const thumb = $("pf-env-thumb");
    if (thumb) thumb.style.transform = env === "sim" ? "translateX(0)" : "translateX(100%)";
  }

  async function switchEnv(env) {
    const box = $("pf-env");
    if (box.dataset.env === env || box.dataset.busy === "1") return;
    if (env === "live" && !window.confirm("切到实盘账户？\n\n实盘和模拟盘是两套独立钱包，切换只换域名、不动仓位。")) {
      return;
    }
    box.dataset.busy = "1";
    box.classList.add("busy");
    try {
      await api("/api/account/env", { method: "POST", body: JSON.stringify({ env }) });
      await load(true);
    } catch (err) {
      $("pf-foot").textContent = `切换失败：${err.message}`;
    } finally {
      box.dataset.busy = "0";
      box.classList.remove("busy");
    }
  }

  // ---------------- 渲染：资产 ----------------
  function renderAsset(asset, rt) {
    // 主数字是**合约账户可用余额**——策略实际能动的就是这一笔。
    // 之前这里显示五钱包合并的"总资产"，合约 0 + 现货 3000 会显示成 3000，
    // 用户以为能开仓，结果下单被拒。合约有钱就是有钱，现货没钱就是没钱。
    const c = asset.contract || {};
    const total = isNum(c.available) ? c.available : (isNum(c.equity) ? c.equity : null);
    const el = $("pf-total");
    el.textContent = isNum(total) ? money(total) : "--.--";
    el.className = "pf-asset-value" + (isNum(total) ? (total === 0 ? " zero" : "") : " na");

    $("pf-cny").textContent = isNum(asset.cny) ? `≈ ¥${money(asset.cny)}` : "≈ ¥--";

    const meta = [];
    meta.push(`1 USDT ≈ ¥${money(asset.fx)}`);
    // 这一行以前只区分"只读 / 实盘"，模拟盘下单时会被写成"实盘" ——
    // 和顶部 badge 修的是同一个错误，只是藏在脚注里更不容易被发现。
    const isSim = rt.env === "sim";
    meta.push(
      rt.dry_run ? "只读模式（dry_run）"
        : isSim ? "自动下单（模拟盘）"
        : "自动下单（实盘）"
    );
    meta.push(SOURCE_LABEL[rt.data_source] || rt.data_source || "未知来源");
    if (asset.cached) meta.push(`缓存 ${asset.age_sec}s`);
    $("pf-meta").innerHTML = meta.map((m) => `<span>${esc(m)}</span>`).join("");

    renderPnl(asset.pnl);
    renderEnv(asset, rt);

    $("pf-updated").textContent = asset.cached
      ? `更新于 ${asset.age_sec}s 前`
      : "刚刚更新";

    const warn = $("pf-warn");
    if (asset.warn) {
      warn.hidden = false;
      warn.className = "pf-warn" + (asset.ok ? "" : " err");
      $("pf-warn-title").textContent = asset.warn;
      $("pf-warn-hint").textContent = asset.hint || "";
    } else {
      warn.hidden = true;
    }

    // 各钱包独立显示，绝不合并。合约/现货/资金各自是独立的口袋，
    // 只有合约可用余额能直接开仓，合并成一个数会让用户误判。
    const wallets = asset.wallets || [];
    const accBox = $("pf-accounts");
    if (!wallets.length) {
      accBox.hidden = true;
      accBox.innerHTML = "";
    } else {
      accBox.hidden = false;
      accBox.innerHTML =
        `<div class="pf-acc-head">
           <span>账户明细（各钱包独立，不合并）</span>
         </div>` +
        wallets
          .map((w) => {
            const rows = (w.rows || [])
              .map((r) => {
                const cls = r.label === "浮动盈亏" && isNum(r.value)
                  ? (r.value > 0 ? "up" : r.value < 0 ? "down" : "")
                  : "";
                return `<div class="pf-wallet-row">
                  <span class="pf-wallet-field">${esc(r.label)}</span>
                  <span class="pf-wallet-val ${cls}">${isNum(r.value) ? (r.label === "浮动盈亏" ? signed(r.value) : money(r.value)) : "--"}</span>
                </div>`;
              })
              .join("");
            return `<div class="pf-wallet">
              <div class="pf-wallet-head">
                <span class="pf-wallet-name">${esc(w.name)}</span>
                ${w.note ? `<span class="pf-wallet-note">${esc(w.note)}</span>` : ""}
              </div>
              ${rows || '<div class="pf-wallet-row muted"><span class="pf-wallet-val">无数据</span></div>'}
            </div>`;
          })
          .join("");
    }

    const parts = asset.parts || [];
    const box = $("pf-parts");
    if (!parts.length) {
      box.innerHTML = `<div class="pf-part"><span class="pf-part-label">明细</span>
        <span class="pf-part-value na">--</span>
        <span class="pf-part-hint">接口没有返回可拆解的字段</span></div>`;
    } else {
      box.innerHTML = parts
        .map((p) => {
          let cls = "";
          if (p.key === "unrealized" && isNum(p.value)) {
            cls = p.value > 0 ? "up" : p.value < 0 ? "down" : "";
          }
          const txt = p.key === "unrealized" ? signed(p.value) : money(p.value);
          return `<div class="pf-part">
            <span class="pf-part-label">${esc(p.label)}</span>
            <span class="pf-part-value ${cls}">${esc(txt)}</span>
            <span class="pf-part-hint" title="${esc(p.hint)}">${esc(p.hint || "")}</span>
          </div>`;
        })
        .join("");
    }
    box.classList.toggle("collapsed", state.collapsed);
    $("pf-caret").classList.toggle("collapsed", state.collapsed);

    // 原始字段
    const rawBlock = $("pf-raw-block");
    const showRaw = rt.show_raw && asset.raw && Object.keys(asset.raw).length > 0;
    rawBlock.hidden = !showRaw;
    if (showRaw) $("pf-raw").textContent = JSON.stringify(asset.raw, null, 2);
  }

  // ---------------- 渲染：交易所 ----------------
  const SOURCE_LABEL = {
    live: "真实交易所数据",
    paper: "本地仿真（签名真实、余额是桩）",
    demo: "演示数据（全是造的）",
  };

  function renderVenues(venues) {
    $("pf-venues").innerHTML = venues
      .map((v) => {
        // 状态点统一用下方 AI/QQ/利润锁定同款 .pf-strat-dot 小圆点。
        const dotCls = v.state === "live" ? "on" : v.state === "error" ? "warn" : "off";
        const bal = isNum(v.balance) ? `<span class="pf-venue-bal">${money(v.balance)}</span>` : "";
        let chip = "";
        const act = v.action || (v.state === "live" ? "view" : v.state === "error" ? "diag" : "link");
        if (act === "view") {
          chip = `<button class="pf-chip" data-venue="${esc(v.venue || v.id)}" data-act="open">查看</button>`;
        } else if (act === "diag") {
          chip = `<button class="pf-chip danger" data-venue="${esc(v.venue || v.id)}" data-act="diag">诊断</button>`;
        } else if (act === "link") {
          chip = `<button class="pf-chip primary" data-venue="${esc(v.venue || v.id)}" data-act="link">接入</button>`;
        } else if (act === "config") {
          chip = `<button class="pf-chip primary" data-venue="${esc(v.venue || v.id)}" data-act="config">配置</button>`;
        }
        return `<li class="pf-venue">
          <span class="pf-strat-dot ${dotCls}"></span>
          <div class="pf-venue-main">
            <div class="pf-venue-name">
              ${esc(v.name)}
              ${v.tag ? `<span class="pf-venue-tag">${esc(v.tag)}</span>` : ""}
              ${v.key ? `<span class="pf-venue-tag">${esc(v.key)}</span>` : ""}
            </div>
            <div class="pf-venue-note" title="${esc(v.note)}">${esc(v.note || "")}</div>
          </div>
          ${bal}
          ${chip}
        </li>`;
      })
      .join("");

    $("pf-venues").querySelectorAll("button[data-act]").forEach((btn) => {
      btn.addEventListener("click", () => venueAction(btn.dataset.venue, btn.dataset.act));
    });
  }

  function venueAction(id, act) {
    if (act === "open") {
      location.href = "/";
      return;
    }
    if (act === "diag" || act === "link" || act === "config") {
      // 每张交易所卡片只打开自己的凭据表单，Gate 不能复用 WEEX 的 EX_API_*。
      openExchangeModal(id);
      return;
    }
    openExchangeModal(id);
  }

  // ---------------- 渲染：策略 ----------------
  function hhmm(ts) {
    const d = new Date(ts * 1000);
    return `${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}`;
  }

  // 引擎级告警：熔断/停用会静默停掉所有开仓。
  // 这是「启动了策略但看不到交易」最常见的原因，必须单独、显眼地说出来。
  function renderRunWarn(rt) {
    const box = $("pf-run-warn");
    const b = rt.breaker || {};
    let title = "";
    let hint = "";
    if (b.tripped) {
      title = "策略已熔断，停止开新仓";
      hint = `${b.reason || "触发日回撤上限"}。止损仍在交易所侧生效。复位：POST /api/command {"cmd":"reset_breaker"}`;
    } else if (rt.strategy_enabled === false) {
      title = "策略总开关已关闭";
      hint = "槽位不会评估信号。在控制台里打开「策略」总开关。";
    }
    box.hidden = !title;
    if (title) {
      $("pf-run-warn-title").textContent = title;
      $("pf-run-warn-hint").textContent = hint;
    }
  }

  function renderStrategies(s, rt) {
    renderRunWarn(rt || {});
    const box = $("pf-strats");
    const slots = s.slots || [];
    $("pf-strat-count").textContent = `${s.running} / ${s.total} 运行中`;

    if (!slots.length) {
      box.innerHTML = `<div class="pf-empty"><div class="pf-play">▶</div><span>没有配置槽位</span></div>`;
      return;
    }

    box.innerHTML = slots
      .map((x) => {
        const on = x.running;
        const dot = !x.enabled ? "off" : on ? "on" : "warn";
        const label = !x.enabled ? "已停用" : on ? "运行中" : "已暂停";
        const sub = [
          x.symbol,
          x.timeframe,
          isNum(x.risk_pct) && x.risk_pct ? `风险 ${(x.risk_pct * 100).toFixed(1)}%` : "",
        ]
          .filter(Boolean)
          .join(" · ");

        // 第二行：「什么时候才可能出信号」。
        // 15m 策略刚启动时没交易是正常的，不给这个数，用户只会以为坏了。
        const st = x.stats || {};
        const bits = [];
        if (st.last_eval_at) {
          const age = Math.max(0, Math.round(Date.now() / 1000 - st.last_eval_at));
          bits.push(`已评估 ${st.evals || 0} 次 · ${age <= 1 ? "刚刚" : age + " 秒前"}`);
        } else {
          bits.push("尚未评估");
        }
        if (st.next_bar_at && st.bar_sec) {
          const left = st.next_bar_at - Math.round(Date.now() / 1000);
          bits.push(left > 0
            ? `下一次 ${x.timeframe} 收线 ${hhmm(st.next_bar_at)}（${Math.ceil(left / 60)} 分后）`
            : `已过 ${x.timeframe} 收线时间`);
        }
        if (x.position) {
          const q = x.position;
          bits.push(`持仓 ${q.side === "long" ? "多" : "空"} ${q.qty} · 浮盈 ${signed(q.unrealized)}`);
        }
        if (st.entries) bits.push(`开仓 ${st.entries} 次`);
        if (st.rejects) bits.push(`跳过 ${st.rejects} 次`);
        if (!x.position && st.last_reason) bits.push(st.last_reason);
        const tell = bits.join(" · ");
        return `<div class="pf-strat">
          <span class="pf-strat-dot ${dot}"></span>
          <div class="pf-strat-main">
            <div class="pf-strat-name">${esc(x.strategy)} <span class="pf-venue-tag">${esc(x.id)}</span></div>
            <div class="pf-strat-sub" title="${esc(sub)}">${esc(sub)}</div>
            <div class="pf-strat-tell" title="${esc(tell)}">${esc(tell)}</div>
          </div>
          <span class="pf-strat-state ${on ? "on" : ""}">${label}</span>
        </div>`;
      })
      .join("");
  }

  // ---------------- 主流程 ----------------
  // ---------------- 今日盈亏：独立高频刷新 ----------------
  // 不用 /api/profile：那个一次打 4~6 个接口，3 秒一轮就是自残。
  // /api/pnl 只读今日流水 + 复用权益缓存，代价小得多。
  async function refreshPnl() {
    try {
      const p = await api("/api/pnl");
      state.pnlAt = Date.now();
      renderPnl(p);
      state.pnlFails = 0;
    } catch (err) {
      // 偶发失败不要把数字抹掉 —— 抹掉比显示旧值更让人以为"策略停了"
      state.pnlFails = (state.pnlFails || 0) + 1;
      const live = $("pf-pnl-live");
      if (live && state.pnlFails >= 2) {
        live.classList.add("stale");
        live.title = `刷新失败：${err.message}`;
      }
    }
  }

  async function load(manual = false) {
    const btn = $("pf-refresh");
    if (manual) btn.classList.add("spin");
    try {
      const data = await api("/api/profile");
      state.data = data;
      renderUser(data.user || {});
      state.pnlAt = Date.now();
      renderAsset(data.asset || {}, data.runtime || {});
      renderVenues(data.venues || []);
      renderStrategies(data.strategies || {}, data.runtime || {});

      const rt = data.runtime || {};
      $("pf-foot").textContent =
        `${rt.symbol || ""} · ${rt.market || ""} · 已运行 ${dur(rt.uptime_sec)}` +
        (rt.degraded ? " · 快照降级" : "");
    } catch (err) {
      $("pf-foot").textContent = `加载失败：${err.message}`;
      const t = $("pf-total");
      t.textContent = "--.--";
      t.className = "pf-asset-value na";
      $("pf-cny").textContent = "≈ ¥--";
    } finally {
      btn.classList.remove("spin");
    }
  }

  // 折叠总资产明细（截图里那个 ^ 是可以点的）。
  // 只绑 label：caret 在 label 里，两个都绑会冒泡触发两次，等于没切换。
  document.querySelector(".pf-asset-label").addEventListener("click", () => {
    state.collapsed = !state.collapsed;
    $("pf-parts").classList.toggle("collapsed", state.collapsed);
    $("pf-caret").classList.toggle("collapsed", state.collapsed);
  });

  $("pf-refresh").addEventListener("click", () => load(true));

  $("pf-env").addEventListener("click", (e) => {
    const btn = e.target.closest(".pf-env-btn");
    if (btn) switchEnv(btn.dataset.env);
  });

  load();
  state.timer = setInterval(() => {
    if (document.hidden) return;
    load();
  }, 12000);

  // 盈亏单独 3 秒一轮（资产 12 秒）。两个节奏是故意的：
  // 总资产变动慢，盈亏是用户盯着看的那个数。
  state.pnlTimer = setInterval(() => {
    if (document.hidden) return;
    refreshPnl();
  }, 3000);

  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) { load(); refreshPnl(); }
  });

  // ==========================================================================
  // 配置弹窗（交易所接入 / AI 大模型接入）
  // ==========================================================================

  // 通用：打开/关闭。用 hidden 属性而不是 display:none，
  // 因为 CSS 里 .pf-modal[hidden]{display:none} 已经处理了优先级。
  function openModal(id) {
    const el = $(id);
    if (!el) return;
    el.hidden = false;
    document.body.style.overflow = "hidden";
    // 焦点给第一个输入框，移动端弹出键盘，省一次点击
    const first = el.querySelector("input:not([type=hidden]), select");
    if (first) setTimeout(() => first.focus(), 60);
  }

  function closeModal(id) {
    const el = $(id);
    if (!el) return;
    el.hidden = true;
    document.body.style.overflow = "";
    hideAllSecretReveals();
  }

  function closeAllModals() {
    document.querySelectorAll(".pf-modal").forEach((m) => { m.hidden = true; });
    document.body.style.overflow = "";
    hideAllSecretReveals();
  }

  // 点遮罩关闭 + Esc 关闭。点卡片内部不能关（那是正常操作）。
  document.querySelectorAll(".pf-modal").forEach((modal) => {
    modal.addEventListener("click", (ev) => {
      if (ev.target === modal) closeModal(modal.id);
    });
  });
  document.querySelectorAll("[data-close]").forEach((btn) => {
    btn.addEventListener("click", () => closeModal(btn.dataset.close));
  });
  document.addEventListener("keydown", (ev) => {
    if (ev.key === "Escape") closeAllModals();
  });

  // 状态条：一处控制样式和显隐，避免每个地方各写一遍 className 拼错
  function note(id, kind, text) {
    const el = $(id);
    if (!el) return;
    if (!text) { el.hidden = true; return; }
    el.hidden = false;
    el.className = "pf-note " + (kind || "busy");
    el.textContent = text;
  }

  // --------------------------------------------------------------------------
  // 密钥字段：小眼睛（看/隐藏）+ 复制
  // --------------------------------------------------------------------------
  // 不复用输入框承载"已保存的明文"：输入框是保存逻辑的采集源，
  // 把打码值或原值塞进去都会被下一次保存误提交。这里只读接口按需取原值，
  // 显示在输入框下方的只读面板里；输入框永远只放用户新输入的内容。
  async function copyText(value) {
    const text = String(value || "");
    if (!text) throw new Error("没有可复制的内容");
    if (navigator.clipboard && window.isSecureContext) {
      try {
        await navigator.clipboard.writeText(text);
        return;
      } catch (err) {
        // 权限被拒或非安全上下文时，继续走 textarea 兜底。
      }
    }
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.setAttribute("readonly", "");
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.select();
    let ok = false;
    try {
      ok = document.execCommand("copy");
    } finally {
      document.body.removeChild(ta);
    }
    if (!ok) throw new Error("复制失败，请手动选择");
  }

  function revealSecret(kind, field, venue) {
    let url = "/api/secrets/reveal?kind=" + encodeURIComponent(kind) +
      "&field=" + encodeURIComponent(field);
    if (venue) url += "&venue=" + encodeURIComponent(venue);
    return api(url).then((r) => {
      if (!r || typeof r.value !== "string" || !r.value) {
        throw new Error((r && r.error) || "服务端没有返回密钥");
      }
      return r.value;
    });
  }

  function exchangeField(name) {
    const d = exState.data;
    return ((d && d.fields) || []).find((f) => f.name === name) || null;
  }

  const SECRET_EYE_SVG = '<svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M1.5 12S5.5 5 12 5s10.5 7 10.5 7-4 7-10.5 7S1.5 12 1.5 12Z"/><circle cx="12" cy="12" r="3.2"/></svg>';

  const secretSpecs = {
    "pf-ex-key": {
      inputId: "pf-ex-key", noteId: "pf-ex-note", kind: "exchange", field: "api_key",
      saved: () => !!(exchangeField("api_key") || {}).set,
      reveal: () => revealSecret("exchange", "api_key", exState.venue),
    },
    "pf-ex-secret": {
      inputId: "pf-ex-secret", noteId: "pf-ex-note", kind: "exchange", field: "api_secret",
      saved: () => !!(exchangeField("api_secret") || {}).set,
      reveal: () => revealSecret("exchange", "api_secret", exState.venue),
    },
    "pf-ex-pass": {
      inputId: "pf-ex-pass", noteId: "pf-ex-note", kind: "exchange", field: "passphrase",
      saved: () => !!(exchangeField("passphrase") || {}).set,
      reveal: () => revealSecret("exchange", "passphrase", exState.venue),
    },
    "pf-ai-key": {
      inputId: "pf-ai-key", noteId: "pf-ai-note", kind: "ai", field: "api_key",
      saved: () => !!(aiState.data && aiState.data.key_set),
      reveal: () => revealSecret("ai", "api_key"),
    },
    "pf-qq-secret": {
      inputId: "pf-qq-secret", noteId: "pf-qq-note", kind: "qq", field: "app_secret",
      saved: () => !!(qqState.data && qqState.data.secret_set),
      reveal: () => revealSecret("qq", "app_secret"),
    },
    "pf-token-input": {
      inputId: "pf-token-input", noteId: "pf-token-note", kind: "token", field: "agent_token",
      saved: () => !!token(),
      reveal: () => Promise.resolve(token()),
    },
  };

  function updateSecretEye(input) {
    const spec = input && input.__secretSpec;
    const btn = input && input.__secretEye;
    if (!spec || !btn) return;
    const showing = input.type !== "password" || !!input.__revealValue;
    btn.setAttribute("aria-pressed", showing ? "true" : "false");
    btn.title = showing ? "隐藏" : "显示";
    btn.setAttribute("aria-label", btn.title);
  }

  function showSecretPanel(input, value) {
    const panel = input && input.__secretPanel;
    if (!panel) return;
    const code = panel.querySelector("code");
    if (code) code.textContent = value;
    panel.hidden = false;
    input.__revealValue = value;
    updateSecretEye(input);
  }

  function hideSecretPanel(input) {
    if (!input) return;
    const panel = input.__secretPanel;
    if (panel) {
      panel.hidden = true;
      const code = panel.querySelector("code");
      if (code) code.textContent = "";
    }
    input.__revealValue = "";
    const base = input.dataset.secretBaseType || "password";
    input.type = base;
    updateSecretEye(input);
  }

  function resetSecretField(id) {
    const input = $(id);
    if (input) hideSecretPanel(input);
  }

  function hideAllSecretReveals() {
    Object.keys(secretSpecs).forEach(resetSecretField);
    const tokenInput = $("pf-token-input");
    if (tokenInput) tokenInput.value = "";
  }

  function setSecretToolsVisible(id, visible) {
    const input = $(id);
    if (!input) return;
    if (input.__secretTools) input.__secretTools.hidden = !visible;
    if (!visible) {
      if (input.__secretPanel) input.__secretPanel.hidden = true;
      input.__revealValue = "";
      updateSecretEye(input);
    }
  }

  async function toggleSecret(input) {
    const spec = input && input.__secretSpec;
    if (!spec) return;
    const typed = (input.value || "").trim();
    if (typed) {
      input.type = input.type === "password" ? "text" : "password";
      updateSecretEye(input);
      return;
    }
    if (input.__revealValue) {
      hideSecretPanel(input);
      return;
    }
    if (!spec.saved()) {
      note(spec.noteId, "warn", "没有已保存的密钥可查看。");
      return;
    }
    const btn = input.__secretEye;
    if (btn) btn.disabled = true;
    try {
      const value = await spec.reveal();
      showSecretPanel(input, value);
    } catch (err) {
      note(spec.noteId, "err", "读取完整密钥失败：" + err.message);
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  async function copySecret(input, btn) {
    const spec = input && input.__secretSpec;
    if (!spec) return;
    const typed = (input.value || "").trim();
    try {
      let value = typed;
      if (!value) {
        if (input.__revealValue) value = input.__revealValue;
        else if (spec.saved()) value = await spec.reveal();
      }
      if (!value) throw new Error("没有已保存的密钥");
      await copyText(value);
      if (btn) {
        btn.textContent = "已复制";
        btn.classList.add("copied");
        setTimeout(() => {
          btn.textContent = "复制";
          btn.classList.remove("copied");
        }, 1200);
      }
    } catch (err) {
      note(spec.noteId, "err", "复制密钥失败：" + err.message);
    }
  }

  function initSecretTools() {
    Object.keys(secretSpecs).forEach((id) => {
      const input = $(id);
      if (!input || input.dataset.secretTools === "1") return;
      input.dataset.secretTools = "1";
      input.dataset.secretBaseType = input.type;
      input.__secretSpec = secretSpecs[id];

      const wrap = document.createElement("div");
      wrap.className = "pf-secret-wrap";
      input.parentNode.insertBefore(wrap, input);
      wrap.appendChild(input);

      const tools = document.createElement("div");
      tools.className = "pf-secret-tools";
      tools.innerHTML =
        '<button type="button" class="pf-secret-eye" aria-pressed="false" title="显示" aria-label="显示">' +
        SECRET_EYE_SVG + '</button>' +
        '<button type="button" class="pf-secret-copy" title="复制密钥">复制</button>';
      wrap.appendChild(tools);

      const panel = document.createElement("div");
      panel.className = "pf-secret-reveal";
      panel.hidden = true;
      panel.innerHTML = "<code></code>";
      wrap.insertAdjacentElement("afterend", panel);

      const eyeBtn = tools.querySelector(".pf-secret-eye");
      const copyBtn = tools.querySelector(".pf-secret-copy");
      input.__secretTools = tools;
      input.__secretEye = eyeBtn;
      input.__secretPanel = panel;
      input.__revealValue = "";
      eyeBtn.addEventListener("click", () => toggleSecret(input));
      copyBtn.addEventListener("click", () => copySecret(input, copyBtn));
      input.addEventListener("input", () => {
        if (input.__revealValue) hideSecretPanel(input);
      });
      updateSecretEye(input);
    });
  }

  // --------------------------------------------------------------------------
  // 交易所接入
  // --------------------------------------------------------------------------
  const exState = { data: null, busy: false, venue: "weex", sandbox: true };

  async function loadExchangeCreds(venue = exState.venue) {
    try {
      exState.data = await api("/api/account/credentials?venue=" + encodeURIComponent(venue));
      renderExchangeModal();
    } catch (err) {
      note("pf-ex-note", "err", "读取凭据状态失败：" + err.message);
    }
  }

  function renderExchangeEnv() {
    const d = exState.data || {};
    const isLive = !exState.sandbox;
    Array.prototype.forEach.call(
      $("pf-ex-env").querySelectorAll(".pf-seg-btn"),
      (b) => {
        const on = b.getAttribute("data-env") === (isLive ? "live" : "sim");
        b.classList.toggle("on", on);
        b.setAttribute("aria-pressed", on ? "true" : "false");
      }
    );
    $("pf-ex-env-name").textContent = `${d.id === "gate" ? "Gate " : ""}${isLive ? "实盘账户" : exState.venue === "gate" ? "测试网账户" : "模拟盘账户"}`;
    const simBtn = $("pf-ex-env").querySelector('[data-env="sim"]');
    if (simBtn) simBtn.textContent = d.id === "gate" ? "测试网" : "模拟";
    $("pf-ex-env-hint").textContent = d.id === "gate"
      ? (isLive
        ? "官方实盘端点 api.gateio.ws/api/v4"
        : "官方测试网端点 api-testnet.gateapi.io/api/v4")
      : (isLive
        ? "真实资金。切换到实盘只换域名，密钥与仓位不动"
        : "仿真账户，不花真钱。同一个 Key 两套域名都能签");
  }

  function renderExchangeModal() {
    const d = exState.data;
    if (!d) return;
    const fields = {};
    (d.fields || []).forEach((f) => { fields[f.name] = f; });

    exState.venue = d.id || exState.venue;
    $("pf-ex-venue").value = exState.venue;
    $("pf-ex-title").textContent = `${d.label || (d.id || "").toUpperCase()} API 接入`;
    $("pf-ex-venue-hint").textContent = d.active
      ? "当前交易交易所；保存后会热重建当前连接"
      : "独立保存并测试，不改变当前交易交易所及其 API Key";

    // WEEX 显示模拟盘/实盘，Gate 显示测试网/实盘。非当前交易交易所的切换
    // 只影响本次测试，不会调用当前引擎的账户切换接口。
    $("pf-ex-env-row").hidden = false;
    exState.sandbox = d.id === "weex" ? ((d.env || "sim") === "sim") : Boolean(d.sandbox);

    const isWeex = d.id === "weex";
    $("pf-ex-pass-opt").textContent = isWeex ? "（必填）" : "（选填）";
    $("pf-ex-pass-hint").textContent = isWeex
      ? "WEEX 必填，且只支持字母数字"
      : "Gate 通常不需要 Passphrase，可留空";
    $("pf-ex-pass").placeholder = isWeex
      ? "请输入密码短语（Passphrase）"
      : "Gate 无需填写，可留空";

    // 三个字段的"已保存"提示：各字段下面单独一行，跟截图里那种
    // 「输入框 + 辅助文字」的纵向节奏一致
    ["api_key", "api_secret", "passphrase"].forEach((name) => {
      const f = fields[name];
      const box = $("pf-ex-" + (name === "api_key" ? "key" : name === "api_secret" ? "secret" : "pass") + "-state");
      if (!box) return;
      if (!f || !f.set) {
        box.hidden = true;
        box.innerHTML = "";
        return;
      }
      const from = f.source === "env" ? "进程已载入" : f.source === "file" ? "仅在 .env" : "";
      box.hidden = false;
      box.innerHTML = `已保存 <code>${esc(f.masked || "")}</code>
        <span>${f.length} 位${from ? " · " + from : ""}</span>`;
    });

    renderExchangeEnv();
    $("pf-ex-help").href = d.help_url || exHelpUrl(d.id);
  }

  function exHelpUrl(id) {
    const k = String(id || "").toLowerCase();
    if (k === "gate") return "https://www.gateport.business/docs/developers/apiv4/zh_CN/";
    return "https://weex.com/";
  }

  function clearExchangeInputs() {
    ["pf-ex-key", "pf-ex-secret", "pf-ex-pass"].forEach((id) => { $(id).value = ""; });
  }

  async function openExchangeModal(venue) {
    const target = String(venue || (state.data && state.data.runtime && state.data.runtime.exchange) || "weex");
    exState.venue = target === "gate" ? "gate" : "weex";
    $("pf-ex-venue").value = exState.venue;
    clearExchangeInputs();
    note("pf-ex-note", "", "");
    // 先弹窗，再拉状态。接口慢的时候用户已经能开始填，
    // 不会出现「点了没反应，要等半天才出来」。
    openModal("pf-ex-modal");
    await loadExchangeCreds(exState.venue);
  }

  // 只提交用户真的动过的字段。打码值 / 空值都不提交 ——
  // 后端也做了同样的过滤，双保险：任何一层漏了都不会把已保存的 key 覆盖成空。
  function collectExchangePayload() {
    const body = { venue: exState.venue, sandbox: exState.sandbox };
    [["api_key", "pf-ex-key"], ["api_secret", "pf-ex-secret"], ["passphrase", "pf-ex-pass"]]
      .forEach(([name, id]) => {
        const v = ($(id).value || "").trim();
        if (v && v.indexOf("*") < 0 && v.indexOf("…") < 0) body[name] = v;
      });
    return body;
  }

  async function saveExchange() {
    if (exState.busy) return;
    const body = collectExchangePayload();
    if (!Object.keys(body).length) {
      note("pf-ex-note", "err", "没有填写任何新内容。三个框都空着时不会改动已保存的密钥。");
      return;
    }
    exState.busy = true;
    const btn = $("pf-ex-save");
    btn.disabled = true;
    btn.textContent = "保存中…";
    note("pf-ex-note", "busy", "正在写入并重建连接…");
    try {
      const r = await api("/api/account/credentials", {
        method: "POST", body: JSON.stringify(body),
      });
      note("pf-ex-note", "ok", r.message || "已保存");
      // 清空输入框：保留明文在页面上没有任何好处，反而会被截屏带出去
      ["pf-ex-key", "pf-ex-secret", "pf-ex-pass"].forEach((id) => { $(id).value = ""; });
      exState.data = r.credentials || exState.data;
      renderExchangeModal();
      await load(true);
      if (r.rebuilt) {
        setTimeout(() => closeModal("pf-ex-modal"), 900);
      }
    } catch (err) {
      note("pf-ex-note", "err", err.message);
    } finally {
      exState.busy = false;
      btn.disabled = false;
      btn.textContent = "保存并应用";
    }
  }

  async function testExchange() {
    const btn = $("pf-ex-test");
    if (btn.disabled) return;
    btn.disabled = true;
    const old = btn.textContent;
    btn.textContent = "测试中…";
    note("pf-ex-note", "busy", "正在用当前填写的密钥请求账户信息…");
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 12000);
    try {
      // 直接测试表单里刚填的值，不要求先保存；后端用临时凭据构造测试 broker。
      const r = await api("/api/account/test", {
        method: "POST",
        body: JSON.stringify(collectExchangePayload()),
        signal: controller.signal,
      });
      if (r.ok) {
        const eq = isNum(r.equity) ? `，账户权益 ${money(r.equity)} USDT` : "";
        const venueName = exState.venue === "gate" ? "Gate" : "WEEX";
        const tail = r.active === false
          ? "密钥独立保存，不会改变当前交易账户。"
          : "点击「保存并应用」后，页面资产切换为该账户真实数据。";
        note("pf-ex-note", "ok", `${venueName} 连接正常（${r.latency_ms}ms${eq}）· ${r.env === "sim" ? "模拟盘" : "实盘"}。${tail}`);
      } else {
        note("pf-ex-note", "err", `连接失败（${r.latency_ms}ms）：${r.error}`);
      }
    } catch (err) {
      const msg = err.name === "AbortError"
        ? "测试超时（12 秒）。请检查网络、代理或 API 域名连通性。"
        : "测试失败：" + err.message;
      note("pf-ex-note", "err", msg);
    } finally {
      clearTimeout(timer);
      btn.disabled = false;
      btn.textContent = old;
    }
  }

  async function clearExchange() {
    if (!window.confirm("清除已保存的交易所密钥？\n\n清除后无法下单，已有持仓的止损仍挂在交易所侧。")) return;
    exState.busy = true;
    note("pf-ex-note", "busy", "正在清除…");
    try {
      const r = await api("/api/account/credentials", {
        method: "POST",
        body: JSON.stringify({ venue: exState.venue, api_key: "", api_secret: "", passphrase: "" }),
      });
      note("pf-ex-note", "ok", r.message || "已清除");
      exState.data = r.credentials || exState.data;
      renderExchangeModal();
      await load(true);
    } catch (err) {
      note("pf-ex-note", "err", err.message);
    } finally {
      exState.busy = false;
    }
  }

  $("pf-ex-open").addEventListener("click", () => openExchangeModal());
  $("pf-ex-venue").addEventListener("change", () => openExchangeModal($("pf-ex-venue").value));
  $("pf-ex-save").addEventListener("click", saveExchange);
  $("pf-ex-test").addEventListener("click", testExchange);
  $("pf-ex-clear").addEventListener("click", clearExchange);
  // 分段控件：每个按钮只负责"我要切到哪个"，不再自己算 next。
  // 之前用 restoredEnv === "sim" ? "live" : "sim" 的写法，
  // 点击"实盘"时如果当前已经是实盘，会来回抖一下。
  $("pf-ex-env").addEventListener("click", async (ev) => {
    const btn = ev.target.closest(".pf-seg-btn");
    if (!btn) return;
    const next = btn.getAttribute("data-env") === "live" ? "live" : "sim";
    const cur = exState.sandbox ? "sim" : "live";
    if (next === cur) return;
    const currentVenue = (state.data && state.data.runtime && state.data.runtime.exchange) || "weex";
    const isActive = Boolean(exState.data && exState.data.active && exState.venue === currentVenue);
    if (next === "live" && !window.confirm(
      exState.venue === "gate"
        ? "切换到 Gate 实盘端点？\n\n将使用 api.gateio.ws/api/v4；只是测试时不会改变当前交易连接。"
        : "切换到实盘账户？\n\n实盘和模拟盘是两套独立钱包，切换只换域名、不动仓位。"
    )) {
      return;
    }
    if (!isActive) {
      // 非当前交易交易所只切换本次测试端点，绝不能调用 /api/account/env
      // 把当前 WEEX 引擎切到 Gate 或反之。
      exState.sandbox = next === "sim";
      renderExchangeEnv();
      note("pf-ex-note", "busy", `${exState.venue === "gate" ? "Gate" : "WEEX"} 本次测试将使用${next === "sim" ? (exState.venue === "gate" ? "测试网" : "模拟盘") : "实盘"}端点，当前交易账户不变。`);
      return;
    }
    try {
      await api("/api/account/env", { method: "POST", body: JSON.stringify({ env: next }) });
      await loadExchangeCreds();
      await load(true);
    } catch (err) {
      note("pf-ex-note", "err", "切换失败：" + err.message);
    }
  });

  // --------------------------------------------------------------------------
  // AI 大模型接入
  // --------------------------------------------------------------------------
  const aiState = { data: null, busy: false };

  async function loadAIConfig() {
    try {
      aiState.data = await api("/api/ai/config");
      renderAIModal();
      renderAISummary(aiState.data);
    } catch (err) {
      note("pf-ai-note", "err", "读取配置失败：" + err.message);
    }
  }

  // ---- AlphaMaster AI 分析：复用当前 AI 配置，调 AlphaMaster 点评训练 ----
  async function runAmAnalyze() {
    const box = $("pf-am-summary");
    const btn = $("pf-am-analyze");
    if (!box || !btn) return;
    btn.disabled = true;
    btn.textContent = "分析中…";
    box.innerHTML = '<div class="pf-empty">正在让 AI 分析 AlphaMaster 训练情况，请稍候…</div>';
    try {
      const amHost = location.hostname || "192.168.1.101";
      const r = await fetch("/api/am/analyze", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          am_url: "http://" + amHost + ":8765",
          symbol: ($("pf-am-symbol") && $("pf-am-symbol").value || "").trim() || "",
        }),
      });
      const d = await r.json();
      if (!d.ok) {
        box.innerHTML = `<div class="pf-empty" style="color:#d93026">分析失败：${esc(d.error || "未知错误")}</div>`;
      } else {
        const txt = esc(d.text || "（无内容）").replace(/\n/g, "<br>");
        box.innerHTML = `<div class="am-ai-result" style="font-size:13px;line-height:1.7;white-space:normal">${txt}</div>`;
      }
    } catch (err) {
      box.innerHTML = `<div class="pf-empty" style="color:#d93026">请求失败：${esc(err.message)}</div>`;
    } finally {
      btn.disabled = false;
      btn.textContent = "分析当前训练";
    }
  }

  function renderAIModal() {
    const d = aiState.data;
    if (!d) return;

    const sel = $("pf-ai-provider");
    sel.innerHTML = (d.providers || [])
      .map((p) => `<option value="${esc(p.id)}"${p.id === d.provider ? " selected" : ""}>${esc(p.label)}</option>`)
      .join("");

    $("pf-ai-enabled").setAttribute("aria-checked", d.enabled ? "true" : "false");

    // 端点/模型：用户存过自定义值就填自定义值，否则用服务商默认（占位提示）
    const cur = (d.providers || []).find((p) => p.id === d.provider) || {};
    $("pf-ai-base").value = d.base_url && d.base_url !== cur.base_url ? d.base_url : "";
    $("pf-ai-base").placeholder = cur.base_url || "https://.../v1";
    $("pf-ai-model").value = d.model && d.model !== cur.model ? d.model : "";
    $("pf-ai-model").placeholder = cur.model || "模型名";
    $("pf-ai-model-hint").textContent = cur.model
      ? `留空则用默认模型 ${cur.model}`
      : "留空则用该服务商的默认模型";

    // 模型候选：换服务商时 datalist 跟着换
    $("pf-ai-models").innerHTML = (cur.models || [])
      .map((m) => `<option value="${esc(m)}"></option>`)
      .join("");

    $("pf-ai-timeout").value = d.timeout_sec || 30;
    $("pf-ai-tokens").value = d.max_tokens || 1200;

    // 快慢分级模型 + 本地推理节点（收口自 evotrader-v2，此处为唯一入口）
    $("pf-ai-fast").value = d.fast_model || "";
    $("pf-ai-reasoning").value = d.reasoning_model || "";
    $("pf-ai-local-base").value = d.local_base_url || "";
    $("pf-ai-local-model").value = d.local_model || "";
    const cs = d.circuit || null;
    if (cs && cs.state && cs.state !== "closed") {
      $("pf-ai-local-base").placeholder = `本地节点熔断中（${cs.state}）`;
    }

    const box = $("pf-ai-key-state");
    if (d.key_set) {
      box.hidden = false;
      const from = (d.key_status || {}).source;
      const fromTxt = from === "env" ? "进程已载入" : from === "file" ? "仅在 .env" : "";
      box.innerHTML = `已保存 <code>${esc(d.key_masked || "")}</code>
        <span>${(d.key_status || {}).length || 0} 位${fromTxt ? " · " + fromTxt : ""}</span>`;
    } else {
      box.hidden = true;
      box.innerHTML = "";
    }

    const help = cur.key_url || "";
    $("pf-ai-help").href = help || "#";
    $("pf-ai-help").style.display = help ? "" : "none";
  }

  function renderAISummary(d) {
    const box = $("pf-ai-summary");
    if (!d) {
      box.innerHTML = `<div class="pf-empty">读取失败</div>`;
      return;
    }
    const dot = d.enabled && d.key_set ? "on" : d.enabled ? "warn" : "off";
    const state = d.enabled && d.key_set ? "已启用" : d.enabled ? "缺 API Key" : "未启用";
    const sub = d.enabled
      ? `${d.label} · ${d.model || "默认模型"}`
      : "开启后策略打分可让模型复核一次，只出意见、不改分数";
    box.innerHTML = `<div class="pf-strat">
      <span class="pf-strat-dot ${dot}"></span>
      <div class="pf-strat-main">
        <div class="pf-strat-name">${esc(d.label || "AI")}
          <span class="pf-venue-tag">${esc(d.model || "默认")}</span>
        </div>
        <div class="pf-strat-sub">${esc(sub)}</div>
      </div>
      <span class="pf-strat-state ${d.enabled ? "on" : ""}">${state}</span>
    </div>`;
  }

  async function openAIModal() {
    note("pf-ai-note", "", "");
    openModal("pf-ai-modal");
    await loadAIConfig();
  }

  function collectAIPayload(includeSwitch) {
    const body = {
      provider: $("pf-ai-provider").value,
      base_url: ($("pf-ai-base").value || "").trim(),
      model: ($("pf-ai-model").value || "").trim(),
      timeout_sec: Number($("pf-ai-timeout").value) || 30,
      max_tokens: Number($("pf-ai-tokens").value) || 1200,
      // 快慢分级 + 本地节点：进化交易侧会实时读取这几个字段
      fast_model: ($("pf-ai-fast").value || "").trim(),
      reasoning_model: ($("pf-ai-reasoning").value || "").trim(),
      local_base_url: ($("pf-ai-local-base").value || "").trim(),
      local_model: ($("pf-ai-local-model").value || "").trim(),
    };
    if (includeSwitch) {
      body.enabled = $("pf-ai-enabled").getAttribute("aria-checked") === "true";
    }
    const k = ($("pf-ai-key").value || "").trim();
    if (k && k.indexOf("*") < 0 && k.indexOf("…") < 0) body.api_key = k;
    return body;
  }

  async function saveAI() {
    if (aiState.busy) return;
    aiState.busy = true;
    const btn = $("pf-ai-save");
    btn.disabled = true;
    btn.textContent = "保存中…";
    note("pf-ai-note", "busy", "正在保存…");
    try {
      const r = await api("/api/ai/config", {
        method: "POST", body: JSON.stringify(collectAIPayload(true)),
      });
      note("pf-ai-note", "ok", r.message || "已保存");
      $("pf-ai-key").value = "";
      aiState.data = r.config || aiState.data;
      renderAIModal();
      renderAISummary(aiState.data);
      setTimeout(() => closeModal("pf-ai-modal"), 700);
    } catch (err) {
      note("pf-ai-note", "err", err.message);
    } finally {
      aiState.busy = false;
      btn.disabled = false;
      btn.textContent = "保存";
    }
  }

  async function testAI() {
    const btn = $("pf-ai-test");
    btn.disabled = true;
    const old = btn.textContent;
    btn.textContent = "测试中…";
    note("pf-ai-note", "busy", "正在发一次最小请求…");
    try {
      // 带上当前表单值：用户可能还没保存就想先试
      const r = await api("/api/ai/test", {
        method: "POST", body: JSON.stringify(collectAIPayload(false)),
      });
      if (r.ok) {
        const usage = r.usage && r.usage.total_tokens ? ` · ${r.usage.total_tokens} tokens` : "";
        note("pf-ai-note", "ok",
          `连接正常（${r.latency_ms}ms）· ${r.label || ""} ${r.model || ""}${usage}` +
          (r.reply ? ` · 模型回复「${r.reply}」` : "") +
          (r.hint ? " · " + r.hint : ""));
      } else {
        note("pf-ai-note", "err", r.error || "连接失败");
      }
    } catch (err) {
      note("pf-ai-note", "err", "测试失败：" + err.message);
    } finally {
      btn.disabled = false;
      btn.textContent = old;
    }
  }

  async function clearAIKey() {
    if (!window.confirm("清除已保存的 AI 密钥？\n\n清除后 AI 复核会降级为纯规则打分，不影响打分本身。")) return;
    aiState.busy = true;
    note("pf-ai-note", "busy", "正在清除…");
    try {
      const r = await api("/api/ai/config", {
        method: "POST", body: JSON.stringify({ clear_key: true }),
      });
      note("pf-ai-note", "ok", "密钥已清除");
      aiState.data = r.config || aiState.data;
      renderAIModal();
      renderAISummary(aiState.data);
    } catch (err) {
      note("pf-ai-note", "err", err.message);
    } finally {
      aiState.busy = false;
    }
  }

  $("pf-ai-open").addEventListener("click", openAIModal);
  if ($("pf-am-analyze")) $("pf-am-analyze").addEventListener("click", runAmAnalyze);
  $("pf-ai-save").addEventListener("click", saveAI);
  $("pf-ai-test").addEventListener("click", testAI);
  $("pf-ai-clear").addEventListener("click", clearAIKey);
  $("pf-ai-enabled").addEventListener("click", () => {
    const el = $("pf-ai-enabled");
    el.setAttribute("aria-checked", el.getAttribute("aria-checked") === "true" ? "false" : "true");
  });
  $("pf-ai-provider").addEventListener("change", () => {
    // 换服务商时清掉自定义端点/模型，让占位提示跟着换
    $("pf-ai-base").value = "";
    $("pf-ai-model").value = "";
    const d = aiState.data;
    const cur = ((d && d.providers) || []).find((p) => p.id === $("pf-ai-provider").value) || {};
    $("pf-ai-base").placeholder = cur.base_url || "https://.../v1";
    $("pf-ai-model").placeholder = cur.model || "模型名";
    $("pf-ai-model-hint").textContent = cur.model
      ? `留空则用默认模型 ${cur.model}` : "留空则用该服务商的默认模型";
    $("pf-ai-models").innerHTML = (cur.models || [])
      .map((m) => `<option value="${esc(m)}"></option>`).join("");
    const help = cur.key_url || "";
    $("pf-ai-help").href = help || "#";
    $("pf-ai-help").style.display = help ? "" : "none";
  });

  // ===================== QQ 官方机器人 =====================
  const qqState = { data: null, busy: false };

  async function loadQQConfig() {
    try {
      qqState.data = await api("/api/qq/config");
    } catch (err) {
      qqState.data = { ok: false, enabled: false, error: err.message };
    }
    renderQQModal();
    renderQQSummary(qqState.data);
  }

  function renderQQSummary(d) {
    const box = $("pf-qq-summary");
    if (!box) return;
    if (!d) { box.innerHTML = `<div class="pf-empty">读取失败</div>`; return; }
    const ready = d.enabled && d.app_id && d.secret_set;
    const dot = ready ? "on" : d.enabled ? "warn" : "off";
    const state = ready ? "已启用" : d.enabled ? "缺 App Secret" : "未启用";
    const sub = ready
      ? `App ID ${d.app_id} · 推送目标 ${(d.targets || []).length} 个`
      : "填写 App ID / Secret 后可对话控制策略并接收推送";
    box.innerHTML = `<div class="pf-strat">
      <span class="pf-strat-dot ${dot}"></span>
      <div class="pf-strat-main">
        <div class="pf-strat-name">QQ 官方机器人 <span class="pf-venue-tag">OpenAPI v2</span></div>
        <div class="pf-strat-sub">${esc(sub)}</div>
      </div>
      <span class="pf-strat-state ${ready ? "on" : ""}">${state}</span>
    </div>`;
  }

  function renderQQModal() {
    const d = qqState.data;
    if (!d || d.ok === false) return;
    $("pf-qq-enabled").setAttribute("aria-checked", d.enabled ? "true" : "false");
    $("pf-qq-appid").value = d.app_id || "";
    $("pf-qq-secret").value = "";
    $("pf-qq-secret").placeholder = d.secret_set ? `已保存 ${d.secret_masked}，留空不修改` : "请输入 App Secret";
    $("pf-qq-secret-state").hidden = !d.secret_set;
    $("pf-qq-secret-state").textContent = d.secret_set ? `已保存：${d.secret_masked}` : "";
    $("pf-qq-admins").value = d.admin_openids || "";
    $("pf-qq-targets").value = d.push_targets || "";
    $("pf-qq-alerts").value = d.push_alerts === false ? "0" : "1";
    $("pf-qq-news").value = d.push_gate_news === false ? "0" : "1";
    $("pf-qq-interval").value = d.news_interval_sec || 300;
  }

  async function openQQModal() {
    note("pf-qq-note", "", "");
    openModal("pf-qq-modal");
    await loadQQConfig();
  }

  function collectQQPayload() {
    const body = {
      enabled: $("pf-qq-enabled").getAttribute("aria-checked") === "true",
      app_id: $("pf-qq-appid").value.trim(),
      admin_openids: $("pf-qq-admins").value.trim(),
      push_targets: $("pf-qq-targets").value.trim(),
      push_alerts: $("pf-qq-alerts").value === "1",
      push_gate_news: $("pf-qq-news").value === "1",
      news_interval_sec: Number($("pf-qq-interval").value) || 300,
    };
    const secret = $("pf-qq-secret").value.trim();
    if (secret && secret.indexOf("*") < 0 && secret.indexOf("…") < 0) body.app_secret = secret;
    if (!/^\d{5,20}$/.test(body.app_id)) {
      throw new Error("App ID 应为纯数字，请从 QQ 开放平台「开发设置」复制，不要包含空格或标签。");
    }
    if (!body.app_secret && !(qqState.data && qqState.data.secret_set)) {
      throw new Error("请填写该机器人的 App Secret；它不是 App ID，保存后的星号值也不能作为密钥使用。");
    }
    return body;
  }

  async function saveQQ() {
    if (qqState.busy) return;
    qqState.busy = true;
    note("pf-qq-note", "busy", "正在保存…");
    try {
      const r = await api("/api/qq/config", { method: "POST", body: JSON.stringify(collectQQPayload()) });
      qqState.data = r.config || qqState.data;
      renderQQModal();
      renderQQSummary(qqState.data);
      note("pf-qq-note", "ok", r.message || "QQ 配置已保存；接收消息需启动 qq_service 服务");
    } catch (err) {
      note("pf-qq-note", "err", err.message);
    } finally {
      qqState.busy = false;
    }
  }

  async function testQQ() {
    if (qqState.busy) return;
    qqState.busy = true;
    const btn = $("pf-qq-test");
    btn.disabled = true;
    note("pf-qq-note", "busy", "正在连接 QQ 开放平台…");
    const ctrl = new AbortController();
    const timer = setTimeout(() => ctrl.abort(), 12000);
    try {
      const r = await api("/api/qq/test", {
        method: "POST", body: JSON.stringify(collectQQPayload()), signal: ctrl.signal,
      });
      if (r.ok) note("pf-qq-note", "ok", `${r.message}（${r.latency_ms}ms）${r.bot_name ? " · " + r.bot_name : ""}`);
      else note("pf-qq-note", "err", r.error || "连接失败");
    } catch (err) {
      note("pf-qq-note", "err", "测试失败：" + err.message);
    } finally {
      clearTimeout(timer);
      btn.disabled = false;
      qqState.busy = false;
    }
  }

  async function clearQQSecret() {
    if (!window.confirm("清除已保存的 QQ App Secret？")) return;
    qqState.busy = true;
    try {
      const r = await api("/api/qq/config", { method: "POST", body: JSON.stringify({ clear_secret: true }) });
      qqState.data = r.config || qqState.data;
      renderQQModal();
      renderQQSummary(qqState.data);
      note("pf-qq-note", "ok", "App Secret 已清除");
    } catch (err) {
      note("pf-qq-note", "err", err.message);
    } finally {
      qqState.busy = false;
    }
  }

  $("pf-qq-open").addEventListener("click", openQQModal);
  $("pf-qq-save").addEventListener("click", saveQQ);
  $("pf-qq-test").addEventListener("click", testQQ);
  $("pf-qq-clear").addEventListener("click", clearQQSecret);
  $("pf-qq-enabled").addEventListener("click", () => {
    const el = $("pf-qq-enabled");
    el.setAttribute("aria-checked", el.getAttribute("aria-checked") === "true" ? "false" : "true");
  });

  // ===================== 利润锁定 =====================
  const plState = { data: null, busy: false };

  async function loadProfitLock() {
    try {
      plState.data = await api("/api/profit-lock");
      renderPLSummary(plState.data);
    } catch (err) {
      const box = $("pf-pl-summary");
      if (box) box.innerHTML = `<div class="pf-empty">读取失败：${esc(err.message)}</div>`;
    }
  }

  function renderPLSummary(d) {
    const box = $("pf-pl-summary");
    if (!box) return;
    if (!d || d.ok === false) { box.innerHTML = `<div class="pf-empty">读取失败</div>`; return; }
    const dot = d.enabled ? (d.principal_moved ? "on" : "warn") : "off";
    const env = d.env === "sim" ? "模拟盘" : "实盘";
    const state = d.enabled ? (d.principal_moved ? "本金已锁定" : "监控中") : "未启用";
    let sub;
    if (!d.enabled) {
      sub = "赚够目标利润时锁定本金，只用盈利继续跑";
    } else if (d.principal_moved) {
      const how = d.virtual ? "账面锁定" : "已划回";
      sub = `本金 ${d.withdrawn} USDT ${how} · 合约剩 ${d.equity} USDT 盈利继续跑`;
    } else {
      const next = d.next_trigger_equity || (d.principal + d.target);
      sub = `本金 ${d.principal} → 权益到 ${next} USDT 时锁定本金 · 当前进度 ${Math.round((d.progress||0)*100)}%`;
    }
    box.innerHTML = `<div class="pf-strat">
      <span class="pf-strat-dot ${dot}"></span>
      <div class="pf-strat-main">
        <div class="pf-strat-name">利润锁定 <span class="pf-venue-tag">${env}</span></div>
        <div class="pf-strat-sub">${esc(sub)}</div>
      </div>
      <span class="pf-strat-state ${d.enabled ? "on" : ""}">${state}</span>
    </div>`;
  }

  async function openPLModal() {
    note("pf-pl-note", "", "");
    openModal("pf-pl-modal");
    try {
      plState.data = await api("/api/profit-lock");
      renderPLModal();
    } catch (err) {
      note("pf-pl-note", "err", "读取配置失败：" + err.message);
    }
  }

  function renderPLModal() {
    const d = plState.data;
    if (!d || d.ok === false) return;
    $("pf-pl-enabled").setAttribute("aria-checked", d.enabled ? "true" : "false");
    $("pf-pl-principal").value = d.principal || 150;
    $("pf-pl-target").value = d.target || 50;
    $("pf-pl-to-account").value = d.to_account || "SPOT";

    // 状态卡：显示当前进度 + 是否已锁定 + 累计划回
    const st = $("pf-pl-status");
    const rows = [];
    const envLabel = d.env === "sim" ? "模拟盘" : "实盘";
    rows.push(`<div class="pf-acc-row"><span class="pf-acc-name">账户环境</span><span class="pf-acc-val">${envLabel}${
      d.virtual ? "（账面记录）" : "（真实划转）"}</span></div>`);
    rows.push(`<div class="pf-acc-row"><span class="pf-acc-name">状态</span><span class="pf-acc-val">${
      d.principal_moved ? "本金已锁定" : (d.enabled ? "监控中" : "未启用")}</span></div>`);
    rows.push(`<div class="pf-acc-row"><span class="pf-acc-name">合约权益</span><span class="pf-acc-val">${d.equity} USDT</span></div>`);
    if (d.enabled && !d.principal_moved) {
      rows.push(`<div class="pf-acc-row"><span class="pf-acc-name">触发阈值</span><span class="pf-acc-val">${d.next_trigger_equity} USDT</span></div>`);
      rows.push(`<div class="pf-acc-row"><span class="pf-acc-name">进度</span><span class="pf-acc-val">${Math.round((d.progress||0)*100)}%</span></div>`);
    }
    if (d.withdrawn > 0) {
      rows.push(`<div class="pf-acc-row"><span class="pf-acc-name">已锁定本金</span><span class="pf-acc-val">${d.withdrawn} USDT</span></div>`);
      rows.push(`<div class="pf-acc-row"><span class="pf-acc-name">可用权益（跑策略）</span><span class="pf-acc-val">${d.available_equity} USDT</span></div>`);
    }
    st.innerHTML = `<div class="pf-acc-head"><span>当前状态</span></div>${rows.join("")}`;
  }

  async function saveProfitLock() {
    if (plState.busy) return;
    plState.busy = true;
    const btn = $("pf-pl-save");
    btn.disabled = true;
    try {
      const body = {
        enabled: $("pf-pl-enabled").getAttribute("aria-checked") === "true",
        principal: Number($("pf-pl-principal").value) || 150,
        target: Number($("pf-pl-target").value) || 50,
        to_account: $("pf-pl-to-account").value || "SPOT",
      };
      const r = await api("/api/profit-lock", { method: "POST", body: JSON.stringify(body) });
      plState.data = r;
      note("pf-pl-note", "ok", r.enabled ? "已开启，赚够目标利润时自动划回本金" : "已关闭");
      renderPLSummary(r);
    } catch (err) {
      note("pf-pl-note", "err", err.message);
    } finally {
      btn.disabled = false;
      plState.busy = false;
    }
  }

  async function withdrawPrincipal() {
    // 内嵌预览不支持 window.prompt / window.confirm，用可复用弹窗替代。
    const modal = $("pf-token-modal");
    const input = $("pf-token-input");
    const titleEl = $("pf-token-title");
    const hint = $("pf-token-hint");
    const noteEl = $("pf-token-note");
    const okBtn = $("pf-token-ok");
    const skipBtn = $("pf-token-skip");
    if (!modal || !input) return;
    const prevTitle = titleEl ? titleEl.textContent : "";
    const prevHint = hint ? hint.textContent : "";
    const prevOk = okBtn ? okBtn.textContent : "";
    const prevSkip = skipBtn ? skipBtn.textContent : "";
    if (titleEl) titleEl.textContent = "手动取回本金";
    if (hint) hint.textContent = "取回多少 USDT 本金到现货/理财？（合约里有持仓时无法执行）";
    if (okBtn) okBtn.textContent = "确认取回";
    if (skipBtn) skipBtn.textContent = "取消";
    if (noteEl) noteEl.hidden = true;
    input.value = "";
    input.type = "text";
    // 这个弹窗会被“取回本金”复用成金额输入，密钥眼睛/复制此时不适用。
    setSecretToolsVisible("pf-token-input", false);
    openModal("pf-token-modal");

    let resolved = false;
    const done = async (val) => {
      if (resolved) return;
      resolved = true;
      closeModal("pf-token-modal");
      // 还原 token 弹窗文案
      if (titleEl) titleEl.textContent = prevTitle;
      if (hint) hint.textContent = prevHint;
      if (okBtn) okBtn.textContent = prevOk;
      if (skipBtn) skipBtn.textContent = prevSkip;
      input.type = "password";
      if (val != null) {
        const amount = parseFloat(val);
        if (!isFinite(amount) || amount <= 0) {
          note("pf-pl-note", "err", "请输入有效的金额");
          return;
        }
        try {
          const r = await api("/api/command", {
            method: "POST",
            body: JSON.stringify({ cmd: "withdraw_principal", payload: { amount } }),
          });
          if (r.need_confirm) {
            note("pf-pl-note", "busy", r.message || r.prompt || "请在 QQ 机器人里回复确认码执行");
          } else if (r.ok) {
            note("pf-pl-note", "ok", r.result || "已发起取回");
            await loadProfitLock();
          } else {
            note("pf-pl-note", "err", r.error || "取回失败");
          }
        } catch (err) {
          note("pf-pl-note", "err", err.message);
        }
      }
    };
    okBtn.onclick = () => done(input.value);
    skipBtn.onclick = () => done(null);
    input.onkeydown = (e) => { if (e.key === "Enter") okBtn.click(); };
  }

  $("pf-pl-open").addEventListener("click", openPLModal);
  $("pf-pl-save").addEventListener("click", saveProfitLock);
  $("pf-pl-withdraw").addEventListener("click", withdrawPrincipal);
  $("pf-pl-enabled").addEventListener("click", () => {
    const el = $("pf-pl-enabled");
    el.setAttribute("aria-checked", el.getAttribute("aria-checked") === "true" ? "false" : "true");
  });

  // 密钥字段的小眼睛/复制先挂上，再发首批配置请求；
  // 401 触发的 token 弹窗也能直接用到这组按钮。
  initSecretTools();

  // AI 摘要一进页面就拉一次。它决定"要不要提示用户去配 key"，
  // 现在没配也没关系 —— 打分照常走规则，只是没有复核意见。
  loadAIConfig();
  loadQQConfig();
  loadProfitLock();
})();
