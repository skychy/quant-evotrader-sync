/* 背景动效：神经网络（AI）+ 漂移的金融/数学公式（量化、高数）+ 极光。
   参考 AlphaMaster bg.js。尊重 prefers-reduced-motion，页面隐藏时暂停。 */
(() => {
  "use strict";
  const reduce = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  const nC = document.getElementById("neuralCanvas");
  const gC = document.getElementById("glyphCanvas");
  if (!nC || !gC) return;
  const n = nC.getContext("2d"), g = gC.getContext("2d");
  let W = 0, H = 0, DPR = 1;
  const mouse = { x: .5, y: .35, tx: .5, ty: .35 };
  let nodes = [], pulses = [], glyphs = [];

  const GLYPHS = [
    "∑", "∫", "∂", "∇", "σ", "μ", "β", "α", "λ", "ρ", "Δ", "Γ", "Θ", "∞", "√",
    "E[R]", "σ²", "dWₜ", "√t", "ln(Pₜ/Pₜ₋₁)", "N(μ,σ²)", "P(tp)", "R:R",
    "EMA₂₀", "ATR₁₄", "∮", "ℝⁿ", "argmax", "softmax", "∂L/∂θ", "e^{rt}",
    "Σxᵢ/n", "β·σ", "Var(X)", "Cov", "∫f(x)dx", "lim", "∀ε>0",
  ];
  const rand = (a, b) => a + Math.random() * (b - a);

  function build() {
    const area = W * H;
    const nc = Math.max(26, Math.min(80, Math.round(area / 24000)));
    const gc = Math.max(10, Math.min(26, Math.round(area / 75000)));
    nodes = Array.from({ length: nc }, () => {
      const depth = rand(.35, 1);
      return { x: rand(0, W), y: rand(0, H), vx: rand(-.12, .12) * depth, vy: rand(-.12, .12) * depth,
               depth, r: rand(1.1, 2.4) * depth, ph: rand(0, 6.28), ps: rand(.6, 1.6) };
    });
    glyphs = Array.from({ length: gc }, () => {
      const ch = GLYPHS[(Math.random() * GLYPHS.length) | 0];
      return { ch, x: rand(0, W), y: rand(0, H), size: ch.length > 3 ? rand(16, 30) : rand(26, 72),
               vx: rand(-.06, .06), vy: rand(-.05, .05), rot: rand(-.4, .4), vr: rand(-.0015, .0015),
               a: rand(.025, .07), p: rand(0, 6.28) };
    });
    pulses = [];
  }

  function resize() {
    W = innerWidth; H = innerHeight; DPR = Math.min(devicePixelRatio || 1, 2);
    for (const c of [nC, gC]) { c.width = W * DPR; c.height = H * DPR; c.style.width = W + "px"; c.style.height = H + "px"; }
    n.setTransform(DPR, 0, 0, DPR, 0, 0); g.setTransform(DPR, 0, 0, DPR, 0, 0);
    build();
  }

  const LINK = 160, LINK2 = LINK * LINK;
  function spawn() {
    if (reduce || pulses.length > 40 || Math.random() > .26) return;
    const a = nodes[(Math.random() * nodes.length) | 0];
    let best = null, bd = LINK2;
    for (const b of nodes) {
      if (b === a) continue;
      const d = (a.x - b.x) ** 2 + (a.y - b.y) ** 2;
      if (d < bd) { bd = d; best = b; }
    }
    if (best) pulses.push({ ax: a.x, ay: a.y, bx: best.x, by: best.y, t: 0, s: rand(.006, .016),
                            c: Math.random() < .5 ? "94,234,212" : "129,140,248" });
  }

  let last = performance.now(), running = true;
  function frame(now) {
    if (!running) return;
    const dt = Math.min(48, now - last); last = now;
    mouse.x += (mouse.tx - mouse.x) * .05; mouse.y += (mouse.ty - mouse.y) * .05;
    const px = mouse.x - .5, py = mouse.y - .5;
    drawGlyphs(dt, px, py); drawNeural(dt, now, px, py);
    requestAnimationFrame(frame);
  }

  function drawGlyphs(dt, px, py) {
    g.clearRect(0, 0, W, H); g.textAlign = "center"; g.textBaseline = "middle";
    for (const o of glyphs) {
      if (!reduce) { o.x += o.vx * dt / 16; o.y += o.vy * dt / 16; o.rot += o.vr * dt / 16; o.p += .01 * dt / 16; }
      if (o.x < -160) o.x = W + 160; if (o.x > W + 160) o.x = -160;
      if (o.y < -120) o.y = H + 120; if (o.y > H + 120) o.y = -120;
      const k = o.size / 72;
      g.save(); g.translate(o.x + px * 30 * k, o.y + py * 30 * k); g.rotate(o.rot);
      g.font = `${o.size}px "JetBrains Mono", monospace`;
      g.fillStyle = `rgba(120,190,235,${Math.max(.015, o.a + Math.sin(o.p) * .02)})`;
      g.shadowColor = "rgba(94,234,212,.45)"; g.shadowBlur = 10;
      g.fillText(o.ch, 0, 0); g.restore();
    }
  }

  function drawNeural(dt, now, px, py) {
    n.clearRect(0, 0, W, H);
    for (const o of nodes) {
      if (!reduce) { o.x += o.vx * dt / 16; o.y += o.vy * dt / 16; }
      if (o.x < 0 || o.x > W) o.vx *= -1; if (o.y < 0 || o.y > H) o.vy *= -1;
      o.x = Math.max(0, Math.min(W, o.x)); o.y = Math.max(0, Math.min(H, o.y));
    }
    for (let i = 0; i < nodes.length; i++) {
      const a = nodes[i], ax = a.x + px * 18 * a.depth, ay = a.y + py * 18 * a.depth;
      for (let j = i + 1; j < nodes.length; j++) {
        const b = nodes[j], d2 = (a.x - b.x) ** 2 + (a.y - b.y) ** 2;
        if (d2 > LINK2) continue;
        const s = 1 - Math.sqrt(d2) / LINK;
        n.beginPath(); n.moveTo(ax, ay); n.lineTo(b.x + px * 18 * b.depth, b.y + py * 18 * b.depth);
        n.strokeStyle = `rgba(94,234,212,${s * .12})`; n.lineWidth = s; n.stroke();
      }
    }
    for (const o of nodes) {
      const x = o.x + px * 18 * o.depth, y = o.y + py * 18 * o.depth;
      const br = reduce ? .7 : .55 + .45 * (.5 + .5 * Math.sin(now * .001 * o.ps + o.ph));
      const r = o.r * (.8 + br * .5);
      const grd = n.createRadialGradient(x, y, 0, x, y, r * 5);
      grd.addColorStop(0, `rgba(140,245,225,${.45 * br})`); grd.addColorStop(.4, `rgba(94,234,212,${.14 * br})`);
      grd.addColorStop(1, "rgba(94,234,212,0)");
      n.fillStyle = grd; n.beginPath(); n.arc(x, y, r * 5, 0, 6.283); n.fill();
      n.fillStyle = `rgba(200,255,245,${.7 * br})`; n.beginPath(); n.arc(x, y, r, 0, 6.283); n.fill();
    }
    spawn();
    for (let i = pulses.length - 1; i >= 0; i--) {
      const p = pulses[i]; p.t += p.s * dt / 16;
      if (p.t >= 1) { pulses.splice(i, 1); continue; }
      const x = p.ax + (p.bx - p.ax) * p.t + px * 18, y = p.ay + (p.by - p.ay) * p.t + py * 18;
      const f = Math.sin(p.t * Math.PI);
      const grd = n.createRadialGradient(x, y, 0, x, y, 7);
      grd.addColorStop(0, `rgba(${p.c},${.9 * f})`); grd.addColorStop(1, `rgba(${p.c},0)`);
      n.fillStyle = grd; n.beginPath(); n.arc(x, y, 7, 0, 6.283); n.fill();
    }
  }

  addEventListener("pointermove", e => { mouse.tx = e.clientX / W; mouse.ty = e.clientY / H; }, { passive: true });
  addEventListener("resize", () => { clearTimeout(window.__bgR); window.__bgR = setTimeout(resize, 150); });
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) running = false;
    else if (!running) { running = true; last = performance.now(); requestAnimationFrame(frame); }
  });
  resize();
  if (reduce) { drawGlyphs(16, 0, 0); drawNeural(16, performance.now(), 0, 0); }
  else requestAnimationFrame(frame);
})();
