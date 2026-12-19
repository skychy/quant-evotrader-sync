/* EvoTrader · 实战看盘前端
   轮询 /api/state（1s）和 /api/bars（2.5s），画 M15/H1、区间带、价位线、事件竖线。 */
(() => {
  "use strict";
  const $ = id => document.getElementById(id);
  const LW = window.LightweightCharts;
  const CSS = getComputedStyle(document.documentElement);
  const col = n => CSS.getPropertyValue(n).trim();
  const C = {
    up: col("--up"), down: col("--down"), ema: col("--ema"), res: col("--res"), sup: col("--sup"),
    entry: col("--entry"), sl: col("--sl"), tp: col("--tp"),
    order: col("--ev-order"), fill: col("--ev-fill"), exit: col("--ev-exit"), accent: col("--accent"),
  };
  const CYCLE_COLOR = { "极速上涨": "#f0453a", "极速下跌": "#12b886", "上涨通道": "#ff6b5b",
                        "下跌通道": "#34d399", "震荡区间": "#a78bfa" };
  const ACT = { hold: "不动", place_stop: "挂突破单", place_limit: "挂限价单", cancel: "撤单",
                modify: "延伸止盈", close: "平仓", filled: "成交", auto_exit: "出场" };
  const EVT = { init_zone: "给出区间", rezone: "换区间", skip: "跳过" };

  const pad = n => String(n).padStart(2, "0");
  const hm = t => { const d = new Date(t * 1000); return `${pad(d.getHours())}:${pad(d.getMinutes())}`; };
  const mdhm = t => { const d = new Date(t * 1000); return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${hm(t)}`; };
  const fx = (v, d = 2) => (v === null || v === undefined || v === 0 || isNaN(v)) ? "—" : Number(v).toFixed(d);
  const esc = s => String(s ?? "").replace(/[&<>]/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;" }[c]));
  // 国内红盈绿亏：盈利(正)→红 stat-pos(var(--up))，亏损(负)→绿 stat-neg(var(--down))
  const pnlFmt = (v, d = 2) => {
    const n = Number(v);
    if (!isFinite(n) || n === 0) return `<b>—</b>`;
    return `<b class="${n > 0 ? "stat-pos" : "stat-neg"}">${n > 0 ? "+" : ""}${n.toFixed(d)}</b>`;
  };

  /* ---------------- 图表 ---------------- */
  function makeChart(el, opts = {}) {
    return LW.createChart(el, Object.assign({
      autoSize: true,
      layout: { background: { type: "solid", color: "transparent" }, textColor: "#7a8a9e",
                fontFamily: "JetBrains Mono, Consolas, monospace", fontSize: 11, attributionLogo: false },
      grid: { vertLines: { color: "rgba(120,190,235,0.05)" }, horzLines: { color: "rgba(120,190,235,0.06)" } },
      rightPriceScale: { borderColor: "rgba(120,190,235,0.14)", scaleMargins: { top: 0.08, bottom: 0.08 } },
      timeScale: { borderColor: "rgba(120,190,235,0.14)", rightOffset: 14, barSpacing: 8,
                   timeVisible: true, secondsVisible: false,
                   tickMarkFormatter: t => hm(t) },
      crosshair: { mode: LW.CrosshairMode.Normal,
                   vertLine: { color: "rgba(94,234,212,0.35)", labelBackgroundColor: "#0d9488" },
                   horzLine: { color: "rgba(94,234,212,0.35)", labelBackgroundColor: "#0d9488" } },
      localization: { timeFormatter: t => mdhm(t), priceFormatter: p => p.toFixed(2) },
    }, opts));
  }
  const candleOpts = { upColor: C.up, downColor: C.down, borderUpColor: C.up, borderDownColor: C.down,
                       wickUpColor: C.up, wickDownColor: C.down, priceLineColor: C.accent };

  const m15 = makeChart($("m15Chart"));
  const m15c = m15.addCandlestickSeries(candleOpts);
  const m15e = m15.addLineSeries({ color: C.ema, lineWidth: 2, priceLineVisible: false,
                                   lastValueVisible: false, crosshairMarkerVisible: false });
  const h1 = makeChart($("h1Chart"), { timeScale: { borderColor: "rgba(120,190,235,0.14)", rightOffset: 8,
                       barSpacing: 6, timeVisible: true, tickMarkFormatter: t => hm(t) } });
  const h1c = h1.addCandlestickSeries(candleOpts);
  const h1e = h1.addLineSeries({ color: C.ema, lineWidth: 2, priceLineVisible: false,
                                 lastValueVisible: false, crosshairMarkerVisible: false });

  // 副图：成交量柱（主周期每根的成交量，涨绿跌红）。和大周期二选一，设置里切换，默认成交量。
  const h1v = h1.addHistogramSeries({ priceFormat: { type: "volume" }, priceLineVisible: false,
                                      lastValueVisible: false });
  let subMode = localStorage.getItem("subMode") === "htf" ? "htf" : "vol";
  let lastH1Len = 0, baseTagTxt = "", highTagTxt = "";
  let lastM15Bars = [], lastH1Bars = [], lastForming = null, lastFormingH1 = null;
  const volBar = b => ({ time: b.time, value: b.vol ?? b.tick_volume ?? 0,
                         color: b.close >= b.open ? "rgba(240,69,58,0.55)" : "rgba(18,184,134,0.55)" });

  // 副图只放当前模式那一路数据：两路混在同一张图会撑出不同的时间轴点集，柱子就和主图错位。
  function renderSubBars() {
    const vol = subMode === "vol";
    const m15bars = lastForming ? lastM15Bars.concat([lastForming]) : lastM15Bars;
    const h1bars = lastFormingH1 ? lastH1Bars.concat([lastFormingH1]) : lastH1Bars;
    h1v.setData(vol ? m15bars.map(volBar) : []);
    h1c.setData(vol ? [] : h1bars.map(b => ({ time: b.time, open: b.open, high: b.high,
                                              low: b.low, close: b.close })));
    h1e.setData(vol ? [] : h1bars.filter(b => b.ema20 != null).map(b => ({ time: b.time, value: b.ema20 })));
  }

  function applySubMode() {
    const vol = subMode === "vol";
    h1c.applyOptions({ visible: !vol }); h1e.applyOptions({ visible: !vol });
    h1v.applyOptions({ visible: vol });
    renderSubBars();
    $("h1Title").textContent = vol ? "成交量" : "大方向";
    $("highTag").textContent = vol ? baseTagTxt : highTagTxt;
    const r = vol ? m15.timeScale().getVisibleLogicalRange()
                  : (lastH1Len ? { from: lastH1Len - 120, to: lastH1Len + 8 } : null);
    if (r) h1.timeScale().setVisibleLogicalRange(r);
  }
  // 成交量模式下，副图时间轴跟着主图走（两边根数一致，逻辑区间直接复用）
  m15.timeScale().subscribeVisibleLogicalRangeChange(r => {
    if (subMode === "vol" && r) h1.timeScale().setVisibleLogicalRange(r);
  });
  applySubMode();

  let barTimes = new Set();
  let lastM15Len = 0, lastM15T = 0, firstLoad = true, lastBarT = 0, lastMarket = "";

  // 每次换市场或变更品种/周期都开启新一代视图，旧请求即使晚到也不能覆盖它。
  let view = new AbortController(), activeId = null, stream = null, mutating = false;
  let marketTimer = null, marketData = null, marketVersion = 0;
  const marketHeaders = () => activeId ? { "X-Market-Id": activeId } : {};
  const displayKey = key => activeId ? `market:${activeId}:${key}` : key;
  const matchesView = data => !data.market_id || data.market_id === activeId;
  const pendingReads = new Map();
  async function readView(path) {
    const { signal } = view;
    const key = path.split('?')[0];
    if (pendingReads.get(key) === signal) return;
    pendingReads.set(key, signal);
    try {
      const res = await fetch(path, { cache: 'no-store', signal });
      const data = await res.json();
      if (!res.ok) throw new Error(data.error || '服务未连接');
      if (!signal.aborted && (key === '/api/state' || matchesView(data))) return data;
    } catch (e) {
      if (!signal.aborted && key === '/api/state') setAi({ err: '服务未连接' });
    } finally {
      if (pendingReads.get(key) === signal) pendingReads.delete(key);
    }
  }

  async function loadBars() {
    if (!S || mutating) return;
    const current = view, d = await readView('/api/bars');
    if (!d || view !== current) return;
    if (d.booting) {
      if (lastMarket) {
        [m15c, m15e, h1c, h1e, h1v].forEach(series => series.setData([]));
        startMarket("");
      }
      return;
    }
    const market = JSON.stringify(d.market || []);
    if (d.market && market !== JSON.stringify([S.source, S.symbol, S.interval])) return;
    if (market !== lastMarket) startMarket(market);
    const m = d.m15.map(b => ({ time: b.time, open: b.open, high: b.high, low: b.low, close: b.close }));
    const lastT = m.length ? m[m.length - 1].time : 0;
    if (m.length !== lastM15Len || lastT !== lastM15T) {
      m15c.setData(m);
      m15e.setData(d.m15.filter(b => b.ema20 != null).map(b => ({ time: b.time, value: b.ema20 })));
      lastM15Len = m.length; lastM15T = lastT;
      barTimes = new Set(m.map(b => b.time));
      lastH1Len = d.h1.length;
      lastM15Bars = d.m15; lastH1Bars = d.h1;
      lastForming = d.forming || null; lastFormingH1 = d.forming_h1 || null;
      renderSubBars();
      if (firstLoad) {
        m15.timeScale().setVisibleLogicalRange({ from: m.length - 150, to: m.length + 14 });
        h1.timeScale().setVisibleLogicalRange(subMode === "vol"
          ? { from: m.length - 150, to: m.length + 14 }
          : { from: d.h1.length - 120, to: d.h1.length + 8 });
        firstLoad = false;
      }
    }
    if (d.forming) {
      m15c.update(d.forming); barTimes.add(d.forming.time);
      lastForming = d.forming;
      if (subMode === "vol") h1v.update(volBar(d.forming));   // 正在走的这根也显示成交量
    }
    lastBarT = Math.max(lastM15T, d.forming ? d.forming.time : 0);
    if (d.forming_h1) {
      lastFormingH1 = d.forming_h1;
      if (subMode === "htf") h1c.update(d.forming_h1);
    }
  }

  function startMarket(key) {
    lastMarket = key;
    firstLoad = true;
    lastM15Len = lastM15T = lastH1Len = lastBarT = 0;
    lastM15Bars = []; lastH1Bars = []; lastForming = null; lastFormingH1 = null;
    barTimes.clear();
    setPriceLines({});
    setEvents({});
    curPlan = null;
    HEAT = null;
    tlSig = "";
  }

  /* ---------- 价位线（挂单/持仓）与事件标记 ---------- */
  let priceLines = [], plSig = "";
  function setPriceLines(s) {
    const lines = [];
    const p = s.position, o = s.pending;
    if (p) {
      lines.push([p.entry, C.entry, "入场"], [p.sl, C.sl, "止损"], [p.tp1, C.tp, "TP1"]);
      if (p.tp2 && p.tp2 !== p.tp1) lines.push([p.tp2, C.tp, "TP2"]);
    } else if (o) {
      lines.push([o.entry, C.entry, o.kind === "stop" ? "突破挂单" : "限价挂单"], [o.sl, C.sl, "止损"], [o.tp1, C.tp, "TP1"]);
      if (o.tp2 && o.tp2 !== o.tp1) lines.push([o.tp2, C.tp, "TP2"]);
    }
    const sig = JSON.stringify(lines);
    if (sig === plSig) return;
    plSig = sig;
    priceLines.forEach(l => m15c.removePriceLine(l));
    priceLines = lines.map(([price, color, title]) => m15c.createPriceLine({
      price, color, title, lineWidth: 1, lineStyle: LW.LineStyle.Dashed, axisLabelVisible: true }));
  }

  let chartEvents = [], mkSig = "";
  function setEvents(s) {
    const steps = [...(s.history || []).slice(-3).flatMap(h => h.steps), ...(s.timeline || [])];
    const ev = [];
    for (const st of steps) {
      if (st.kind !== "decision" || !st.t) continue;
      if (st.action === "place_stop" || st.action === "place_limit")
        ev.push({ t: st.t, type: "order", side: st.side, text: st.side === "buy" ? "挂多" : "挂空" });
      else if (st.action === "filled") ev.push({ t: st.t, type: "fill", text: "成交" });
      else if (st.action === "auto_exit") ev.push({ t: st.t, type: "exit", text: st.outcome || "出场" });
    }
    chartEvents = ev;
    const markers = ev.filter(e => barTimes.has(e.t)).map(e => ({
      time: e.t,
      position: e.type === "order" ? (e.side === "buy" ? "belowBar" : "aboveBar") : "aboveBar",
      color: e.type === "order" ? C.order : e.type === "fill" ? C.fill : C.exit,
      shape: e.type === "order" ? (e.side === "buy" ? "arrowUp" : "arrowDown") : e.type === "fill" ? "circle" : "square",
      text: e.text,
    })).sort((a, b) => a.time - b.time);
    const sig = JSON.stringify(markers);
    if (sig !== mkSig) { mkSig = sig; m15c.setMarkers(markers); }
  }

  /* ---------- 覆盖层：区间带 + 事件竖线 ---------- */
  const ov = $("m15Overlay"), octx = ov.getContext("2d");
  let curPlan = null;
  function drawOverlay() {
    const box = ov.getBoundingClientRect(), dpr = devicePixelRatio || 1;
    if (ov.width !== Math.round(box.width * dpr) || ov.height !== Math.round(box.height * dpr)) {
      ov.width = Math.round(box.width * dpr); ov.height = Math.round(box.height * dpr);
    }
    octx.setTransform(dpr, 0, 0, dpr, 0, 0);
    octx.clearRect(0, 0, box.width, box.height);
    const paneW = box.width - m15.priceScale("right").width();
    const paneH = box.height - m15.timeScale().height();
    octx.save(); octx.beginPath(); octx.rect(0, 0, paneW, paneH); octx.clip();
    octx.font = "600 10.5px JetBrains Mono, monospace";

    if (curPlan) {
      const band = (b, color, label, price) => {
        if (!b) return;
        const y1 = m15c.priceToCoordinate(b[1]), y2 = m15c.priceToCoordinate(b[0]);
        if (y1 === null || y2 === null) return;
        const g = octx.createLinearGradient(0, 0, paneW, 0);
        g.addColorStop(0, color + "08"); g.addColorStop(.6, color + "1c"); g.addColorStop(1, color + "30");
        octx.fillStyle = g; octx.fillRect(0, Math.min(y1, y2), paneW, Math.abs(y2 - y1));
        const yc = m15c.priceToCoordinate(price);
        if (yc !== null) {
          octx.strokeStyle = color; octx.globalAlpha = .85; octx.setLineDash([6, 4]); octx.lineWidth = 1.2;
          octx.beginPath(); octx.moveTo(0, yc); octx.lineTo(paneW, yc); octx.stroke(); octx.setLineDash([]);
          octx.globalAlpha = 1;
          const txt = `${label} ${price.toFixed(2)}`;
          const tw = octx.measureText(txt).width;
          octx.fillStyle = "rgba(5,9,16,0.85)";
          octx.fillRect(6, yc - 17, tw + 12, 15);
          octx.strokeStyle = color; octx.globalAlpha = .6; octx.lineWidth = 1;
          octx.strokeRect(6.5, yc - 16.5, tw + 11, 14);
          octx.globalAlpha = 1; octx.fillStyle = color;
          octx.fillText(txt, 12, yc - 6);
        }
      };
      band(curPlan.upper_band, C.res, "阻力", curPlan.upper);
      band(curPlan.lower_band, C.sup, "支撑", curPlan.lower);
    }

    for (const e of chartEvents) {
      const x = m15.timeScale().timeToCoordinate(e.t);
      if (x === null) continue;
      const color = e.type === "order" ? C.order : e.type === "fill" ? C.fill : C.exit;
      octx.strokeStyle = color; octx.globalAlpha = .55; octx.setLineDash([3, 4]); octx.lineWidth = 1;
      octx.beginPath(); octx.moveTo(x, 0); octx.lineTo(x, paneH); octx.stroke(); octx.setLineDash([]);
      octx.globalAlpha = 1;
    }
    octx.restore();
    requestAnimationFrame(drawOverlay);
  }
  requestAnimationFrame(drawOverlay);

  /* ---------- 挂单热力图 + 成交量分布（画在 K 线下面，K 线透明所以能透出来） ---------- */
  const hv = $("m15Heat"), hctx = hv.getContext("2d");
  let showHeat = localStorage.getItem("showHeat") !== "0";
  let showVP = localStorage.getItem("showVP") !== "0";
  let HEAT = null, heatSig = "";
  const lerp = (a, b, t) => Math.round(a + (b - a) * t);

  function applyHeatToggle(binance = true) {
    $("lgHeat").classList.toggle("off", !binance || !showHeat);
    $("lgVp").classList.toggle("off", !binance || !showVP);
    heatSig = "";
  }

  // 色阶上限：取所有格子挂单量的 95 分位，免得一堵大墙把别的都压暗
  function calcScale(cols) {
    const a = [];
    for (const cells of cols.values()) for (const c of cells) a.push(Math.abs(c[1]));
    if (!a.length) return 1;
    a.sort((x, y) => x - y);
    return a[Math.min(a.length - 1, Math.floor(a.length * 0.95))] || 1;
  }

  // 把所有列画成一张小图（一格一个像素），画到屏幕上时再拉伸，缩放拖动才不卡
  function buildHeatImg() {
    let t0 = Infinity, t1 = -Infinity, i0 = Infinity, i1 = -Infinity;
    for (const [t, cells] of HEAT.cols) {
      if (!cells.length) continue;
      if (t < t0) t0 = t; if (t > t1) t1 = t;
      for (const c of cells) { if (c[0] < i0) i0 = c[0]; if (c[0] > i1) i1 = c[0]; }
    }
    if (t0 === Infinity) return null;
    const nC = Math.round((t1 - t0) / HEAT.colSec) + 1, nR = i1 - i0 + 1;
    if (nC > 4000 || nR > 1500) return null;
    const cv = document.createElement("canvas"); cv.width = nC; cv.height = nR;
    const g = cv.getContext("2d"), img = g.createImageData(nC, nR), px = img.data;
    for (const [t, cells] of HEAT.cols) {
      const cx = Math.round((t - t0) / HEAT.colSec);
      for (const [i, v] of cells) {
        const o = ((i1 - i) * nC + cx) * 4;
        const k = Math.pow(Math.min(1, Math.abs(v) / HEAT.scale), 0.6);
        if (v > 0) { px[o] = lerp(14, 120, k); px[o + 1] = lerp(116, 255, k); px[o + 2] = lerp(144, 230, k); }
        else { px[o] = lerp(140, 255, k); px[o + 1] = lerp(30, 130, k); px[o + 2] = lerp(70, 150, k); }
        px[o + 3] = Math.round(255 * (0.08 + 0.62 * k));
      }
    }
    g.putImageData(img, 0, 0);
    return { cv, t0, nC, i0, i1 };
  }

  async function loadHeat() {
    if (!S || mutating || S.booting || !isAssistSource(S.source)) return;
    try {
      const since = HEAT && HEAT.last ? HEAT.last - 2 * HEAT.colSec : 0;
      const current = view, d = await readView(`/api/heat?since=${since}`);
      if (!d || current !== view) return;
      if (d.booting || d.available === false || (S && !isAssistSource(S.source))) { HEAT = null; return; }
      if (!HEAT || d.key !== HEAT.key) {         // 第一次、换品种、换周期、服务重启：从头来
        HEAT = { key: d.key, cols: new Map(), last: 0, ver: 0, img: null, ref: d.price || 0 };
        if (since !== 0) return loadHeat();   // 刚才只要了增量，现在要全量
      }
      HEAT.colSec = d.col_sec; HEAT.step = d.step; HEAT.bin = d.bin;
      for (const c of d.cols) { HEAT.cols.set(c.t, c.c); if (c.t > HEAT.last) HEAT.last = c.t; }
      HEAT.vp = d.vp; HEAT.depth = d.depth;
      if (!HEAT.ref && d.price) HEAT.ref = d.price;
      HEAT.scale = calcScale(HEAT.cols);
      HEAT.img = buildHeatImg();
      HEAT.ver++;
    } catch { /* 下次再试 */ }
  }

  function drawHeat() {
    requestAnimationFrame(drawHeat);
    const box = hv.getBoundingClientRect(), dpr = devicePixelRatio || 1;
    const W = Math.round(box.width * dpr), H = Math.round(box.height * dpr);
    const ts = m15.timeScale();
    const on = HEAT && lastBarT && (showHeat || showVP);
    let xc = null, spacing = 8, yA = null, yB = null;
    if (on) {
      xc = ts.timeToCoordinate(lastBarT);
      const x0 = ts.logicalToCoordinate(0), x1 = ts.logicalToCoordinate(1);
      if (x0 !== null && x1 !== null) spacing = x1 - x0;
      yA = m15c.priceToCoordinate(HEAT.ref); yB = m15c.priceToCoordinate(HEAT.ref + 50 * (HEAT.bin || 1));
    }
    const f = v => v === null ? "n" : v.toFixed(1);
    const sig = [W, H, on ? HEAT.ver : -1, f(xc), spacing.toFixed(2), f(yA), f(yB), showHeat, showVP].join("|");
    if (sig === heatSig) return;               // 什么都没变就不重画
    heatSig = sig;
    if (hv.width !== W || hv.height !== H) { hv.width = W; hv.height = H; }
    hctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    hctx.clearRect(0, 0, box.width, box.height);
    if (!on || xc === null) return;
    const paneW = box.width - m15.priceScale("right").width();
    const paneH = box.height - ts.height();
    hctx.save(); hctx.beginPath(); hctx.rect(0, 0, paneW, paneH); hctx.clip();
    const X = t => xc + (((t - lastBarT) / HEAT.step) - 0.5) * spacing;
    const bin = HEAT.bin;

    if (showHeat && HEAT.img) {
      const im = HEAT.img;
      const xL = X(im.t0), xR = X(im.t0 + im.nC * HEAT.colSec);
      const yT = m15c.priceToCoordinate((im.i1 + 1) * bin), yBt = m15c.priceToCoordinate(im.i0 * bin);
      if (yT !== null && yBt !== null && xR > xL && yBt > yT) {
        hctx.imageSmoothingEnabled = true;
        hctx.drawImage(im.cv, xL, yT, xR - xL, yBt - yT);
      }
    }

    if (showVP && HEAT.vp && HEAT.vp.rows.length) {
      const vp = HEAT.vp, vb = vp.bin;
      let vmax = 0; for (const r of vp.rows) if (r[1] > vmax) vmax = r[1];
      const maxW = Math.min(190, paneW * 0.17);
      for (const [i, v] of vp.rows) {
        const yT = m15c.priceToCoordinate((i + 1) * vb), yBt = m15c.priceToCoordinate(i * vb);
        if (yT === null || yBt === null) continue;
        const mid = (i + 0.5) * vb, w = maxW * v / vmax;
        hctx.fillStyle = (mid >= vp.val && mid <= vp.vah) ? "rgba(167,139,250,0.46)" : "rgba(167,139,250,0.20)";
        hctx.fillRect(paneW - w, yT + 0.5, w, Math.max(1, yBt - yT - 1));
      }
      const yp = m15c.priceToCoordinate(vp.poc);
      if (yp !== null) {
        hctx.strokeStyle = "rgba(251,191,36,0.75)"; hctx.lineWidth = 1; hctx.setLineDash([5, 4]);
        hctx.beginPath(); hctx.moveTo(0, yp); hctx.lineTo(paneW, yp); hctx.stroke(); hctx.setLineDash([]);
        hctx.font = "600 10.5px JetBrains Mono, monospace";
        const txt = `POC ${vp.poc.toFixed(2)}`, tw = hctx.measureText(txt).width;
        hctx.fillStyle = "rgba(5,9,16,0.85)"; hctx.fillRect(paneW - tw - 14, yp - 8, tw + 10, 15);
        hctx.fillStyle = "#fbbf24"; hctx.fillText(txt, paneW - tw - 9, yp + 3);
      }
    }
    hctx.restore();
  }
  requestAnimationFrame(drawHeat);
  applyHeatToggle();

  /* ---------------- 状态 ---------------- */
  let lastPrice = null, S = null;
  const isBinanceSource = source => source === "binance_spot" || source === "binance";
  // 支持「订单流/热力图」辅助的源：币安全功能；WEEX 支持持仓量+订单簿+成交分布（无期权/IV）
  const isAssistSource = source => source === "binance_spot" || source === "binance" || source === "weex";
  const marketLabels = { binance_spot: "BINANCE · SPOT", binance: "BINANCE · PERP", mt5: "METATRADER 5", tradingview: "TRADINGVIEW" };
  let notifiedFeedFailure = "";
  const feedDialog = $("feedUnavailableDialog");
  const spotFallback = $("fallbackToSpot");
  const marketDialog = $('marketDialog');
  const sourceNames = { binance_spot: '币安现货', binance: '币安合约', tradingview: 'TradingView', mt5: 'MT5' };
  const marketKey = s => JSON.stringify([s.source, s.symbol, s.interval]);

  function resetView(id) {
    view.abort(); view = new AbortController();
    stream?.close(); stream = null;
    activeId = id; S = null; lastPrice = null; CFG = {}; cfgLoaded = false;
    startMarket('');
    [m15c, m15e, h1c, h1e, h1v].forEach(series => series.setData([]));
    baseTagTxt = highTagTxt = '';
    const preference = key => localStorage.getItem(displayKey(key)) ?? localStorage.getItem(key);
    subMode = preference('subMode') === 'htf' ? 'htf' : 'vol';
    showHeat = preference('showHeat') !== '0'; showVP = preference('showVP') !== '0';
    applySubMode();
    heatSig = ''; hctx.clearRect(0, 0, hv.width, hv.height); octx.clearRect(0, 0, ov.width, ov.height);
    liveSeg = null; segs.clear(); setLive(false); streamAtBottom = true; streamPaneH = 0;
    pane.innerHTML = '<div class="stream-empty" id="streamEmpty">等待当前市场的分析…</div>';
    updateFollowHint();
    $('summaryText').textContent = '等待第一次决策…';
    $('streamSub').textContent = '等待下一根';
    $('posDot').classList.remove('on');
    ['decCards', 'tab-position', 'tab-timeline', 'tab-monitor', 'tab-settings', 'hiTf', 'tfChip', 'marketSource',
      'baseTag', 'highTag', 'cdLabel'].forEach(id => $(id).replaceChildren());
    ['symName', 'price', 'cdNum'].forEach(id => $(id).textContent = '—');
    $('cdProg').style.strokeDashoffset = '119.4';
    $('price').classList.remove('up', 'down'); $('toast').classList.remove('show');
    setAi({main: '切换中', sub: '正在刷新行情'});
    notifiedFeedFailure = '';
    [feedDialog, $('binanceAssistDialog'), $('leaveBinanceDialog'), marketDialog].forEach(d => { if (d.open) d.close(); });
  }

  function renderMarkets(data) {
    marketData = data;
    const list = $('marketList');
    const old = new Map([...list.children].map(el => [el.dataset.id, el]));
    $('marketCount').textContent = `${data.markets.length} / ${data.max_markets}`;
    for (const m of data.markets) {
      let card = old.get(m.id);
      if (!card) {
        card = document.createElement('div'); card.className = 'watch-card'; card.dataset.id = m.id;
        card.innerHTML = `<button type="button" class="watch-pick"></button><button type="button" class="watch-remove">×</button>`;
        list.append(card);
      }
      old.delete(m.id);
      const [pick, remove] = card.children;
      const selected = activeId === m.id;
      const reveal = selected && !card.classList.contains('active');
      card.classList.toggle('active', selected);
      pick.setAttribute('aria-pressed', String(selected));
      const phase = m.error ? '行情异常' : m.booting ? '连接中' : m.paused ? '已暂停' : m.busy ? (m.task || '分析中') : PHASE_NAME[m.phase] || '等待中';
      const price = m.price == null ? '—' : Number(m.price).toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 8 });
      const name = `${sourceNames[m.source] || m.source} · ${m.symbol} · ${m.interval}`;
      pick.title = `${name} · ${m.error || phase}${m.last_action ? ' · 最近：' + (ACT[m.last_action] || m.last_action) : ''}`;
      pick.innerHTML = `<span><b>${esc(m.symbol)}</b>${esc(m.interval)}</span>
        <span><strong>${esc(price)}</strong><small class="${m.position ? 'watch-pos' : m.pending ? 'watch-order' : ''}">${m.position ? '持仓' : m.pending ? '挂单' : '空仓'}</small></span>
        <span><i class="${m.error ? 'watch-fail' : ''}">${esc(phase)}</i><small>${esc(sourceNames[m.source] || m.source)}</small></span>`;
      remove.disabled = data.markets.length <= 1;
      remove.title = remove.disabled ? '至少保留一个市场' : `移除 ${name}`;
      remove.setAttribute('aria-label', remove.title);
      if (reveal) card.scrollIntoView({block:'nearest', inline:'nearest'});
    }
    old.forEach(el => el.remove());
    if (marketDialog.open) updateEstimate();
  }

  async function loadMarkets() {
    if (!activeId || mutating) return;
    const version = marketVersion, current = view;
    const data = await readView('/api/markets');
    if (!data || !Array.isArray(data.markets) || version !== marketVersion || current !== view || mutating) return;
    if (data.active !== activeId) { loadState(); return; }
    renderMarkets(data);
  }

  async function changeMarkets(path, method, body) {
    if (!activeId || mutating) return;
    mutating = true; marketVersion++;
    $('marketStrip').inert = $('main').inert = $('aiPill').disabled = $('marketForm').inert = true;
    $('marketError').textContent = '';
    try {
      const res = await fetch('/api/markets' + path, { method, headers: { 'Content-Type': 'application/json' },
        body: body ? JSON.stringify(body) : undefined });
      const data = await res.json();
      if (!res.ok || !data.ok) throw new Error(data.error || '市场操作失败');
      if (marketDialog.open) marketDialog.close();
      if (data.active !== activeId) resetView(data.active);
      renderMarkets(data);
      if (body) toast(`已新增 ${data.added} 个市场，跳过重复 ${data.skipped} 个`);
    } catch (err) {
      const message = err.message || '市场操作失败，请重试';
      if (marketDialog.open) $('marketError').textContent = message;
      else toast(message);
    } finally {
      mutating = false;
      $('marketStrip').inert = $('main').inert = $('aiPill').disabled = $('marketForm').inert = false;
      loadState();
    }
  }

  $('marketList').onclick = e => {
    const card = e.target.closest('.watch-card');
    const m = card && marketData?.markets.find(item => item.id === card.dataset.id);
    if (!m || mutating) return;
    const path = '/' + encodeURIComponent(m.id);
    if (e.target.closest('.watch-remove')) {
      if (marketData.markets.length <= 1) return;
      const risk = m.position ? '当前有模拟持仓。' : m.pending ? '当前有模拟挂单。' : '';
      if (confirm(`确定移除 ${sourceNames[m.source] || m.source} · ${m.symbol} · ${m.interval}？\n${risk}移除后将停止监控该市场。`)) changeMarkets(path, 'DELETE');
    } else if (m.id !== activeId && e.target.closest('.watch-pick')) changeMarkets(path + '/select', 'POST');
  };
  $('marketList').addEventListener('wheel', e => {
    const list = e.currentTarget;
    if (e.ctrlKey || e.deltaX || list.scrollWidth <= list.clientWidth) return;
    list.scrollLeft += e.deltaY;
    e.preventDefault();
  }, { passive: false });

  function batchValues() {
    const source = $('marketSourceSelect').value;
    let text = $('marketSymbols').value;
    if (source !== 'mt5') text = text.toUpperCase();
    const symbols = [...new Set(text.split(/[\s,，]+/).filter(Boolean))];
    const intervals = [...$('marketIntervals').querySelectorAll('input:checked')].map(el => el.value);
    return {source, symbols, intervals};
  }
  function updateEstimate() {
    const {source, symbols, intervals} = batchValues();
    $('marketSymbols').placeholder = source === 'mt5' ? 'XAUUSD EURUSD' : source === 'tradingview' ? 'OANDA:XAUUSD, NASDAQ:AAPL' : 'BTCUSDT, ETHUSDT';
    const slots = marketData.max_markets - marketData.markets.length;
    $('marketEstimate').textContent = `${symbols.length} 个品种 × ${intervals.length} 个周期 · 剩余 ${slots} 个名额。重复组合会跳过，添加后显示首个新市场。`;
  }
  $('marketAdd').onclick = async () => {
    if (!activeId || !marketData || mutating) return;
    const current = view;
    const cfg = await readView('/api/config');
    if (view !== current || mutating || !activeId) return;
    if (!cfg || !cfg.multi_market) return toast('暂时无法读取市场配置，请重试');
    $('marketSourceSelect').replaceChildren(...cfg.sources.map(([key, name]) => new Option(name, key)));
    $('marketSourceSelect').value = cfg.source;
    $('marketIntervals').replaceChildren(...cfg.intervals.map(iv => {
      const label = document.createElement('label'), input = document.createElement('input');
      input.type = 'checkbox'; input.value = iv; input.checked = iv === cfg.interval;
      label.append(input, iv); return label;
    }));
    $('marketSymbols').value = ''; $('marketError').textContent = '';
    updateEstimate(); marketDialog.showModal();
  };
  $('marketCancel').onclick = () => marketDialog.close();
  marketDialog.oncancel = e => { if (mutating) e.preventDefault(); };
  $('marketForm').oninput = () => { $('marketError').textContent = ''; updateEstimate(); };
  $('marketForm').onsubmit = e => {
    e.preventDefault();
    const {source, symbols, intervals} = batchValues();
    if (!symbols.length || !intervals.length) { $('marketError').textContent = '请填写品种并至少选择一个周期。'; return; }
    changeMarkets('', 'POST', { source, symbols: symbols.join(', '), intervals });
  };
  let warnedStreamRun = null;
  function updateFeedDialog(s) {
    const name = s.source === "tradingview" ? "TradingView" : s.source === "binance" ? "币安合约" : "";
    const timeout = isBinanceSource(s.source) && !s.connectivity_failed &&
      (s.stream_timeouts || []).some(k => k === 'trade' || k === 'depth');
    if (!timeout && (!s.connectivity_failed || !name)) {
      notifiedFeedFailure = "";
      if (feedDialog.open) feedDialog.close();
      return;
    }
    const key = JSON.stringify([s.source, s.symbol, s.interval, timeout ? 'stream' : 'feed', s.run_id]);
    if (key === notifiedFeedFailure) return;
    if (feedDialog.open) feedDialog.close();
    if (timeout && (warnedStreamRun === s.run_id || (s.run_id && localStorage.getItem('orderflowWarningRun') === s.run_id))) return;
    if (document.querySelector('dialog[open]')) return;
    $("feedUnavailableTitle").textContent = timeout ? '币安订单流连接超时' : `无法连接${name}行情`;
    $("feedUnavailableDesc").textContent = timeout
      ? '当前网络无法正常获取实时成交或订单簿深度数据，部分订单流辅助信息暂不可用。\n可能会导致分析不精确，影响关键决策。\n需要科学上网或使用云服务器才能正常获取实时成交或订单簿深度数据'
      : `当前网络暂时无法获取${name}行情。你可以切回币安现货继续看盘，或查看云服务器部署说明。`;
    spotFallback.textContent = timeout ? '关闭订单流辅助Ai分析功能' : '切换回币安现货数据源';
    spotFallback.dataset.action = timeout ? 'disableOrderflow' : 'switchToSpot';
    feedDialog.querySelector('.assist-dialog-note').textContent = timeout
      ? (activeId ? '关闭后，所有监控市场都将停用订单流和期权辅助。' : '关闭后将停用订单流和期权辅助。')
      : '切换数据源会结束当前模拟局。云服务器的可用性取决于部署地区和网络。';
    feedDialog.showModal();
    if (timeout) {
      warnedStreamRun = s.run_id;
      if (s.run_id) localStorage.setItem('orderflowWarningRun', s.run_id);
    }
    notifiedFeedFailure = key;
  }
  spotFallback.onclick = async () => {
    const disable = spotFallback.dataset.action === 'disableOrderflow';
    spotFallback.disabled = true;
    try {
      const r = await postCfg(disable ? { orderflow: false } : { source: "binance_spot" });
      if (r) {
        feedDialog.close();
        CFG = r.config;
        if ($("tab-settings").classList.contains("active")) await loadSettings(r.config);
      }
    } finally { spotFallback.disabled = false; }
  };
  $("feedCloudGuide").onclick = () => feedDialog.close();

  async function loadState() {
    if (mutating) return;
    const current = view, s = await readView('/api/state');
    if (!s || view !== current || mutating) return;
    const id = s.multi_market ? s.market_id : null;
    if (id !== activeId || (S && marketKey(S) !== marketKey(s))) resetView(id);
    $('marketStrip').hidden = !id;
    if (id && !marketTimer) marketTimer = setInterval(loadMarkets, 2000);
    if (!id && marketTimer) {
      clearInterval(marketTimer); marketTimer = null; marketData = null;
      $('marketList').replaceChildren();
    }
    const first = !S, ready = first || (S.booting && !s.booting);
    if (!S || S.source !== s.source) {
      $("marketSource").textContent = marketLabels[s.source] || "行情";
      applyHeatToggle(isAssistSource(s.source));
    }
    S = s;
    if (first) {
      if (id) loadMarkets();
      connectStream();
      reloadIfSettings();
    }
    if (ready) { loadBars(); loadHeat(); }
    updateFeedDialog(s);
    if (!isAssistSource(s.source) || s.booting) HEAT = null;
    if (s.booting) {
      lastPrice = null;
      $("symName").textContent = s.symbol || "—";
      $("tfChip").textContent = s.interval || "";
      $("hiTf").textContent = "";
      $("price").textContent = "—";
      $("cdNum").textContent = "—";
      $("aiPill").title = s.error || "正在连接行情…";
      setAi({ err: s.error || "正在连接行情…" });
      return;
    }
    $("aiPill").title = "";
    renderTop(s);
    curPlan = s.plan && s.ai.phase !== "skipping" ? s.plan : null;
    setPriceLines(s);
    setEvents(s);
    renderDecision(s); renderPosition(s); renderTimeline(s); renderSummary(s);
    if (s.error && !s.connectivity_failed) toast(s.error);
  }

  function setAi({ main, sub, cls = "", err }) {
    const pill = $("aiPill");
    pill.className = "ai-pill " + (err ? "err" : cls);
    $("aiMain").textContent = err ? "连接异常" : main;
    $("aiSub").textContent = err ? err.slice(0, 24) : sub;
  }

  // 设置页：把 ATR 倍数换算成当前点数，实时显示（ATR 每根变）
  function updateAtrPts(s) {
    const t1 = $("hintTp1Pts"), zn = $("hintZonePts");
    if (!t1 && !zn) return;          // 不在设置页
    const atr = s.atr;
    if (atr == null) {
      if (t1) t1.textContent = ""; if (zn) zn.textContent = "";
      return;
    }
    const mt = s.min_tp1_atr != null ? s.min_tp1_atr : (CFG.min_tp1_atr || 0);
    const am = s.atr_mult != null ? s.atr_mult : (CFG.atr_mult || 0);
    if (t1) t1.textContent = `当前 ATR≈${atr.toFixed(2)}，${mt}×ATR≈${(mt * atr).toFixed(1)} 点`;
    if (zn) zn.textContent = `当前区间带宽≈${(2 * am * atr).toFixed(1)} 点`;
  }

  function renderTop(s) {
    $("symName").textContent = s.symbol;
    $("tfChip").textContent = s.interval || "";
    $("hiTf").textContent = s.high_interval ? " · 大周期 " + s.high_interval : "";
    const pe = $("price");
    if (s.price != null) {
      pe.textContent = Number(s.price).toFixed(2);
      if (lastPrice !== null && s.price !== lastPrice) {
        pe.classList.remove("up", "down"); void pe.offsetWidth;
        pe.classList.add(s.price > lastPrice ? "up" : "down");
      }
      lastPrice = s.price;
    }
    const a = s.ai;
    if (a.paused) setAi({ main: "AI 已暂停", sub: "点击继续", cls: "paused" });
    else if (a.recovering) setAi({ main: "恢复模拟局", sub: `剩 ${a.recovering} 根 · 只执行原订单`, cls: "busy" });
    else if (a.busy) setAi({ main: "AI 思考中", sub: a.task, cls: "busy" });
    else {
      const sub = { waiting: "等价格碰区间", skipping: `铁丝网 · 跳过剩 ${a.skip_left} 根`,
                    engaged: "下一根收盘决策", planning: "准备开局" }[a.phase] || a.phase;
      setAi({ main: a.phase === "skipping" ? "AI 观望" : "AI 待命", sub });
    }
    if (s.countdown != null) {
      $("cdNum").textContent = `${pad(Math.floor(s.countdown / 60))}:${pad(s.countdown % 60)}`;
      $("cdProg").style.strokeDashoffset = (119.4 * s.countdown / (s.tf_sec || 900)).toFixed(1);
    }
    baseTagTxt = (s.interval || "").toUpperCase();
    highTagTxt = (s.high_interval || "").toUpperCase();
    $("baseTag").textContent = baseTagTxt;
    $("highTag").textContent = subMode === "vol" ? baseTagTxt : highTagTxt;
    $("cdLabel").textContent = `${s.interval || ""} 收盘`;
    const cd = s.countdown != null ? `${pad(Math.floor(s.countdown / 60))}:${pad(s.countdown % 60)} 后收盘` : "";
    $("streamSub").textContent = a.paused ? "已暂停" : a.busy ? `分析中 · ${a.task}` : `等待下一根 · ${cd}`;
    updateAtrPts(s);
  }

  const PHASE = {
    planning: ["◎", "开局判周期", "AI 正在结合主图和大周期，判断周期并给出支撑阻力"],
    skipping: ["⏸", "跳过铁丝网", "行情没有清晰结构，AI 选择先观望"],
    waiting: ["◇", "等待价格碰到区间", "价格进入支撑或阻力带后，开始逐根决策"],
    engaged: ["◆", "逐根决策中", "每根主图 K 线收盘后，AI 决定挂单、撤单或持有"],
    done: ["✓", "本局结束", "马上开始下一局"],
  };

  function cycleChip(c) {
    return c ? `<span class="cyc" style="background:${CYCLE_COLOR[c] || "#5eead4"}">${esc(c)}</span>` : "";
  }
  function actBadge(st) {
    const a = st.action;
    let cls = "b-hold";
    if (a === "place_stop" || a === "place_limit") cls = st.side === "buy" ? "b-buy" : "b-sell";
    else if (a === "filled") cls = "b-fill"; else if (a === "auto_exit") cls = "b-exit";
    else if (a === "cancel" || a === "modify") cls = "b-order";
    const side = (a === "place_stop" || a === "place_limit") ? (st.side === "buy" ? " · 多" : " · 空") : "";
    const status = st.applied === false && a !== 'hold' ? ' · 未执行' : '';
    return `<span class="badge ${cls}">${st.manual ? '手动 · ' : ''}${ACT[a] || a}${side}${status}</span>`;
  }
  const rr = st => (st.entry && st.sl && st.tp1) ? (Math.abs(st.tp1 - st.entry) / Math.abs(st.entry - st.sl)).toFixed(2) : "—";

  function renderDecision(s) {
    const ph = PHASE[s.ai.phase] || PHASE.planning;
    let h = `<div class="card"><div class="card-h"><span class="card-t">STAGE · 阶段</span>
      <span class="muted small mono">${s.episode.restored ? '已恢复 · ' : ''}${esc(s.episode.id || "")}</span></div>
      <div class="phase"><div class="phase-ico">${ph[0]}</div><div>
      <div class="phase-main">${ph[1]}${s.ai.phase === "skipping" ? ` · 剩 ${s.ai.skip_left} 根` : ""}</div>
      <div class="phase-sub">${ph[2]}</div></div></div></div>`;
    const p = s.plan;
    if (p && s.ai.phase !== "skipping") {
      h += `<div class="card"><div class="card-h"><span class="card-t">ZONE · 区间</span>${cycleChip(p.cycle)}</div>
        <div class="kv"><div><span>阻力</span><b class="c-res">${fx(p.upper)}</b></div>
        <div><span>支撑</span><b class="c-sup">${fx(p.lower)}</b></div>
        <div><span>阻力带</span><b class="small">${p.upper_band ? fx(p.upper_band[0]) + " – " + fx(p.upper_band[1]) : "—"}</b></div>
        <div><span>支撑带</span><b class="small">${p.lower_band ? fx(p.lower_band[0]) + " – " + fx(p.lower_band[1]) : "—"}</b></div></div>
        ${p.reason ? `<div class="reason">${esc(p.reason)}</div>` : ""}</div>`;
    }
    const d = s.last_decision;
    if (d) {
      h += `<div class="card"><div class="card-h"><span class="card-t">DECISION · 最新决策</span>
        <span class="muted small mono">${d.t ? mdhm(d.t + s.tf_sec) : ""}</span></div>
        <div>${actBadge(d)} ${cycleChip(d.cycle)}</div>`;
      if (d.entry) h += `<div class="kv"><div><span>入场</span><b class="c-entry">${fx(d.entry)}</b></div>
        <div><span>止损</span><b class="c-sl">${fx(d.sl)}</b></div>
        <div><span>TP1</span><b class="c-tp">${fx(d.tp1)}</b></div>
        <div><span>TP2</span><b class="c-tp">${fx(d.tp2)}</b></div>
        <div><span>TP1 盈亏比</span><b>${rr(d)}</b></div></div>`;
      if (d.reason) h += `<div class="reason">${esc(d.reason)}</div>`;
      h += `</div>`;
    }
    $("decCards").innerHTML = h;
  }

  /* ---------------- AI 实时分析（SSE 流式 + 打字机） ---------------- */
  const PHASE_NAME = { planning: "开局判周期", skipping: "重新判周期", waiting: "等待入场",
                       engaged: "逐根决策", plan: "开局判周期", decide: "逐根决策", manual: "手动模拟决策" };
  const segs = new Map();            // id -> 段
  let streamAtBottom = true, liveSeg = null;
  const pane = $("streamPane");
  const FOLLOW_EPS = 40;
  const followBtn = $("streamFollow");
  let streamPaneH = 0;
  // 只有用户仍贴着底部时才自动跟随；手动往上滚后立即脱离，避免被每帧拽回
  function updateFollowHint() {
    followBtn.hidden = streamAtBottom || pane.scrollHeight <= pane.clientHeight + FOLLOW_EPS;
  }
  pane.addEventListener("scroll", () => {
    streamAtBottom = pane.scrollHeight - pane.scrollTop - pane.clientHeight < FOLLOW_EPS;
    updateFollowHint();
  }, { passive: true });
  followBtn.onclick = () => {
    streamAtBottom = true;
    pane.scrollTop = pane.scrollHeight;
    updateFollowHint();
  };

  // 从流到一半的 JSON 里取字段（不等它完整）
  function partialStr(raw, key) {
    const m = raw.match(new RegExp(`"${key}"\\s*:\\s*"`));
    if (!m) return null;
    let i = m.index + m[0].length, out = "";
    while (i < raw.length) {
      const ch = raw[i];
      if (ch === "\\") {
        const nx = raw[i + 1]; if (nx === undefined) break;
        out += nx === "n" ? "\n" : nx === "t" ? "  " : nx; i += 2; continue;
      }
      if (ch === '"') break;
      out += ch; i++;
    }
    return out;
  }
  const partialNum = (raw, key) => { const m = raw.match(new RegExp(`"${key}"\\s*:\\s*(-?\\d+(?:\\.\\d+)?)\\s*[,}]`)); return m ? Number(m[1]) : null; };

  function chipsHtml(raw, phase) {
    const out = [];
    // plan(开局判周期)阶段 AI 写的只是"设想的交易计划"，引擎还没到下单阶段，加标注避免误以为已挂单
    if (phase === "plan" && /"action"\s*:\s*"(place_stop|place_limit)"/.test(raw)) {
      out.push('<span class="badge" style="background:rgba(251,191,36,.18);color:#fbbf24">设想 · 未下单</span>');
    }
    const cyc = partialStr(raw, "cycle");
    const act = partialStr(raw, "action");
    if (act !== null && raw.includes('"action"') && /"action"\s*:\s*"[^"]*"/.test(raw)) {
      const side = /"side"\s*:\s*"[^"]*"/.test(raw) ? partialStr(raw, "side") : "";
      const cls = act === "place_stop" || act === "place_limit" ? (side === "buy" ? "b-buy" : "b-sell") : "b-hold";
      out.push(`<span class="badge ${cls}">${ACT[act] || act}${side ? (side === "buy" ? " · 多" : " · 空") : ""}</span>`);
    }
    if (cyc && /"cycle"\s*:\s*"[^"]*"/.test(raw)) out.push(cycleChip(cyc));
    const skipV = partialNum(raw, "skip");
    const skipping = skipV !== null && skipV > 0;
    const nums = skipping
      ? [["skip", "跳过", ""]]
      : [["upper", "阻力", "c-res"], ["lower", "支撑", "c-sup"], ["entry", "入场", "c-entry"],
         ["sl", "止损", "c-sl"], ["tp1", "TP1", "c-tp"], ["tp2", "TP2", "c-tp"], ["skip", "跳过", ""]];
    for (const [k, label, cls] of nums) {
      const v = partialNum(raw, k);
      if (v === null || (v === 0 && k !== "skip") || (k === "skip" && !v)) continue;
      out.push(`<span class="chip"><span>${label}</span><b class="${cls}">${k === "skip" ? v + " 根" : v.toFixed(2)}</b></span>`);
    }
    return out.join("");
  }

  function makeSeg(d, instant) {
    pane.querySelector("#streamEmpty")?.remove();
    const el = document.createElement("div");
    el.className = "seg";
    el.innerHTML = `<div class="seg-sep">${d.t ? hm(d.t) : ""} · <b>${PHASE_NAME[d.phase] || d.phase || "分析"}</b></div>
      <div class="think" style="display:none"><span class="think-tag">THINKING · 思考</span><div class="think-txt"></div></div>
      <div class="ana-chips"></div><div class="ana"></div>`;
    pane.appendChild(el);
    const g = { id: d.id, el, think: el.querySelector(".think"), thinkTxt: el.querySelector(".think-txt"),
                chips: el.querySelector(".ana-chips"), ana: el.querySelector(".ana"), phase: d.phase,
                rRaw: "", cRaw: "", rShown: 0, aShown: 0, chipSig: "", done: false,
                thinkAtBottom: true };
    // 思考框也是独立滚动容器：用户往上翻看历史思考时不再被强制拉回底部
    g.thinkTxt.addEventListener("scroll", () => {
      g.thinkAtBottom = g.thinkTxt.scrollHeight - g.thinkTxt.scrollTop - g.thinkTxt.clientHeight < 24;
    }, { passive: true });
    segs.set(d.id, g);
    while (segs.size > 8) { const [k, v] = segs.entries().next().value; v.el.remove(); segs.delete(k); }
    feedSeg(g, d.reasoning || "", d.content || "");
    if (instant) { g.rShown = g.rRaw.length; g.aShown = 1e9; }
    if (d.done) g.done = true;
    return g;
  }
  function feedSeg(g, r, c) { g.rRaw += r; g.cRaw += c; }

  // 打字机：每帧把显示长度往真实长度推进，积压越多推得越快
  function typeLoop() {
    for (const g of segs.values()) {
      const rTarget = g.rRaw.length;
      if (g.rShown < rTarget) {
        g.rShown = Math.min(rTarget, g.rShown + Math.max(2, Math.ceil((rTarget - g.rShown) / 10)));
      }
      if (g.rShown > 0) {
        g.think.style.display = "";
        g.thinkTxt.textContent = g.rRaw.slice(Math.max(0, g.rShown - 900), g.rShown);
        g.thinkTxt.classList.toggle("long", g.thinkTxt.scrollHeight > g.thinkTxt.clientHeight + 2);
        if (g.thinkAtBottom) g.thinkTxt.scrollTop = g.thinkTxt.scrollHeight;
      }
      const reason = partialStr(g.cRaw, "reason") ?? "";
      if (g.aShown < reason.length) g.aShown = Math.min(reason.length, g.aShown + Math.max(1, Math.ceil((reason.length - g.aShown) / 14)));
      const shown = reason.slice(0, g.aShown);
      const live = !g.done || g.aShown < reason.length;
      const caret = live && g === liveSeg ? '<span class="caret"></span>' : "";
      const html = esc(shown) + caret;
      if (g.ana.__h !== html) { g.ana.innerHTML = html; g.ana.__h = html; }
      const sig = g.cRaw.length;
      if (sig !== g.chipSig) { g.chipSig = sig; const ch = chipsHtml(g.cRaw, g.phase); if (g.chips.__h !== ch) { g.chips.innerHTML = ch; g.chips.__h = ch; } }
    }
    // 仅在内容高度真的增长时才写 scrollTop，避免每帧赋值干扰用户手动滚动
    if (pane.scrollHeight !== streamPaneH) {
      streamPaneH = pane.scrollHeight;
      if (streamAtBottom) pane.scrollTop = pane.scrollHeight;
      updateFollowHint();
    }
    requestAnimationFrame(typeLoop);
  }
  requestAnimationFrame(typeLoop);

  function setLive(on) { $("streamBox").classList.toggle("live", on); }

  function connectStream() {
    stream?.close();
    const es = stream = new EventSource("/api/stream");
    const on = (type, handler) => es.addEventListener(type, e => {
      if (stream === es) handler(e);
    });
    on("snapshot", e => {
      const d = JSON.parse(e.data);
      pane.querySelectorAll(".seg").forEach(x => x.remove()); segs.clear();
      for (const x of d.log) if (!segs.has(x.id)) makeSeg(x, true);
      const cur = d.cur;
      if (cur && cur.id && !segs.has(cur.id) && (cur.reasoning || cur.content || !cur.done)) { liveSeg = makeSeg(cur, true); }
      setLive(!!(cur && !cur.done));
    });
    on("start", e => {
      const d = JSON.parse(e.data);
      if (d.done && !d.reasoning && !d.content) return;   // 切换时的空段，不显示
      liveSeg = segs.get(d.id) || makeSeg(d, false);
      setLive(!d.done);
    });
    on("delta", e => {
      const d = JSON.parse(e.data);
      const g = segs.get(d.id); if (!g) return;
      feedSeg(g, d.reasoning || "", d.content || "");
      setLive(true);
    });
    on("end", e => {
      const d = JSON.parse(e.data);
      const g = segs.get(d.id); if (g) g.done = true;
      setLive(false);
    });
    es.onerror = () => {
      if (stream !== es) return;
      setLive(false);
      if (activeId) loadState();
    };
  }

  function renderPosition(s) {
    const p = s.position, o = s.pending;
    $("posDot").classList.toggle("on", !!(p || o));
    let h;
    if (p) {
      const R = p.float_R ?? 0;
      const lo = Math.min(p.sl, p.tp2, p.entry), hi = Math.max(p.sl, p.tp2, p.entry);
      const pos = v => ((v - lo) / ((hi - lo) || 1) * 100).toFixed(1);
      const buy = p.side === "buy";
      h = `<div class="card"><div class="card-h"><span class="card-t">POSITION · 模拟持仓</span>
        <span class="badge ${buy ? "b-buy" : "b-sell"}">${buy ? "多单" : "空单"}${s.tentative_fill ? " · 已成交(收盘确认)" : ""}</span></div>
        <div class="muted small">浮动盈亏</div>
        <div class="bigR" style="color:${R >= 0 ? C.up : C.down}">${R >= 0 ? "+" : ""}${R.toFixed(2)} R</div>
        <div class="bar-track" style="background:linear-gradient(90deg, ${buy ? "rgba(240,69,58,.5), rgba(255,255,255,.06) 40%, rgba(18,184,134,.5)" : "rgba(18,184,134,.5), rgba(255,255,255,.06) 60%, rgba(240,69,58,.5)"})">
          <span class="bar-mark" style="left:${pos(s.price)}%"></span>
          <span class="bar-lbl" style="left:${pos(p.sl)}%;color:${C.sl}">SL</span>
          <span class="bar-lbl" style="left:${pos(p.entry)}%;color:${C.entry}">入场</span>
          <span class="bar-lbl" style="left:${pos(p.tp1)}%;color:${C.tp}">TP1</span>
          <span class="bar-lbl" style="left:${pos(p.tp2)}%;color:${C.tp}">TP2</span></div>
        <div class="kv"><div><span>方向</span><b>${buy ? "做多 / 多单" : "做空 / 空单"}</b></div>
        <div><span>入场</span><b class="c-entry">${fx(p.entry)}</b></div>
        <div><span>止损</span><b class="c-sl">${fx(p.sl)}</b></div>
        <div><span>TP1</span><b class="c-tp">${fx(p.tp1)}</b></div>
        <div><span>TP2</span><b class="c-tp">${fx(p.tp2)}</b></div>
        <div><span>当前 R</span><b style="color:${R >= 0 ? C.up : C.down}">${R >= 0 ? "+" : ""}${R.toFixed(2)} R</b></div>
        <div><span>每 R 风险</span><b>${fx(p.risk)}</b></div>
        <div><span>半仓</span><b>${p.half_closed ? "TP1 已平一半" : "未平"}</b></div></div>
        ${livePositionMeta(s.symbol)}
        <div class="muted small">TP1 到了平一半；剩下一半用原止损扛到 TP2。</div></div>`;
    } else if (o) {
      const dist = s.price != null ? (o.entry - s.price) : null;
      h = `<div class="card"><div class="card-h"><span class="card-t">ORDER · 挂单中</span>
        <span class="badge ${o.side === "buy" ? "b-buy" : "b-sell"}">${o.kind === "stop" ? "突破单" : "限价单"} · ${o.side === "buy" ? "多" : "空"}</span></div>
        <div class="kv"><div><span>挂单价</span><b class="c-entry">${fx(o.entry)}</b></div>
        <div><span>距现价</span><b>${dist == null ? "—" : (dist >= 0 ? "+" : "") + dist.toFixed(2)}</b></div>
        <div><span>止损</span><b class="c-sl">${fx(o.sl)}</b></div>
        <div><span>TP1 / TP2</span><b class="c-tp small">${fx(o.tp1)} / ${fx(o.tp2)}</b></div></div>
        <div class="muted small">每根收盘 AI 可以撤单或改价。</div></div>`;
    } else {
      h = `<div class="card"><div class="empty">空仓 · 没有挂单</div></div>`;
    }
    $("tab-position").innerHTML = h;
  }

  function tlItem(st) {
    let time = st.t ? hm(st.kind === "decision" ? st.t + S.tf_sec : st.t) : "--:--";
    let line, detail = "";
    if (st.kind === "event") {
      line = `<span class="badge b-ev">${EVT[st.event] || st.event}</span>` +
        (st.event === "skip" ? `跳过 ${st.n} 根` : `${cycleChip(st.cycle)} 阻力 ${fx(st.upper)} · 支撑 ${fx(st.lower)}`);
      detail = st.reason ? `<div class="reason">${esc(st.reason)}</div>` : "";
    } else {
      line = actBadge(st);
      if (st.action === "filled") line += `@ ${fx(st.filled_at)}`;
      else if (st.action === "auto_exit") line += `${esc(st.outcome || "")} @ ${fx(st.exit)}`;
      else if (st.entry) line += `<span class="mono small">${fx(st.entry)} / SL ${fx(st.sl)}</span>`;
      else line += `<span class="muted small">${esc((st.reason || "").slice(0, 26))}</span>`;
      if (st.reason) detail = `<div class="reason">${esc(st.reason)}</div>`;
    }
    return `<div class="tl-item"><div class="tl-time">${time}</div><div><div class="tl-line">${line}</div>
      <div class="tl-detail">${detail}</div></div></div>`;
  }

  /* ---------------- 只读联动监控（8777 / 8788 / paper 账本） ---------------- */
  let monitorLedger = [];
  let monitorData = null;   // 第2批：缓存 /api/watch/monitor，供顶栏 WEEX/AI 成本与持仓卡读取

  // 顶栏 WEEX 标识 + API 连接状态 + AI 累计成本（金额 | 次数 | Token）
  function renderWeexBar(m) {
    const symEl = $("weexSym"), apiEl = $("weexApi"), apiTxt = $("weexApiTxt"), costEl = $("aiCost");
    if (!symEl || !apiEl || !costEl) return;
    const pos = Array.isArray(m && m.sim_positions) ? m.sim_positions : [];
    // 品种优先取持仓的 symbol，其次沿用顶栏品种；统一去掉 ccxt 的 :USDT 后缀只展示基础对
    let sym = pos.length ? String(pos[0].symbol || "") : "";
    sym = sym.replace(":USDT", "").replace("/", "");
    symEl.textContent = sym || (S && S.symbol ? String(S.symbol).replace(":USDT", "") : "BTCUSDT");
    const bad = !m || m.ok === false || !!(m && m.sim_error);
    apiEl.className = "weex-api " + (bad ? "err" : "ok");
    apiTxt.textContent = bad ? "离线" : "已连接";
    apiEl.title = bad ? ("WEEX 只读联动不可用：" + ((m && m.sim_error) || "服务未连接")) : "WEEX 只读联动正常（8788 模拟盘）";
    const u = (m && m.ai_usage) || {};
    const cost = Number(u.estimated_cost_usd || 0);
    const calls = Number(u.calls_count || 0);
    const tok = Number(u.total_tokens || 0);
    const tokShort = tok >= 1000 ? (tok / 1000).toFixed(1) + "k" : String(tok);
    costEl.textContent = `$${cost.toFixed(4)} | ${calls}次 | ${tokShort}tok`;
    costEl.title = `AI 累计成本 · 提示 ${Number(u.prompt_tokens || 0)} / 补全 ${Number(u.completion_tokens || 0)} token · 仅真实调用计费`;
    renderLiveToggle(m);
  }

  // 8787 实盘策略总开关：三态展示，文案/可点性完全由 live_status 驱动。
  let liveStatus = null;
  function renderLiveToggle(m) {
    const btn = $("liveToggleBtn");
    if (!btn) return;
    const ls = (m && m.live_status) || null;
    liveStatus = ls;
    btn.classList.remove("is-on", "is-off", "is-offline");
    if (!ls || !ls.online) {
      btn.textContent = "8787离线";
      btn.title = "8787 实盘服务未连接，开关不可用" + ((ls && ls.error) ? "：" + ls.error : "");
      btn.classList.add("is-offline");
      btn.disabled = true;
      return;
    }
    btn.disabled = false;
    if (ls.strategy_enabled) {
      btn.textContent = "实盘策略运行中";
      btn.classList.add("is-on");
      btn.title = `8787 策略总开关已开启 · dry_run=${ls.dry_run} · 持仓 ${ls.positions_count} · 熔断 ${ls.breaker_tripped}`;
    } else {
      btn.textContent = "实盘策略已停";
      btn.classList.add("is-off");
      btn.title = `8787 策略总开关已关闭 · dry_run=${ls.dry_run}${ls.dry_run ? "（DRY_RUN，不会真实下单）" : ""}`;
    }
  }

  // 四级持仓状态 → 中文标签 + 着色 class
  const PS_LABEL = { valid: "逻辑有效", warning: "出现警告", weakening: "逻辑明显减弱", invalid: "逻辑失效" };
  function psBadge(st) {
    if (!st || !st.level) return "";
    const level = PS_LABEL[st.level] ? st.level : "valid";
    return `<span class="ps-badge ps-${level}" title="${esc(st.reason || "")}">${PS_LABEL[level]}</span>`;
  }

  // 从 8788 只读快照里按 symbol 找对应持仓的四级状态 + TP1 保护标识（无则空串）
  function livePositionMeta(symbol) {
    const pos = (monitorData && Array.isArray(monitorData.sim_positions)) ? monitorData.sim_positions : [];
    const key = String(symbol || "").replace(":USDT", "").replace("/", "");
    const hit = pos.find(p => String(p.symbol || "").replace(":USDT", "").replace("/", "") === key)
             || (pos.length === 1 ? pos[0] : null);
    if (!hit) return "";
    let h = "";
    if (hit.position_state) h += `<div class="kv"><div><span>四级状态</span><b>${psBadge(hit.position_state)}</b></div></div>`;
    if (hit.tp1) {
      const net = Number(hit.tp1.expected_net_usdt || 0);
      const netCls = net >= 0 ? "stat-pos" : "stat-neg";
      h += `<div class="kv"><div><span>TP1 保护单</span><b class="${hit.tp1.weex_sl_verified ? "sl-verified" : "sl-unverified"}">${hit.tp1.weex_sl_verified ? "WEEX 已核对保护单" : "保护单待核对"}</b></div>
        <div><span>整单净盈亏</span><b class="${netCls}">${net >= 0 ? "+" : ""}${fx(net, 4)} USDT</b></div></div>`;
    }
    return h;
  }
  function tlLedgerItem(rec) {
    const acts = (rec.actions || []).map(a => a.action).filter(Boolean).join(" / ") || "—";
    return `<div class="tl-item"><div class="tl-time">${rec.ts ? hm(rec.ts) : "--:--"}</div><div>
      <div class="tl-line">paper · ${esc(rec.gene || "—")} · ${esc(acts)}</div>
      <div class="tl-detail">收益 ${fx(rec.return_pct)}% · ${rec.n_trades == null ? "—" : rec.n_trades} 笔 · gen ${rec.generation == null ? "—" : rec.generation}</div>
      </div></div>`;
  }

  function renderMonitor(m) {
    const status = $("monitorStatus"), body = $("monitorBody");
    if (!status || !body) return;
    if (!m || m.ok === false) {
      status.textContent = "读取失败"; status.className = "monitor-status warn";
      body.innerHTML = `<div class="empty">${esc((m && m.error) || "只读联动接口不可用")}</div>`;
      return;
    }
    status.textContent = "只读 · 无 LLM"; status.className = "monitor-status";
    monitorLedger = Array.isArray(m.paper_ledger) ? m.paper_ledger : [];
    const c = m.champion || {}, gate = c.valid_gate || {};
    let h = `<div class="monitor-sec"><h4>① 8777 进化冠军</h4><div class="monitor-kv">
      <span>策略</span><span>${esc(c.name || "暂无冠军")}</span>
      <span>代次</span><span>${c.generation == null ? "—" : c.generation}</span>
      <span>训练笔数</span><span>${c.train_trades == null ? "—" : c.train_trades}</span>
      <span>验证笔数</span><span>${c.valid_trades == null ? "—" : c.valid_trades}</span>
      <span>valid_gate</span><span><span class="monitor-badge ${gate.passed ? "pass" : "fail"}">${gate.passed ? "通过" : "未过闸"}</span> ${esc(gate.reason || "")}</span>
      </div></div>`;
    const pos = Array.isArray(m.sim_positions) ? m.sim_positions : [];
    h += `<div class="monitor-sec"><h4>② 8788 api-sim 真实持仓</h4>`;
    h += pos.length ? pos.map(p => {
      const up = Number(p.unrealized || 0) >= 0;
      const ps = p.position_state ? psBadge(p.position_state) : "";
      const tp1 = p.tp1 ? `<span class="${p.tp1.weex_sl_verified ? "sl-verified" : "sl-unverified"}">${p.tp1.weex_sl_verified ? "WEEX 已核对保护单" : "保护单待核对"}</span>` : "";
      return `<div class="monitor-row"><span>${esc(p.symbol || "—")} · ${esc(p.side || "—")} · ${esc(p.leverage || "")}x ${ps}</span>
        <span class="mono">均价 ${fx(p.entry, 4)} · 数量 ${fx(p.qty, 6)} ·
        <span class="${up ? "monitor-pos-up" : "monitor-pos-down"}">浮盈 ${fx(p.unrealized, 4)}</span>${tp1 ? " · " + tp1 : ""}</span></div>`;
    }).join("") : `<div class="empty">当前无模拟盘持仓</div>`;
    if (m.sim_error) h += `<div class="monitor-note">8788 快照：${esc(m.sim_error)}</div>`;
    h += `</div>`;
    // ④⑤⑥ 统计面板：后端暂无汇总字段时兼容空态并注明，不伪造数据
    const st = (m && m.trade_stats) || {};
    const has = Object.keys(st).length > 0;
    const emptyNote = `<div class="stat-empty">后端 8788 暂未暴露汇总字段，待接入后自动展示（不影响只读联动）。</div>`;
    const g = (k, d) => st[k] == null ? (d ?? "—") : st[k];
    h += `<div class="monitor-sec"><h4>④ 执行概览</h4>`;
    h += has ? `<div class="stat-grid">
      <span class="stat-k">挂单</span><span class="stat-v">${g("orders_placed")}</span>
      <span class="stat-k">成交</span><span class="stat-v">${g("orders_filled")}</span>
      <span class="stat-k">撤单</span><span class="stat-v">${g("orders_cancelled")}</span>
      <span class="stat-k">未成交</span><span class="stat-v">${g("orders_unfilled")}</span>
      <span class="stat-k">作废</span><span class="stat-v">${g("orders_invalidated")}</span></div>` : emptyNote;
    h += `</div>`;
    h += `<div class="monitor-sec"><h4>⑤ 平仓方式拆解</h4>`;
    h += has ? `<div class="stat-grid">
      <span class="stat-k">反向平仓</span><span class="stat-v">${g("close_reverse_n")} 笔 · ${pnlFmt(g("close_reverse_pnl", 0))}</span>
      <span class="stat-k">超时平仓</span><span class="stat-v">${g("close_timeout_n")} 笔 · ${pnlFmt(g("close_timeout_pnl", 0))}</span>
      <span class="stat-k">止损</span><span class="stat-v">${g("close_stop_n")} 笔 · ${pnlFmt(g("close_stop_pnl", 0))}</span></div>` : emptyNote;
    h += `</div>`;
    h += `<div class="monitor-sec"><h4>⑥ 按方向统计</h4>`;
    h += has ? `<div class="stat-grid">
      <span class="stat-k">做多</span><span class="stat-v">${g("long_n")} 笔 · 胜率 ${fx(g("long_winrate", 0), 1)}% · 均 ${pnlFmt(g("long_avg_pnl", 0))}</span>
      <span class="stat-k">做空</span><span class="stat-v">${g("short_n")} 笔 · 胜率 ${fx(g("short_winrate", 0), 1)}% · 均 ${pnlFmt(g("short_avg_pnl", 0))}</span></div>` : emptyNote;
    h += `</div>`;
    h += `<div class="monitor-sec"><h4>③ paper 账本最近 ${monitorLedger.length} 条</h4>`;
    h += monitorLedger.length ? [...monitorLedger].reverse().map(p => {
      const acts = (p.actions || []).map(a => a.action).filter(Boolean).join(" / ") || "—";
      return `<div class="monitor-row"><span>${p.ts ? hm(p.ts) : "--:--"} · ${esc(p.gene || "—")}</span>
        <span>${esc(acts)} · ${fx(p.return_pct)}%</span></div>`;
    }).join("") : `<div class="empty">paper_ledger 暂无记录</div>`;
    h += `</div><div class="monitor-note">展示只读；市价平仓经二次确认后仅作用于 8788 模拟盘（reduceOnly）；8787 实盘仅 GET /api/state 只读展示，顶栏「实盘开关」经二次确认后仅切 enable_strategy/disable_strategy，绝不修改 dry_run 或 state.json；不调用大模型，零 Token 开销。</div>`;
    body.innerHTML = h;
  }

  // 第4批：把 8788 收盘复核正文透传到「AI 实时分析」面板（只读展示）。
  // 用独立 #review8788 节点，不带 .seg class，避免被 SSE 的 snapshot 清段逻辑删除；
  // 以 bar_ts 去重，同一根 K 线不重复渲染。不碰 8777 自身的 SSE 暂停保护。
  let lastReviewBarTs = null;
  function renderReview8788(m) {
    const rv = m && m.ai_review;
    if (!rv || !rv.bar_ts || rv.bar_ts === lastReviewBarTs) return;
    lastReviewBarTs = rv.bar_ts;
    const pane = $("streamPane");
    if (!pane) return;
    pane.querySelector("#review8788")?.remove();
    pane.querySelector("#streamEmpty")?.remove();
    const model = String(rv.model || rv.provider || "AI").slice(0, 40);
    const badge = `<span class="badge" style="background:rgba(129,140,248,.16);color:#a5b4fc">8788 · ${esc(model)}</span>`;
    const state = `<span class="badge" style="background:rgba(148,163,184,.12);color:#94a3b8">${rv.ok ? "已生效" : "降级"}</span>`;
    const summary = rv.summary ? `<div style="color:#fbbf24;font-weight:600;margin:2px 0 4px">${esc(rv.summary)}</div>` : "";
    const text = rv.text ? `<div class="ana">${esc(rv.text)}</div>` : `<div class="empty">（复核正文为空）</div>`;
    const el = document.createElement("div");
    el.id = "review8788";
    el.style.cssText = "padding:6px 0 10px;border-top:1px solid rgba(129,140,248,.2)";
    el.innerHTML = `<div class="seg-sep">${hm(rv.bar_ts)} · <b>8788 收盘复核</b> ${badge} ${state}</div>${summary}${text}`;
    pane.appendChild(el);
    pane.scrollTop = pane.scrollHeight;
  }

  let monitorBusy = false;
  async function loadMonitor() {
    if (monitorBusy) return;
    monitorBusy = true;
    try {
      const res = await fetch("/api/watch/monitor", { cache: "no-store" });
      const data = await res.json();
      monitorData = data;
      renderWeexBar(data);
      renderMonitor(data);
      renderReview8788(data);
    } catch (e) {
      monitorData = { ok: false, sim_error: "只读联动服务未连接" };
      renderWeexBar(monitorData);
      renderMonitor({ ok: false, error: "只读联动服务未连接" });
    } finally { monitorBusy = false; }
  }

  let tlSig = "";
  function renderTimeline(s) {
    const sig = JSON.stringify([s.timeline.length, s.history.length, s.episode.id,
      monitorLedger.length, monitorLedger[monitorLedger.length - 1]?.ts]);
    if (sig === tlSig) return;
    tlSig = sig;
    let h = `<div class="tl-ep"><span>当前 · ${esc(s.episode.id || "—")}</span></div>`;
    h += s.timeline.length ? [...s.timeline].reverse().map(tlItem).join("") : `<div class="empty">还没有动作</div>`;
    for (const ep of [...s.history].reverse()) {
      const R = ep.R == null ? "—" : (ep.R >= 0 ? "+" : "") + ep.R.toFixed(2) + "R";
      h += `<div class="tl-ep"><span>${esc(ep.episode_id)} · ${esc(ep.outcome || "")}</span>
        <span style="color:${ep.R > 0 ? C.up : ep.R < 0 ? C.down : "inherit"}">${R}</span></div>`;
      h += [...ep.steps].reverse().filter(x => !(x.kind === "decision" && x.action === "hold")).map(tlItem).join("");
    }
    if (monitorLedger.length) {
      h += `<div class="tl-ep"><span>paper 账本（只读）</span></div>`;
      h += [...monitorLedger].reverse().map(tlLedgerItem).join("");
    }
    const box = $("tab-timeline");
    box.innerHTML = h;
    box.querySelectorAll(".tl-item").forEach(el => el.addEventListener("click", () => el.classList.toggle("open")));
  }

  function renderSummary(s) {
    const d = s.last_decision;
    if (!d) return;
    let t = `${d.t ? hm(d.t + s.tf_sec) : ""} · ${ACT[d.action] || d.action}`;
    if (d.side) t += d.side === "buy" ? " 多" : " 空";
    if (d.entry) t += ` @${fx(d.entry)}`;
    if (d.reason) t += ` · ${d.reason}`;
    $("summaryText").textContent = t;
  }

  /* ---------------- 设置页 ---------------- */
  let cfgLoaded = false, CFG = {};

  // ---- 模型配置 & 兜底 API 实时连通状态（GET /api/llm/health） ----
  function hostOf(u) {
    return String(u || "").replace(/^https?:\/\//, "").replace(/\/v1\/?$/, "").replace(/\/$/, "");
  }
  function renderHealthBadge(id, d, label) {
    const el = $(id);
    if (!el) return;
    d = d || {};
    const host = hostOf(d.base_url);
    if (d.status === "online") {
      el.className = "health-badge ok";
      el.textContent = "🟢 " + label + "已连接" + (host ? " · " + host : "") +
        " · " + (d.latency_ms == null ? "-" : d.latency_ms + "ms");
    } else if (d.status === "offline") {
      el.className = "health-badge bad";
      el.textContent = "🔴 " + label + "已掉线 · " + (d.error || "连接失败");
    } else {
      el.className = "health-badge idle";
      el.textContent = "⚪ " + label + "未配置";
    }
    el.title = "最近检测：" + (d.checked_at || "-") + (d.url ? " · " + d.url : "");
  }
  async function refreshLlmHealth(force) {
    const badge = $("modelHealthBadge"), fbBadge = $("fallbackHealthBadge");
    if (!badge && !fbBadge) return;               // 设置页尚未渲染
    if (force && badge) { badge.className = "health-badge checking"; badge.textContent = "◌ 正在检测…"; }
    try {
      const res = await fetch("/api/llm/health" + (force ? "?force=1" : ""), { cache: "no-store" });
      const d = await res.json();
      if (!res.ok || d.ok === false) throw new Error(d.error || ("HTTP " + res.status));
      renderHealthBadge("modelHealthBadge", d.primary, "主 API ");
      renderHealthBadge("fallbackHealthBadge", d.fallback, "兜底");
      const hint = $("modelHealthHint");
      if (hint) hint.textContent = "最近检测：" + (d.checked_at || "-") +
        " · 只读监控默认不自动探测模型端点；仅设置页手动检测。";
    } catch (e) {
      renderHealthBadge("modelHealthBadge", { status: "offline", error: "状态读取失败" }, "主 API ");
      renderHealthBadge("fallbackHealthBadge", { status: "unconfigured" }, "兜底");
    }
  }

  function bindCardSummary() {
    const summary = $("cardsSummary");
    let requestId = 0;
    const load = async () => {
      const id = ++requestId;
      summary.textContent = "正在读取经验卡…";
      try {
        const response = await fetch(`/api/experience-cards`, { cache: "no-store" });
        if (!response.ok) throw new Error("经验卡请求失败");
        const data = await response.json();
        if (id !== requestId || !summary.isConnected) return;
        summary.innerHTML = `<table><caption>各市场周期经验卡库存</caption><thead><tr>
          <th scope="col">市场周期</th><th scope="col">总数</th><th scope="col">正向</th><th scope="col">负向</th><th scope="col">其他</th>
          </tr></thead><tbody>${data.cycles.map(row => `<tr>
          <th scope="row">${esc(row.cycle)}</th><td>${esc(row.total)}</td><td>${esc(row.wins)}</td><td>${esc(row.losses)}</td><td>${esc(row.other)}</td></tr>`).join("")}</tbody></table>`;
      } catch {
        if (id === requestId && summary.isConnected) summary.textContent = "读取经验卡失败，请点击刷新重试。";
      }
    };
    $("refreshCards").onclick = load;
    load();
  }

  async function loadSettings(config) {
    const current = view;
    const cfg = config || await readView('/api/config');
    if (view !== current || !cfg || !matchesView(cfg)) return;
    CFG = cfg;
    const FB = Object.assign({ base: "", model: "", has_key: false, key_mask: "", slow_sec: 60 },
      (CFG.model && CFG.model.fallback) || {});
    const isBinance = isBinanceSource(CFG.source);
    const isAssist = isAssistSource(CFG.source);
    const isFutures = CFG.source === "binance";
    const isMT5 = CFG.source === "mt5";
    const sourceHint = isFutures ? "币安合约（U 本位永续）公开行情，无需 API Key。"
      : isBinance ? "默认使用币安官方现货公共行情端点直连，无需 API Key 或代理。"
      : isMT5 ? "MT5 读取本机已登录的终端；取不到行情时不会回退到币安。"
      : "TradingView 使用匿名行情，需安装 tvDatafeed。部分品种可能延迟或不可用。";
    const symbolHint = isBinance ? `输入币安${isFutures ? "合约" : "现货"}代码（如 ${isFutures ? "XRPUSDT" : "XAUTUSDT"}）。`
      : isMT5 ? "可填 XAUUSD 自动匹配经纪商后缀；多个匹配时请填完整名称，如 XAUUSD.E。"
      : "按 交易所:品种 输入，如 OANDA:XAUUSD 或 NASDAQ:AAPL。";
    const auxDisabled = isAssist ? "" : "disabled";
    const assistSwitch = (id, name, checked, available, restriction) => available
      ? `<label class="switch"><input type="checkbox" id="${id}" aria-label="${name}" ${checked ? "checked" : ""}><span class="slider"></span></label>`
      : `<button type="button" class="switch assist-gate" id="${id}" aria-label="${name}（${restriction}）" aria-haspopup="dialog"><span class="slider" aria-hidden="true"></span></button>`;
    const sa = CFG.sources.map(([v, t]) => `<option value="${v}">${t}</option>`).join("");
    const iv = CFG.intervals.map(x => `<option value="${x}">${x}</option>`).join("");
    const symbolOptions = CFG.presets.map(x => `<option value="${esc(x)}"></option>`).join("");
    $("tab-settings").innerHTML = `
      ${activeId ? `<div class="set-hint">当前市场：${esc(sourceNames[CFG.source] || CFG.source)} · ${esc(CFG.symbol)} · ${esc(CFG.interval)}。品种和周期设置只修改此市场。</div>` : ''}
      <div class="card"><div class="card-h"><span class="card-t">ASSIST · AI 辅助数据</span>
        <span class="muted small">币安 / WEEX 可用</span></div>
        <div class="settings-item">
          <div class="set-row"><label>用订单流/期权数据辅助Ai判断</label>
            ${assistSwitch("setOF", "用订单流和期权数据辅助 AI 判断", CFG.orderflow, isAssist, isBinance ? "币安全功能" : "WEEX 仅持仓量")}</div>
          <div class="set-hint">现货和合约模式都可开启。币安数据来自同品种合约及期权接口，包括持仓量、主动买卖比、多空比和期权墙/IV；WEEX 支持持仓量（openInterest），无期权/IV，取不到的部分自动跳过。</div>
        </div>
        <div class="settings-item">
          <div class="set-row"><label>用挂单热力图/成交量分布图辅助Ai判断</label>
            ${assistSwitch("setHeatAI", "用挂单热力图和成交量分布辅助 AI 判断", CFG.heat_ai, isAssist, isBinance ? "币安全功能" : "WEEX 仅持仓量")}</div>
          <div class="set-hint">勾选后，把挂单热力图和成交量分布变成数字发给 AI：挂单墙（含已持续多久、较前 5 分钟的变化）、现价上下 1 个 ATR 内的买卖挂单量比，以及成交量分布（POC、价值区、现价位置、高/低成交量价位）。和上面的开关各管各的；图上显不显示由下面"图上显示"管。</div>
        </div>
      </div>

      <div class="card"><div class="card-h"><span class="card-t">SOURCE · 数据源</span></div>
        <div class="set-row"><label for="setSource">数据源</label><select class="sel source-control" id="setSource">${sa}</select></div>
        <div class="set-hint">${sourceHint}</div>
        ${isBinance ? `<div class="set-row settings-actions">
          <span class="set-label">还没有注册币安账号？</span>
          <a class="icon-btn source-control source-register" href="https://share.note.youdao.com/s/lzDejOv" target="_blank" rel="noopener noreferrer">注册币安账户</a>
        </div>` : ""}</div>

      <div class="card"><div class="card-h"><span class="card-t">MARKET · 品种与周期</span></div>
        <form class="set-row" id="symbolForm">
          <label for="setSym">品种</label>
          <input class="txt" id="setSym" list="symbolOptions" maxlength="${isBinance ? 20 : 64}" autocomplete="off" spellcheck="false" required style="flex:1;min-width:0">
          <datalist id="symbolOptions">${symbolOptions}</datalist>
          <button type="submit" class="icon-btn" id="applySymbol">应用并决策</button>
        </form>
        <div class="set-row"><label>当前周期</label><select class="sel w" id="setTf">${iv}</select></div>
        <div class="set-row"><label>大周期</label><span class="set-val" id="setHigh">${CFG.high_interval}（自动）</span></div>
        <div class="set-hint settings-footer">可选常用品种，也可手动${symbolHint}切换市场会结束当前模拟局。「应用并决策」可在等待区间时提前决策，通过校验后创建模拟挂单，后续触价才成交。暂停、跳过或本根已处理时不重复执行。</div></div>

      <div class="card experience-cards"><div class="card-h"><span class="card-t">CARDS · 经验卡库</span>
        <button type="button" class="icon-btn" id="refreshCards">刷新</button></div>
        <div id="cardsSummary" class="cards-summary" role="status">正在读取经验卡…</div>
      </div>

      <div class="card"><div class="card-h"><span class="card-t">MODEL · 模型</span>
        <span class="health-badge idle" id="modelHealthBadge" role="status">⚪ 检测中…</span>
        <span class="muted small">${CFG.model && CFG.model.is_custom ? "自定义" : "默认网关"}</span></div>
        <div class="set-row"><label>API URL</label>
          <input class="txt w" id="setBase" placeholder="https://.../v1" value="${esc(CFG.model ? CFG.model.base : "")}"></div>
        <div class="set-row"><label>模型名</label>
          <input class="txt w" id="setModel" placeholder="填写接口支持的型号" value="${esc(CFG.model ? CFG.model.model : "")}"></div>
        <div class="set-row"><label>API Key</label>
          <input class="txt w" id="setKey" type="password" autocomplete="off"
                 placeholder="${CFG.model && CFG.model.has_key ? esc(CFG.model.key_mask) + "（留空=不改）" : "填入你的 Key"}"></div>
        <div class="set-row settings-actions" style="flex-wrap:wrap;gap:8px">
          <span class="muted small" id="modelMsg" role="status" style="margin-left:auto"></span>
          <button class="icon-btn" id="testLlmConn" type="button">测试连接</button>
          <button class="icon-btn" id="saveModel">
            <svg viewBox="0 0 24 24"><path d="M5 13l4 4L19 7"/></svg>保存模型</button></div>
        <div class="set-hint" id="modelHealthHint">主 API 连通状态每 30 秒自动检测，也可点「测试连接」立即刷新。</div>
        <div class="set-hint settings-footer">填写 API 基础地址，不带 /chat/completions；留空使用默认接口。切换地址时请填写对应的 Key。Key 仅保存在本地，保存后下次调用生效。</div>
        <div class="set-sep"></div>
        <div class="card-h" style="margin-bottom:6px"><span class="card-t">FALLBACK · 在线兜底 API</span>
          <span class="health-badge idle" id="fallbackHealthBadge" role="status">⚪ 兜底未配置</span></div>
        <div class="set-row"><label>在线兜底 URL</label>
          <input class="txt w" id="setFbBase" placeholder="留空=不启用兜底" value="${esc(FB.base)}"></div>
        <div class="set-row"><label>兜底模型名</label>
          <input class="txt w" id="setFbModel" placeholder="如 deepseek-v4.1-flash" value="${esc(FB.model)}"></div>
        <div class="set-row"><label>兜底 Key</label>
          <input class="txt w" id="setFbKey" type="password" autocomplete="off"
                 placeholder="${FB.has_key ? esc(FB.key_mask) + "（留空=不改）" : "填入兜底 Key"}"></div>
        <div class="set-row"><label>慢切换阈值</label>
          <input class="txt w" id="setFbSlow" type="number" min="5" max="600" step="5" value="${FB.slow_sec}"></div>
        <div class="set-hint settings-footer">主模型超过该秒数仍无正文（或请求失败）时，自动切到上面的在线模型继续。</div></div>

      <div class="card"><div class="card-h"><span class="card-t">RULES · 规则参数</span></div>
        <div class="settings-item">
          <div class="set-row"><label>TP1 最小盈利</label>
            <div class="stepper"><button data-f="min_tp1_atr" data-d="-0.5">−</button>
            <b id="vMinTp1">${CFG.min_tp1_atr}</b><span>ATR</span>
            <button data-f="min_tp1_atr" data-d="0.5">+</button></div></div>
          <div class="set-hint">AI 给的 TP1 不到这么多 ATR，程序打回让它重挑，最多 ${CFG.min_tp1_retry} 次。<span id="hintTp1Pts" class="pts"></span></div>
        </div>
        <div class="settings-item">
          <div class="set-row"><label>区间宽度</label>
            <div class="stepper"><button data-f="atr_mult" data-d="-0.25">−</button>
            <b id="vAtr">${CFG.atr_mult}</b><span>ATR</span>
            <button data-f="atr_mult" data-d="0.25">+</button></div></div>
          <div class="set-hint">支撑/阻力各上下加减这么多 ATR 形成区间带。<span id="hintZonePts" class="pts"></span></div>
        </div>
        <div class="settings-item">
          <div class="set-row"><label>每侧发经验卡</label>
            <div class="stepper"><button data-f="cards_per_side" data-d="-5">−</button>
            <b id="vCards">${CFG.cards_per_side}</b><span>张</span>
            <button data-f="cards_per_side" data-d="5">+</button></div></div>
          <div class="set-hint">每次决策的正向、负向案例各自上限。新卡按动作相对不动的模拟净差分类，旧版 V2 仅按整局盈亏补充。</div>
        </div>
      </div>

      <div class="card"><div class="card-h"><span class="card-t">CHART · 图上显示</span></div>
        <div class="set-row"><label>副图显示</label>
          <select class="sel w" id="setSub">
            <option value="vol">成交量</option><option value="htf">大周期 K 线</option></select></div>
        <div class="set-hint">主图下面那一格。默认成交量；也可以换成大周期（${CFG.high_interval}）K 线看大方向。只改显示，不影响 AI。</div></div>

      <div class="card"><div class="card-h"><span class="card-t">CHART · 图上叠加</span><span class="muted small">币安 / WEEX 可用</span></div>
        <div class="settings-item">
          <div class="set-row"><label for="setHeat">挂单热力图</label>
            <label class="switch"><input type="checkbox" id="setHeat" aria-describedby="setHeatHint" ${isAssist && showHeat ? "checked" : ""} ${auxDisabled}><span class="slider"></span></label></div>
          <div class="set-hint" id="setHeatHint">画在 K 线下面。青色是买单，红色是卖单，越亮挂单越多。币安/WEEX 都不给历史挂单，从服务启动那刻起攒；只覆盖现价附近。</div>
        </div>
        <div class="settings-item">
          <div class="set-row"><label for="setVP">成交量分布</label>
            <label class="switch"><input type="checkbox" id="setVP" aria-describedby="setVPHint" ${isAssist && showVP ? "checked" : ""} ${auxDisabled}><span class="slider"></span></label></div>
          <div class="set-hint" id="setVPHint">靠右的紫色横条，近 72 小时，按 1 分钟 K 线估算。金色虚线是 POC（成交最多的价位），亮条是 70% 价值区。</div>
        </div>
      </div>

      <details class="blk"><summary>查看最近一次发给 AI 的内容</summary>
        <div style="padding:8px"><button class="icon-btn" id="traceBtn2">
          <svg viewBox="0 0 24 24"><path d="M20 12a8 8 0 1 1-2.3-5.7"/><path d="M20 4v5h-5"/></svg>加载</button>
          <div id="traceBody" class="muted small" style="margin-top:8px">点"加载"查看</div></div>
      </details>

      <div class="card"><div class="card-h"><span class="card-t">QQ 机器人通知</span>
        <span class="muted small" id="qqStatus">${(CFG.qq && CFG.qq.enabled) ? "已启用" : "未启用"}</span></div>
        <div class="set-hint" id="qqDetail">${(CFG.qq && CFG.qq.reason) ? CFG.qq.reason : "未读取到 QQ 配置"}</div>
        <div class="set-row settings-actions" style="justify-content:flex-end;flex-wrap:wrap;gap:8px">
          <button type="button" class="icon-btn" id="testQQ" ${(CFG.qq && CFG.qq.enabled) ? "" : "disabled"}>发送测试</button></div>
        <div class="set-hint" id="qqTestResult" role="status" hidden></div>
        <div class="set-hint settings-footer">通知走控制台 QQ 官方机器人（config.yaml 的 qq.app_id/app_secret + push_targets），看盘页只读展示状态。实时模拟新增或更新挂单时发送纯文本信号，不发图片。</div></div>`;

    $("setSource").value = CFG.source; $("setSym").value = CFG.symbol; $("setTf").value = CFG.interval;
    const applyMarket = async (body) => {
      const controls = [$("setSource"), $("setSym"), $("applySymbol"), $("setTf")];
      controls.forEach(el => { el.disabled = true; });
      const r = await postCfg(body);
      if (current !== view || !controls[0].isConnected) return;
      await loadSettings(r ? r.config : CFG);
    };
    $("setSource").onchange = ({ target: select }) => {
      const source = select.value;
      if (!isBinanceSource(CFG.source) || isBinanceSource(source)) return applyMarket({ source });
      const dialog = $("leaveBinanceDialog");
      $("leaveBinanceTarget").textContent = select.selectedOptions[0].textContent;
      select.value = CFG.source; // 保留原选择，取消或 Esc 均不提交设置。
      $("keepBinance").onclick = () => dialog.close();
      $("confirmLeaveBinance").onclick = () => {
        dialog.close();
        select.value = source;
        return applyMarket({ source });
      };
      dialog.showModal();
    };
    $("symbolForm").onsubmit = (e) => {
      e.preventDefault();
      if ($("applySymbol").disabled) return;
      const input = $("setSym");
      let symbol = input.value.trim();
      if (!symbol) { toast("请输入品种代码"); input.focus(); return; }
      if (!isMT5) symbol = symbol.toUpperCase();
      input.value = symbol;
      return applyMarket({ symbol, analyze_now: true });
    };
    $("setTf").onchange = () => applyMarket({ interval: $("setTf").value });
    $("tab-settings").querySelectorAll(".stepper button").forEach(b => b.onclick = async () => {
      const f = b.dataset.f, d = parseFloat(b.dataset.d);
      const cur = Number(CFG[f]) + d;
      const r = await postCfg({ [f]: cur });
      if (r) { CFG = r.config; const el = { min_tp1_atr: "vMinTp1", atr_mult: "vAtr", cards_per_side: "vCards" }[f]; if (el) $(el).textContent = CFG[f]; }
    });
    for (const [id, key, available, target, label, message] of [
      ["setOF", "orderflow", isAssist, "binance_spot", "币安现货", "此辅助使用合约和期权接口，在币安现货/合约与 WEEX 合约下均可开启；WEEX 仅持仓量。"],
      ["setHeatAI", "heat_ai", isAssist, "binance_spot", "币安现货", "挂单热力图和成交量分布需要订单簿与成交量数据，币安和 WEEX 均可。"],
    ]) {
      const control = $(id);
      if (available) {
        control.onchange = async () => {
          const r = await postCfg({ [key]: control.checked });
          if (r) CFG = r.config;
        };
      } else {
        control.onclick = () => {
          const dialog = $("binanceAssistDialog");
          $("binanceAssistTitle").textContent = "这项 AI 辅助功能仅支持币安";
          $("binanceAssistDesc").textContent = `${message} 请先切换数据源，再打开对应开关。`;
          const btn = $("switchToBinance");
          btn.textContent = `切换数据源到${label}`;
          btn.onclick = () => {
            dialog.close();
            return applyMarket({ source: target });
          };
          if (!dialog.open) dialog.showModal();
        };
      }
    }
    $("setSub").value = subMode;
    $("setSub").onchange = () => {
      subMode = $("setSub").value === "htf" ? "htf" : "vol";
      localStorage.setItem(displayKey("subMode"), subMode); applySubMode();
    };
    $("setHeat").onchange = () => {
      showHeat = $("setHeat").checked; localStorage.setItem(displayKey("showHeat"), showHeat ? "1" : "0"); applyHeatToggle();
    };
    $("setVP").onchange = () => {
      showVP = $("setVP").checked; localStorage.setItem(displayKey("showVP"), showVP ? "1" : "0"); applyHeatToggle();
    };
    $("saveModel").onclick = async () => {
      const msg = $("modelMsg"); msg.textContent = "保存中…";
      const r = await postCfg({ model: {
        base: $("setBase").value.trim(),
        model: $("setModel").value.trim(),
        key: $("setKey").value,          // 留空=后端不改
      }, fallback: {
        base: $("setFbBase").value.trim(),
        model: $("setFbModel").value.trim(),
        key: $("setFbKey").value,        // 留空=后端不改
        slow_sec: Number($("setFbSlow").value) || 60,
      }});
      if (r) {
        CFG = r.config; $("setKey").value = ""; $("setFbKey").value = "";
        const m = CFG.model || {};
        $("setKey").placeholder = m.has_key ? (m.key_mask + "（留空=不改）") : "填入你的 Key";
        const fb = m.fallback || {};
        $("setFbKey").placeholder = fb.has_key ? (fb.key_mask + "（留空=不改）") : "填入兜底 Key";
        msg.textContent = fb.enabled ? "已保存（兜底已启用）" : "已保存";
        setTimeout(() => { msg.textContent = ""; }, 2500);
        refreshLlmHealth(1);   // 地址可能刚改，立即重测主 API / 兜底
      } else { msg.textContent = ""; }
    };
    const testQQ = async () => {
      const btn = $("testQQ"), status = $("qqTestResult");
      status.hidden = false;
      btn.disabled = true;
      status.textContent = "正在发送测试消息…";
      try {
        const response = await fetch("/api/qq/test", {
          method: "POST", headers: { "content-type": "application/json" }, body: "{}",
        });
        const result = await response.json();
        status.textContent = result.ok ? "测试消息已发送，请查看 QQ 群/私聊。" : (result.error || "发送测试失败");
      } catch {
        status.textContent = "发送测试失败，请检查服务连接。";
      } finally {
        btn.disabled = !(CFG.qq && CFG.qq.enabled);
      }
    };
    $("testQQ").onclick = testQQ;
    $("testLlmConn").onclick = async () => {
      const btn = $("testLlmConn");
      btn.disabled = true; btn.textContent = "测试中…";
      try { await refreshLlmHealth(1); } finally { btn.disabled = false; btn.textContent = "测试连接"; }
    };
    $("traceBtn2").onclick = loadTrace;
    bindCardSummary();
    cfgLoaded = true;
    refreshLlmHealth();
  }
  async function postCfg(body) {
    if (mutating) return null;
    const current = view;
    try {
      const r = await (await fetch("/api/config", { method: "POST", headers: { "content-type": "application/json", ...marketHeaders() }, body: JSON.stringify(body) })).json();
      if (current !== view || !matchesView(r.config || {})) return null;
      if (!r.ok) { toast(r.error || "设置失败"); return null; }
      toast("已更新：" + (r.changed || []).join("、"));
      if (activeId) { loadState(); loadMarkets(); }
      return r;
    } catch { if (view === current) toast("设置失败"); return null; }
  }

  async function loadTrace() {
    $("traceBody").innerHTML = `<div class="muted small">加载中…</div>`;
    const current = view, t = await readView('/api/trace');
    if (current !== view || !$('traceBody')) return;
    if (!t || !t.user) { $("traceBody").innerHTML = `<div class="empty">还没有发给 AI 的内容</div>`; return; }
    const blk = (title, body, open) => `<details class="blk"${open ? " open" : ""}><summary>${title}（${(body || "").length} 字）</summary><pre>${esc(body || "（空）")}</pre></details>`;
    const nCards = (t.cards_text || "").split("[例").length - 1;
    const phase = { plan: "开局判周期", decide: "逐根决策", manual: "手动模拟决策" }[t.phase];
    const endLabels = { done: "收到 [DONE]", eof: "流结束，未收到 [DONE]", response: "收到非流式响应", error: "请求异常" };
    const diagnostics = Array.isArray(t.attempts) && t.attempts.length ? t.attempts.map(a => {
      const end = endLabels[a.termination] || "未知";
      const parsed = a.json_parsed ? "JSON 解析成功" : "未取得有效 JSON";
      return `第 ${a.attempt} 次：结束原因 ${a.finish_reason ?? "接口未提供"}（${end}）\n`
        + `思考 ${a.reasoning_chars} 字符 · 正文 ${a.content_chars} 字符 · ${parsed}`
        + (a.error_type ? ` · ${a.error_type}` : "");
    }).join("\n\n") : "本次调用没有诊断记录。";
    $("traceBody").innerHTML =
      `<div class="muted small" style="margin-bottom:8px">阶段：${esc(phase || "未知")}</div>` +
      blk("模型调用诊断", diagnostics, true) +
      blk("AI 原始输出", t.raw_output, true) +
      blk(`经验卡（${nCards} 张）`, t.cards_text) +
      blk("当前行情 + 持仓（user）", t.user) +
      blk("人设 + 全部参考资料（system）", t.system);
  }

  let toastTimer;
  function toast(msg) {
    const el = $("toast");
    el.textContent = msg; el.classList.add("show");
    clearTimeout(toastTimer); toastTimer = setTimeout(() => el.classList.remove("show"), 4000);
  }

  /* ---------------- 交互 ---------------- */
  $("tabs").addEventListener("click", e => {
    const b = e.target.closest(".tab"); if (!b) return;
    const tabs = [...document.querySelectorAll(".tab")];
    tabs.forEach(x => x.classList.toggle("active", x === b));
    $("tabThumb").style.transform = `translateX(${tabs.indexOf(b) * 100}%)`;
    document.querySelectorAll(".tab-page").forEach(x => x.classList.toggle("active", x.id === "tab-" + b.dataset.tab));
    if (b.dataset.tab === "settings") loadSettings();
    if (b.dataset.tab === "monitor") loadMonitor();
  });
  // 顶栏下拉与设置页同步
  async function reloadIfSettings() { if ($("tab-settings").classList.contains("active")) loadSettings(); }
  $("sideBtn").onclick = () => $("main").classList.toggle("no-side");
  $("h1Btn").onclick = () => $("h1Panel").classList.toggle("folded");
  $("fitBtn").onclick = () => m15.timeScale().scrollToRealTime();
  $("marketCloseBtn").onclick = async () => {
    // 安全防误触：浏览器二次确认，弹窗明确显示标的 + "确认市价全平"
    const sym = (($("weexSym") && $("weexSym").textContent) || "BTCUSDT").trim();
    if (!confirm(`确认市价全平？\n标的：${sym}\n将市价平掉 8788 模拟盘全部持仓（reduceOnly），不可撤销。`)) return;
    try {
      const res = await fetch("/api/watch/market-close", { method: "POST", cache: "no-store" });
      const d = await res.json();
      if (d.ok) {
        toast(`市价全平已受理：${d.result || "下个 tick 执行"}`);
        loadMonitor();
      } else {
        toast(`市价全平失败：${d.error || "未知错误"}`);
      }
    } catch (e) {
      toast(`市价全平请求失败：${e.message || e}`);
    }
  };
  $("liveToggleBtn").onclick = async () => {
    const ls = liveStatus;
    if (!ls || !ls.online) { toast("8787 未连接，无法切换"); return; }
    const turningOn = !ls.strategy_enabled;
    const dry = ls.dry_run === true;
    // 二次确认文案随 dry_run 动态变化；绝不修改 dry_run，仅切策略总开关。
    let msg;
    if (turningOn) {
      msg = dry
        ? "确认开启 8787 策略总开关？当前 dry_run=true，不会真实下单。"
        : "确认开启 WEEX 实盘（8787）AI 自动交易？将使用真实资金下单。";
    } else {
      msg = "确认暂停 8787 策略总开关？";
    }
    if (!confirm(msg)) return;
    try {
      const res = await fetch("/api/watch/live-toggle", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ enabled: turningOn }), cache: "no-store",
      });
      const d = await res.json();
      if (d.ok) {
        toast(`8787 策略总开关${turningOn ? "开启" : "暂停"}已受理（下个 tick 生效）`);
      } else {
        toast(`8787 开关失败：${d.error || "未知错误"}`);
      }
      loadMonitor();
    } catch (e) {
      toast(`8787 开关请求失败：${e.message || e}`);
    }
  };
  $("aiPill").onclick = async () => {
    if (!S || mutating) return;
    const current = view;
    try {
      const res = await fetch('/api/toggle', { method: 'POST', headers: marketHeaders() });
      if (!res.ok && view === current) toast('暂停或继续失败，请确认当前市场');
      if (view === current) { loadState(); if (activeId) loadMarkets(); }
    } catch { if (view === current) toast('服务未连接'); }
  };

  loadState();
  loadMonitor();
  setInterval(loadState, 1000);
  setInterval(loadMonitor, 5000);
  setInterval(loadBars, 2500);
  setInterval(loadHeat, 3000);
  // 零大模型开销：不再每 30 秒自动探测主/兜底模型端点；仅设置页手动检测。
})();
