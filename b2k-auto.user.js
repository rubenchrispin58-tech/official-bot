// ==UserScript==
// @name         B2K Auto Pocket Option (démo)
// @description  Auto-trading sur le compte DÉMO Pocket Option. Signaux aléatoires.
// @version      1.2.0
// @match        https://pocketoption.com/*
// @match        https://*.pocketoption.com/*
// @match        https://po.trade/*
// @match        https://*.po.trade/*
// @run-at       document-start
// @inject-into  page
// @grant        none
// @noframes
// ==/UserScript==
(() => {
  "use strict";
  if (window.__b2kAuto) return;
  window.__b2kAuto = true;

  const PAIRS = ["EURUSD_otc", "GBPUSD_otc", "AUDCAD_otc", "NZDCHF_otc", "GBPJPY_otc", "EURGBP_otc", "AEDCNY_otc"];
  const TIMES = [5, 15, 30, 60];
  const OPEN_TIMEOUT = 12000, RESULT_GRACE = 40000, PAUSE = 4000;

  const cfg = { pair: PAIRS[0], time: 60, stake: 1, max: 5, maxLoss: 10 };
  try { Object.assign(cfg, JSON.parse(localStorage.getItem("b2kAuto") || "{}")); } catch (_) {}
  const save = () => { try { localStorage.setItem("b2kAuto", JSON.stringify(cfg)); } catch (_) {} };

  const st = { running: false, opened: 0, wins: 0, losses: 0, ties: 0, pnl: 0, note: "En attente de Pocket Option..." };
  let current = null;           // { ws, demo, auth }
  let waitOpen = null, waitResult = null;
  const early = new Map();      // résultats arrivés avant qu'on les attende

  /* ---------- écoute de la connexion que la page ouvre elle-même ---------- */
  const seen = new WeakMap();
  const nativeSend = WebSocket.prototype.send;

  WebSocket.prototype.send = function (data) {
    try { if (/socket\.io/.test(this.url)) watch(this, data); } catch (_) {}
    return nativeSend.apply(this, arguments);
  };

  function watch(ws, data) {
    let info = seen.get(ws);
    if (!info) {
      info = { ws, demo: null, auth: null, header: null };
      seen.set(ws, info);
      ws.addEventListener("message", (e) => receive(info, e.data));
      ws.addEventListener("close", () => { if (current === info) { current = null; render(); } });
    }
    if (typeof data === "string" && data.startsWith('42["auth"')) {
      const payload = JSON.parse(data.slice(2))[1] || {};
      // La page ouvre aussi d'autres connexions (chat, événements) : seule celle du trading a isDemo.
      if (payload.isDemo == null) return;
      info.demo = Number(payload.isDemo) === 1;
      info.auth = data;
      current = info;
      if (!st.running) st.note = info.demo ? "Prêt." : "Passe sur le compte DÉMO.";
      render();
    }
  }

  function receive(info, data) {
    if (typeof data === "string") {
      const bin = data.match(/^45(\d+)-\d*(\[.*)$/s);
      if (bin) { info.header = { event: JSON.parse(bin[2])[0], need: Number(bin[1]), got: 0 }; return; }
      if (data.startsWith("42")) {
        try { const a = JSON.parse(data.slice(2).replace(/^\d+/, "")); onEvent(a[0], a[1]); } catch (_) {}
      }
      return;
    }
    const h = info.header;
    if (!h) return;
    const first = h.got++ === 0;
    if (h.got >= h.need) info.header = null;
    if (!first || !/^(successopenOrder|failopenOrder|successcloseOrder|updateClosedDeals)$/.test(h.event)) return;
    const text = data instanceof Blob ? data.text() : Promise.resolve(new TextDecoder().decode(data));
    text.then((t) => onEvent(h.event, JSON.parse(t))).catch(() => {});
  }

  function onEvent(event, p) {
    if (event === "successopenOrder" && waitOpen) {
      const d = (p && p.deal) || p || {};
      if (d.requestId == null || Number(d.requestId) === waitOpen.id) waitOpen.done(d);
    } else if (event === "failopenOrder" && waitOpen) {
      const why = (p && (p.error || p.message || p.reason)) || "refusé";
      waitOpen.fail(new Error("Ordre refusé : " + (typeof why === "string" ? why : JSON.stringify(why))));
    } else if (event === "successcloseOrder" || event === "updateClosedDeals") {
      const deals = Array.isArray(p) ? p : p && Array.isArray(p.deals) ? p.deals : [p];
      for (const d of deals) {
        if (!d || d.id == null || d.profit == null) continue;
        if (waitResult && waitResult.id === String(d.id)) waitResult.done(d);
        else { early.set(String(d.id), d); if (early.size > 200) early.delete(early.keys().next().value); }
      }
    }
  }

  /* ---------- trading ---------- */
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  const ready = () => !!current && current.demo === true && current.ws.readyState === 1;

  function waiter(id, ms, message, assign) {
    return new Promise((resolve, reject) => {
      const t = setTimeout(() => { assign(null); reject(new Error(message)); }, ms);
      const end = (fn) => (v) => { clearTimeout(t); assign(null); fn(v); };
      assign({ id, done: end(resolve), fail: end(reject) });
    });
  }

  async function trade() {
    const action = Math.random() < 0.5 ? "call" : "put";      // signal ALÉATOIRE
    const amount = cfg.stake, time = cfg.time;
    const requestId = 1e6 + Math.floor(Math.random() * 2e9);
    const opened = waiter(requestId, OPEN_TIMEOUT, "Pas de réponse à l'ouverture. Vérifie tes trades.", (w) => { waitOpen = w; });
    current.ws.send("42" + JSON.stringify(["openOrder", {
      asset: cfg.pair, amount, action, isDemo: 1, requestId, optionType: 100, time,
    }]));
    const deal = await opened;
    if (deal.id == null) throw new Error("Réponse d'ouverture illisible.");
    const id = String(deal.id);
    st.opened++;
    st.note = `${action === "call" ? "▲ ACHAT" : "▼ VENTE"} ${amount} $ en cours (${time} s)`;
    render();
    const res = early.get(id) || await waiter(id, time * 1000 + RESULT_GRACE, "Résultat non reçu. Vérifie tes trades.", (w) => { waitResult = w; });
    early.delete(id);
    let net = Number(res.profit);
    if (net === 0 && res.openPrice != null && Number(res.openPrice) !== Number(res.closePrice)) net = -amount;
    if (net > 0) st.wins++; else if (net < 0) st.losses++; else st.ties++;
    st.pnl += net;
    st.note = net > 0 ? `✅ +${net.toFixed(2)} $` : net < 0 ? `❌ ${net.toFixed(2)} $` : "➖ Égalité";
  }

  async function run() {
    Object.assign(st, { running: true, opened: 0, wins: 0, losses: 0, ties: 0, pnl: 0, note: "Démarrage..." });
    render();
    let lock = null;
    try { lock = await navigator.wakeLock.request("screen"); } catch (_) {}
    let end = "Arrêté.";
    try {
      while (st.running) {
        if (st.opened >= cfg.max) { end = "🏁 Session terminée."; break; }
        if (st.pnl <= -cfg.maxLoss) { end = "🛑 Perte maximale atteinte."; break; }
        if (!ready()) { end = "🛑 Connexion démo perdue."; break; }
        await trade();
        render();
        await sleep(PAUSE);
      }
    } catch (e) { end = "🛑 " + e.message; }
    st.running = false;
    st.note = end;
    if (lock) lock.release().catch(() => {});
    render();
  }

  /* ---------- panneau ---------- */
  const ui = {};
  function el(tag, css, text, parent) {
    const n = document.createElement(tag);
    n.style.cssText = css;
    if (text != null) n.textContent = text;
    if (parent) parent.appendChild(n);
    return n;
  }
  function build() {
    if (ui.box || !document.body) return;
    const btn = "border:0;border-radius:8px;padding:11px;font:600 15px system-ui;color:#fff;width:100%;margin-top:8px;";
    // Petite bulle déplaçable : elle ne cache plus la page. Un appui ouvre le panneau.
    ui.dot = el("div", "position:fixed;width:46px;height:46px;border-radius:50%;z-index:2147483647;background:#0e0e11;border:3px solid #9a9aa4;display:flex;align-items:center;justify-content:center;font-size:22px;box-sizing:border-box;touch-action:none;user-select:none;-webkit-user-select:none;cursor:pointer;", "🤖", document.body);
    ui.dot.id = "b2k-dot";
    ui.box = el("div", "position:fixed;left:50%;top:50%;transform:translate(-50%,-50%);width:260px;max-height:86vh;overflow:auto;z-index:2147483647;background:#0e0e11;color:#f3f3f5;border:1px solid #6b1420;border-radius:14px;padding:14px;font:14px system-ui;box-sizing:border-box;display:none;", null, document.body);
    ui.box.id = "b2k-auto";
    const place = (x, y) => {
      ui.dot.style.left = Math.min(Math.max(4, x), innerWidth - 50) + "px";
      ui.dot.style.top = Math.min(Math.max(4, y), innerHeight - 50) + "px";
    };
    let pos = null, drag = null;
    try { pos = JSON.parse(localStorage.getItem("b2kDot")); } catch (_) {}
    place(pos ? pos[0] : 6, pos ? pos[1] : innerHeight * 0.44);
    ui.dot.onpointerdown = (e) => { drag = { x: e.clientX, y: e.clientY, l: ui.dot.offsetLeft, t: ui.dot.offsetTop, moved: false }; try { ui.dot.setPointerCapture(e.pointerId); } catch (_) {} };
    ui.dot.onpointermove = (e) => {
      if (!drag) return;
      const dx = e.clientX - drag.x, dy = e.clientY - drag.y;
      if (Math.abs(dx) + Math.abs(dy) > 8) drag.moved = true;
      if (drag.moved) place(drag.l + dx, drag.t + dy);
    };
    ui.dot.onpointerup = () => {
      if (!drag) return;
      if (drag.moved) { try { localStorage.setItem("b2kDot", JSON.stringify([ui.dot.offsetLeft, ui.dot.offsetTop])); } catch (_) {} }
      else ui.box.style.display = ui.box.style.display === "none" ? "block" : "none";
      drag = null;
    };
    ui.dot.onpointercancel = () => { drag = null; };
    const head = el("div", "display:flex;justify-content:space-between;align-items:center;gap:8px;", null, ui.box);
    ui.title = el("div", "font-weight:700;", "", head);
    ui.close = el("button", "border:0;background:transparent;color:#9a9aa4;font-size:22px;padding:2px 8px;", "✕", head);
    ui.close.onclick = () => { ui.box.style.display = "none"; };
    ui.copy = el("button", btn + "background:#1d8a53;", "📋 Copier la clé pour Telegram", ui.box);
    ui.msg = el("div", "margin-top:8px;line-height:1.4;", "", ui.box);
    ui.more = el("button", btn + "background:transparent;color:#9fb0c6;padding:6px;font-weight:400;", "Trader ici, dans Safari ▾", ui.box);
    ui.body = el("div", "margin-top:4px;display:none;", null, ui.box);
    ui.more.onclick = () => { ui.body.style.display = ui.body.style.display === "none" ? "block" : "none"; };

    const row = (label, node) => {
      const r = el("label", "display:flex;justify-content:space-between;align-items:center;margin:6px 0;", label, ui.body);
      node.style.cssText = "width:112px;font:16px system-ui;padding:5px;border-radius:6px;border:1px solid #38414f;background:#0c0f14;color:#e9edf3;box-sizing:border-box;";
      r.appendChild(node);
      return node;
    };
    const select = (values, key, label) => {
      const s = document.createElement("select");
      for (const v of values) { const o = document.createElement("option"); o.value = v; o.textContent = label(v); s.appendChild(o); }
      s.value = String(cfg[key]);
      s.onchange = () => { cfg[key] = typeof values[0] === "number" ? Number(s.value) : s.value; save(); };
      return s;
    };
    const number = (key, min, max) => {
      const i = document.createElement("input");
      i.type = "number"; i.inputMode = "decimal"; i.value = cfg[key];
      i.onchange = () => { cfg[key] = Math.min(max, Math.max(min, Number(i.value) || min)); i.value = cfg[key]; save(); };
      return i;
    };
    ui.inputs = [
      row("Paire", select(PAIRS, "pair", (v) => v.replace("_otc", " OTC"))),
      row("Durée", select(TIMES, "time", (v) => v + " s")),
      row("Mise ($)", number("stake", 1, 100)),
      row("Trades", number("max", 1, 100)),
      row("Perte max ($)", number("maxLoss", 1, 1000)),
    ];
    ui.info = el("div", "margin-top:8px;line-height:1.45;white-space:pre-line;", "", ui.body);
    ui.go = el("button", btn, "", ui.body);
    ui.go.onclick = () => {
      if (st.running) { st.running = false; st.note = "Arrêt après le trade en cours..."; render(); return; }
      if (!ready()) { st.note = current ? "Passe sur le compte DÉMO." : "Pas encore connecté. Recharge la page."; render(); return; }
      run();
    };
    ui.copy.onclick = async () => {
      if (!current || !current.demo) { st.note = "Ouvre d'abord le compte DÉMO."; return render(); }
      try { await navigator.clipboard.writeText(current.auth); st.note = "✅ Clé copiée. Colle-la dans ton bot Telegram, et nulle part ailleurs."; }
      catch (_) { st.note = "Copie refusée par Safari."; }
      render();
    };
    render();
  }
  function render() {
    if (!ui.box) return;
    const ok = ready();
    ui.dot.style.borderColor = ok ? "#2fd089" : current && current.demo === false ? "#ff1f33" : "#9a9aa4";
    ui.title.textContent = `🤖 B2K · ${ok ? "🟢 Connecté (démo)" : current && current.demo === false ? "🔴 Compte réel" : "⚪ Non connecté"}`;
    ui.msg.textContent = st.note;
    ui.info.textContent = `${st.opened}/${cfg.max} trades · ${st.wins} ✅ ${st.losses} ❌\nBilan : ${st.pnl >= 0 ? "+" : ""}${st.pnl.toFixed(2)} $\nSignaux aléatoires`;
    ui.go.textContent = st.running ? "⏹ Arrêter" : "▶️ Lancer";
    ui.go.style.background = st.running ? "#b3363e" : "#1d8a53";
    for (const i of ui.inputs) i.disabled = st.running;
  }
  setInterval(() => { if (ui.box && !ui.box.isConnected && document.body) document.body.append(ui.dot, ui.box); build(); }, 1000);
})();
