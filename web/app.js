/* Muse Demo frontend — vanilla JS, no build step, CSP-safe (no inline script/style, no innerHTML). */
(function () {
  "use strict";

  const params = new URLSearchParams(location.search);
  const CFG = Object.assign(
    { apiPath: "/api/invoke", logoutPath: "/logout", mock: false },
    window.MUSE_CONFIG || {}
  );
  if (params.get("mock") === "1") CFG.mock = true;
  if (params.get("mock") === "0") CFG.mock = false;

  const KIND_LABEL = { preference: "偏好", fact: "事实", episode: "经历", explicit: "显式" };
  const KIND_ORDER = ["preference", "fact", "episode", "explicit"];
  const SOURCE_LABEL = {
    profile: "用户画像", preference: "偏好", fact: "事实", episode: "经历",
    explicit: "显式记忆", goal: "目标", recent_turns: "近期对话",
  };
  const SUGGESTIONS = [
    "我在杭州，不吃辣，下个月想跑半马",
    "周末推荐个吃饭的地方",
    "忘掉我不吃辣",
    "帮我看下我的《训练计划》文档",
  ];

  // ---------- DOM helpers (never innerHTML) ----------
  const $ = (id) => document.getElementById(id);
  function el(tag, attrs, ...children) {
    const n = document.createElement(tag);
    if (attrs) {
      for (const [k, v] of Object.entries(attrs)) {
        if (v == null || v === false) continue;
        if (k === "class") n.className = v;
        else if (k === "text") n.textContent = v;
        else if (k.startsWith("on") && typeof v === "function") n.addEventListener(k.slice(2), v);
        else n.setAttribute(k, v === true ? "" : String(v));
      }
    }
    for (const c of children.flat()) {
      if (c == null || c === false) continue;
      n.appendChild(typeof c === "string" ? document.createTextNode(c) : c);
    }
    return n;
  }
  function clear(n) { while (n.firstChild) n.removeChild(n.firstChild); }
  function fmtTime(v) {
    if (!v) return "";
    const d = typeof v === "number" ? new Date(v < 1e12 ? v * 1000 : v) : new Date(v);
    if (isNaN(d)) return String(v);
    const pad = (x) => String(x).padStart(2, "0");
    return `${d.getMonth() + 1}/${d.getDate()} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
  }
  function fmtClock(v) {
    if (!v) return "";
    const d = new Date(v);
    if (isNaN(d)) return String(v);
    const pad = (x) => String(x).padStart(2, "0");
    return `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
  }
  let toastTimer;
  function toast(msg) {
    const t = $("toast");
    t.textContent = msg; t.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { t.hidden = true; }, 2600);
  }
  function confirmDialog(text) {
    return new Promise((resolve) => {
      const m = $("modal");
      $("modal-text").textContent = text;
      m.hidden = false;
      const done = (v) => {
        m.hidden = true;
        $("modal-ok").removeEventListener("click", ok);
        $("modal-cancel").removeEventListener("click", cancel);
        resolve(v);
      };
      const ok = () => done(true);
      const cancel = () => done(false);
      $("modal-ok").addEventListener("click", ok);
      $("modal-cancel").addEventListener("click", cancel);
    });
  }

  // ---------- Safe mini markdown -> DOM ----------
  function inline(text) {
    // **bold** and `code`; everything else as text nodes.
    const out = [];
    const re = /(\*\*([^*]+)\*\*|`([^`]+)`)/g;
    let last = 0, m;
    while ((m = re.exec(text))) {
      if (m.index > last) out.push(document.createTextNode(text.slice(last, m.index)));
      if (m[2] != null) out.push(el("strong", { text: m[2] }));
      else out.push(el("code", { text: m[3] }));
      last = re.lastIndex;
    }
    if (last < text.length) out.push(document.createTextNode(text.slice(last)));
    return out;
  }
  function renderMarkdown(src) {
    const frag = document.createDocumentFragment();
    const lines = String(src).replace(/\r/g, "").split("\n");
    let para = [], list = null, listType = null;
    const flushPara = () => {
      if (!para.length) return;
      const p = el("p");
      para.forEach((l, i) => { if (i) p.appendChild(el("br")); inline(l).forEach((x) => p.appendChild(x)); });
      frag.appendChild(p); para = [];
    };
    const flushList = () => { if (list) frag.appendChild(list); list = null; listType = null; };
    for (const raw of lines) {
      const line = raw.trimEnd();
      const ul = /^\s*[-*•]\s+(.*)$/.exec(line);
      const ol = /^\s*\d+[.)]\s+(.*)$/.exec(line);
      const h = /^#{1,6}\s+(.*)$/.exec(line);
      if (ul || ol) {
        flushPara();
        const t = ul ? "ul" : "ol";
        if (listType !== t) { flushList(); list = el(t); listType = t; }
        list.appendChild(el("li", null, inline((ul || ol)[1])));
      } else if (h) {
        flushPara(); flushList();
        frag.appendChild(el("p", null, el("strong", null, inline(h[1]))));
      } else if (!line.trim()) {
        flushPara(); flushList();
      } else {
        flushList(); para.push(line);
      }
    }
    flushPara(); flushList();
    return frag;
  }

  // ---------- API ----------
  function newSessionId() {
    const hex = Array.from(crypto.getRandomValues(new Uint8Array(4)), (b) => b.toString(16).padStart(2, "0")).join("");
    return "chat-" + crypto.randomUUID() + hex; // 49 chars
  }

  function reloginGuard() {
    // Avoid reload loops: at most one forced reload per 15s.
    const k = "muse:lastReload";
    const last = Number(sessionStorage.getItem(k) || 0);
    if (Date.now() - last > 15000) {
      sessionStorage.setItem(k, String(Date.now()));
      location.reload();
    } else {
      showAuthBanner();
    }
  }
  // Visible, persistent notice instead of silently empty panels when a reload was suppressed.
  function showAuthBanner() {
    if ($("auth-banner")) return;
    document.body.appendChild(el("button", { id: "auth-banner", class: "auth-banner", type: "button",
      onclick: () => location.reload() }, "登录状态已过期，点击刷新"));
  }

  class AuthError extends Error {}

  const isRedirect = (res) => res.type === "opaqueredirect" || res.redirected || (res.status >= 300 && res.status < 400);

  async function rawCall(action, payload, sid) {
    const opts = () => ({
      method: "POST",
      credentials: "same-origin",
      redirect: "manual",
      headers: {
        "Content-Type": "application/json",
        "X-Amzn-Bedrock-AgentCore-Runtime-Session-Id": sid,
      },
      body: JSON.stringify(Object.assign({ action }, payload || {})),
    });
    const once = async () => {
      try {
        return CFG.mock ? await window.MuseMockApi.fetch(CFG.apiPath, opts()) : await fetch(CFG.apiPath, opts());
      } catch (e) {
        throw new Error("网络错误：" + (e && e.message ? e.message : e));
      }
    };
    let res = await once();
    // Expired tokens: the edge refreshes them and answers 307 Location:/api/invoke + Set-Cookie.
    // With redirect:"manual" the browser has already stored the new cookies but does not follow,
    // so re-send the same request once before treating it as a real auth failure.
    if (isRedirect(res)) res = await once();
    if (isRedirect(res) || res.status === 401 || res.status === 403) {
      reloginGuard();
      throw new AuthError("需要重新登录");
    }
    if (!res.ok) {
      let msg = "HTTP " + res.status;
      try { const t = await res.text(); if (t) msg += "：" + t.slice(0, 200); } catch (_) { /* ignore */ }
      throw new Error(msg);
    }
    return res;
  }

  // Incremental SSE parser over a fetch Response body.
  async function* sseEvents(res) {
    const ct = res.headers.get("content-type") || "";
    if (!ct.includes("text/event-stream")) {
      const t = await res.text();
      try { yield JSON.parse(t); } catch (_) { if (t) yield { type: "delta", text: t }; }
      return;
    }
    const reader = res.body.getReader();
    const dec = new TextDecoder();
    let buf = "";
    let dataLines = [];
    const emit = function* () {
      if (!dataLines.length) return;
      const data = dataLines.join("\n"); dataLines = [];
      if (data === "[DONE]") return;
      try {
        let v = JSON.parse(data);
        if (typeof v === "string") { try { v = JSON.parse(v); } catch (_) { v = { type: "delta", text: v }; } }
        yield v;
      } catch (_) { yield { type: "delta", text: data }; }
    };
    for (;;) {
      const { value, done } = await reader.read();
      if (done) break;
      buf += dec.decode(value, { stream: true });
      let idx;
      while ((idx = buf.indexOf("\n")) >= 0) {
        const line = buf.slice(0, idx).replace(/\r$/, "");
        buf = buf.slice(idx + 1);
        if (line === "") { yield* emit(); continue; }
        if (line.startsWith(":")) continue;
        if (line.startsWith("data:")) dataLines.push(line.slice(5).replace(/^ /, ""));
      }
    }
    buf += dec.decode();
    if (buf.startsWith("data:")) dataLines.push(buf.slice(5).replace(/^ /, ""));
    yield* emit();
  }

  async function call(action, payload, sid) {
    const res = await rawCall(action, payload, sid || state.currentSid || state.utilSid);
    const ct = res.headers.get("content-type") || "";
    if (ct.includes("text/event-stream")) {
      for await (const ev of sseEvents(res)) return ev; // first event is the result
      return {};
    }
    const t = await res.text();
    let v = t ? JSON.parse(t) : {};
    if (typeof v === "string") { try { v = JSON.parse(v); } catch (_) { /* keep */ } }
    if (v && v.error && !v.ok && action !== "isolation_probe") throw new Error(String(v.error));
    return v;
  }

  // ---------- State ----------
  const state = {
    me: null,
    utilSid: newSessionId(),
    store: null,          // {main: sid, side: [{sid, title, created}], titles: {sid: title}}
    currentSid: null,
    histories: {},        // sid -> [{role, node, view?}] (view keeps that turn's context events)
    loading: {},          // sid -> true while get_history is in flight
    restored: {},         // sid -> true once get_history succeeded (or the chat was used locally)
    pastChats: [],
    busy: false,
    ctxView: null,        // assistant view whose context is shown in the Context tab
    memories: { records: [], profile: {}, goals: [] },
  };
  function clearMuseKeys(match) {
    try {
      const keys = [];
      for (let i = 0; i < localStorage.length; i++) {
        const k = localStorage.key(i);
        if (k && k.startsWith("muse:") && (!match || match(k))) keys.push(k);
      }
      keys.forEach((k) => localStorage.removeItem(k));
    } catch (_) { /* ignore */ }
  }
  function displayName(me) {
    if (!me) return "";
    return me.display_name || (me.email ? String(me.email).split("@")[0] : "");
  }
  function storeKey() { return "muse:chats:" + (state.me ? state.me.actor_id : "anon"); }
  function loadStore() {
    let s = null;
    try { s = JSON.parse(localStorage.getItem(storeKey()) || "null"); } catch (_) { s = null; }
    if (!s || typeof s.main !== "string" || s.main.length < 33) s = { main: newSessionId(), side: [], titles: {} };
    s.side = Array.isArray(s.side) ? s.side.filter((x) => x && typeof x.sid === "string" && x.sid.length >= 33) : [];
    s.titles = s.titles || {};
    state.store = s; saveStore();
  }
  function currentKey() { return "muse:current:" + (state.me ? state.me.actor_id : "anon"); }
  function isKnownChat(sid) {
    return !!sid && (sid === state.store.main || state.store.side.some((x) => x.sid === sid) ||
      state.pastChats.some((c) => c.session_id === sid));
  }
  function saveStore() { try { localStorage.setItem(storeKey(), JSON.stringify(state.store)); } catch (_) { /* ignore */ } }
  function titleOf(sid) {
    if (sid === state.store.main) return "主对话";
    const side = state.store.side.find((x) => x.sid === sid);
    if (side) return side.title;
    const past = state.pastChats.find((x) => x.session_id === sid);
    return (past && past.title) || state.store.titles[sid] || "历史会话";
  }

  // ---------- Sidebar ----------
  function chatItem(sid, title, sub) {
    return el("li", {
      class: "chat-item" + (sid === state.currentSid ? " active" : ""),
      "data-sid": sid, tabindex: "0", title: sid,
      onclick: () => switchChat(sid),
      onkeydown: (e) => { if (e.key === "Enter") switchChat(sid); },
    }, el("span", { class: "ci-title", text: title }), el("span", { class: "ci-sub", text: sub }));
  }
  function renderSidebar() {
    const local = $("chat-list-local"); clear(local);
    local.appendChild(chatItem(state.store.main, "主对话", state.store.main.slice(0, 18) + "…"));
    for (const s of state.store.side) local.appendChild(chatItem(s.sid, s.title, s.sid.slice(0, 18) + "…"));
    const past = $("chat-list-past"); clear(past);
    const known = new Set([state.store.main, ...state.store.side.map((x) => x.sid)]);
    const rows = state.pastChats.filter((c) => !known.has(c.session_id));
    if (!rows.length) past.appendChild(el("li", { class: "empty", text: "暂无其他历史会话" }));
    for (const c of rows) past.appendChild(chatItem(c.session_id, c.title || "未命名会话", fmtTime(c.updated_at) || c.session_id.slice(0, 18)));
  }
  async function refreshChats() {
    try {
      const r = await call("list_chats", {}, state.utilSid);
      state.pastChats = Array.isArray(r.chats) ? r.chats.filter((c) => c && c.session_id) : [];
      state.pastChats.sort((a, b) => String(b.updated_at || "").localeCompare(String(a.updated_at || "")));
    } catch (e) {
      if (!(e instanceof AuthError)) toast("加载历史会话失败：" + e.message);
    }
    renderSidebar();
  }
  function newSideChat() {
    const sid = newSessionId();
    const n = state.store.side.length + 1;
    state.store.side.push({ sid, title: "侧对话 " + n, created: Date.now() });
    saveStore();
    state.restored[sid] = true; // brand-new chat: nothing to restore, never block sending on a history load
    switchChat(sid);
  }
  function switchChat(sid) {
    if (state.busy) { toast("请等待当前回复完成"); return; }
    state.currentSid = sid;
    try { localStorage.setItem(currentKey(), sid); } catch (_) { /* ignore */ }
    $("chat-title").textContent = titleOf(sid);
    $("chat-sid").textContent = "session: " + sid;
    renderSidebar();
    renderHistory();
    if (!history().length && !state.restored[sid] && !state.loading[sid]) loadHistory(sid);
  }

  // ---------- History restore (AgentCore Memory short-term events via get_history) ----------
  function toolChips(tools) {
    const chips = el("div", { class: "chips" });
    for (const t of tools || []) {
      chips.appendChild(el("span", { class: "chip done" },
        el("span", { class: "chip-name", text: t.name || "tool" }), el("span", { class: "chip-sum", text: t.summary || "完成" })));
    }
    chips.hidden = !(tools && tools.length);
    return chips;
  }
  async function loadHistory(sid) {
    state.loading[sid] = true;
    if (state.currentSid === sid) renderHistory();
    try {
      const r = await call("get_history", {}, sid);
      const msgs = Array.isArray(r.messages) ? r.messages : [];
      const h = (state.histories[sid] = state.histories[sid] || []);
      if (!h.length && msgs.length) {
        h.push({ role: "note", node: el("div", { class: "restore-note", text: `已从云端短期记忆恢复 ${msgs.length} 条消息` }) });
        for (const m of msgs) {
          if (m.role === "user") {
            h.push({ role: "user", node: el("div", { class: "msg user restored", title: fmtTime(m.timestamp) }, el("div", { class: "bubble", text: m.text || "" })) });
          } else {
            const bubble = el("div", { class: "bubble" });
            if (m.text) bubble.appendChild(renderMarkdown(m.text));
            const node = el("div", { class: "msg assistant restored", title: fmtTime(m.timestamp) }, toolChips(m.tools));
            if (m.text) node.appendChild(bubble);
            h.push({ role: "assistant", node });
          }
        }
      }
      state.restored[sid] = true;
    } catch (e) {
      if (!(e instanceof AuthError)) toast("恢复历史消息失败：" + e.message);
    } finally {
      delete state.loading[sid];
      if (state.currentSid === sid) { renderHistory(); loadPreview(sid); }
    }
  }
  // What the next turn of this chat would inject (read-only, no model call); a real turn's
  // `context` event replaces it.
  async function loadPreview(sid) {
    try {
      const ev = await call("preview_context", {}, sid);
      if (!ev || !Array.isArray(ev.blocks)) return;
      if (state.busy || state.currentSid !== sid || (state.ctxView && !state.ctxView.preview && state.ctxView.sid === sid)) return;
      state.ctxView = { sid, preview: true, context: ev, after: null };
      renderContext();
    } catch (e) {
      if (!(e instanceof AuthError)) toast("加载上下文预览失败：" + e.message);
    }
  }

  // ---------- Chat rendering ----------
  function history() { return (state.histories[state.currentSid] = state.histories[state.currentSid] || []); }
  function renderHistory() {
    const box = $("messages"); clear(box);
    const h = history();
    if (!h.length && state.loading[state.currentSid]) {
      box.appendChild(el("div", { class: "welcome loading" },
        el("span", { class: "typing", text: "正在从云端短期记忆恢复消息" })));
    } else if (!h.length) {
      const isKnown = state.pastChats.some((c) => c.session_id === state.currentSid) &&
        state.currentSid !== state.store.main && !state.store.side.some((x) => x.sid === state.currentSid);
      box.appendChild(el("div", { class: "welcome" },
        el("h2", { text: isKnown ? "继续这个历史会话" : "你好" + (displayName(state.me) ? "，" + displayName(state.me) : "") }),
        el("p", { text: isKnown
          ? "云端短期记忆中暂无可恢复的消息；继续发送消息，Muse 会沿用该会话的短期记忆。"
          : "我是 Muse，你的个人助理。我会记住你的偏好与目标，所有记忆只属于你，并可随时在右侧查看和删除。" })));
    }
    for (const m of h) box.appendChild(m.node);
    renderSuggestions();
    box.scrollTop = box.scrollHeight;
  }
  function renderSuggestions() {
    const s = $("suggestions"); clear(s);
    if (history().length > 2) return;
    for (const t of SUGGESTIONS) {
      s.appendChild(el("button", { class: "suggestion", type: "button", onclick: () => { $("input").value = t; send(); } }, t));
    }
  }
  function addUserMsg(text) {
    const node = el("div", { class: "msg user" }, el("div", { class: "bubble", text }));
    history().push({ role: "user", node });
    return node;
  }
  function addAssistantMsg() {
    const chips = el("div", { class: "chips" });
    chips.hidden = true;
    const bubble = el("div", { class: "bubble" }, el("span", { class: "typing", text: "正在思考" }), el("span", { class: "cursor" }));
    const extras = el("div", { class: "chips" });
    const meta = el("div", { class: "chips" });
    const node = el("div", { class: "msg assistant" }, meta, chips, bubble, extras);
    const view = { node, chips, bubble, extras, meta, text: "", tools: {}, context: null, after: null };
    history().push({ role: "assistant", node, view });
    return view;
  }
  function scrollDown() { const b = $("messages"); b.scrollTop = b.scrollHeight; }

  // ---------- Google 3LO (AgentCore Identity USER_FEDERATION) ----------
  // The card saves {session_uri, sid} in localStorage; oauth-callback.html (opened by the AgentCore redirect
  // after Google consent, ?session_id=<sessionUri>) calls complete_oauth and writes OAUTH_DONE_KEY, which this
  // tab sees via the "storage" event. "我已完成授权" is the manual fallback (same complete_oauth call).
  const OAUTH_PENDING_KEY = "muse:oauth:pending";
  const OAUTH_DONE_KEY = "muse:oauth:done";
  const authCards = [];
  function sessionUriOf(ev) {
    let s = ev.session_uri || "";
    try { if (!s && ev.url) s = new URL(ev.url).searchParams.get("request_uri") || ""; } catch (_) { /* ignore */ }
    return s;
  }
  function markAuthDone(sessionUri) {
    authCards.forEach((c) => {
      if (c.done || (sessionUri && c.sessionUri && c.sessionUri !== sessionUri)) return;
      c.done = true;
      c.card.classList.add("ok");
      c.status.textContent = "授权完成。点击“重试”，Muse 会用你自己的 Google 令牌读取文档。";
      c.retry.classList.replace("btn-outline", "btn-primary");
    });
  }
  window.addEventListener("storage", (e) => {
    if (e.key !== OAUTH_DONE_KEY || !e.newValue) return;
    try { markAuthDone(JSON.parse(e.newValue).session_uri || ""); } catch (_) { /* ignore */ }
  });

  function renderAuthCard(ev, view) {
    const sessionUri = sessionUriOf(ev);
    const prompt = view.prompt || "";
    try {
      localStorage.setItem(OAUTH_PENDING_KEY, JSON.stringify({ session_uri: sessionUri, sid: view.sid, ts: Date.now() }));
    } catch (_) { /* ignore */ }
    const status = el("div", { class: "ctx-meta", text: "点击“去授权”在新标签页完成 Google 授权（10 分钟内有效），完成后回到这里点“重试”。" });
    const retry = el("button", { class: "btn btn-outline btn-sm", type: "button", onclick: () => {
      if (state.busy) { toast("请等待当前回复结束"); return; }
      if (!prompt) { toast("请重新发送刚才的请求"); return; }
      if (state.currentSid !== view.sid) { toast("请回到发起授权的对话再重试"); return; }
      $("input").value = prompt;
      send();
    } }, "重试");
    const card = el("div", { class: "auth-card" },
      el("div", { class: "auth-title", text: "需要授权 " + (ev.provider === "google" ? "Google Docs" : (ev.provider || "第三方服务")) }),
      el("div", { class: "ctx-meta", text: "Muse 只申请只读权限，读取你自己 Drive 里的文档。令牌由 AgentCore Identity Token Vault 按用户保存，浏览器和 Agent 代码都看不到。" }),
      el("div", { class: "auth-actions" },
        el("button", { class: "btn btn-primary btn-sm", type: "button", onclick: () => {
          if (!/^https?:\/\//i.test(ev.url || "")) { toast("授权链接无效"); return; }
          window.open(ev.url, "_blank", "noopener,noreferrer");
          status.textContent = "已在新标签页打开授权页。完成后那个页面会显示“授权完成”，这里会自动更新。";
        } }, "去授权"),
        retry,
        el("button", { class: "btn btn-ghost btn-sm", type: "button", onclick: async (e) => {
          const btn = e.currentTarget; btn.disabled = true;
          try {
            const r = await call("complete_oauth", { session_uri: sessionUri || ev.url || "" }, view.sid);
            if (r.ok) markAuthDone(sessionUri);
            else { status.textContent = "尚未完成授权（或回调页已经完成过）。可以直接点“重试”。"; btn.disabled = false; }
          } catch (err) { status.textContent = "确认失败：" + err.message; btn.disabled = false; }
        } }, "我已完成授权")),
      status);
    authCards.push({ card, status, retry, sessionUri, done: false });
    view.extras.appendChild(card);
  }

  function handleEvent(ev, view) {
    if (!ev || typeof ev !== "object") return;
    switch (ev.type) {
      case "context": {
        view.context = ev;
        state.ctxView = view;
        renderContext();
        const total = (ev.blocks || []).reduce((a, b) => a + (Number(b.count) || 0), 0);
        const open = () => showTurnContext(view);
        view.meta.appendChild(el("button", { class: "ctx-chip", type: "button", onclick: open },
          `◎ 注入 ${total} 条上下文 · 检索 ${ev.retrieval_ms ?? "?"} ms`));
        view.meta.appendChild(el("button", { class: "ctx-link", type: "button", onclick: open }, "查看本轮上下文"));
        if (!$("pane-context").classList.contains("active")) $("context-dot").hidden = false;
        break;
      }
      case "context_after": {
        view.after = ev;
        if (state.ctxView === view) renderContext({ flash: true });
        break;
      }
      case "tool": {
        view.chips.hidden = false;
        const key = ev.name || "tool";
        let chip = view.tools[key];
        if (!chip || (ev.status === "start" && chip.classList.contains("done"))) {
          chip = el("span", { class: "chip" }, el("span", { class: "chip-name", text: key }), el("span", { class: "chip-sum" }));
          view.tools[key] = chip; view.chips.appendChild(chip);
        }
        chip.classList.toggle("running", ev.status !== "end");
        chip.classList.toggle("done", ev.status === "end");
        chip.querySelector(".chip-sum").textContent = ev.summary || (ev.status === "end" ? "完成" : "调用中…");
        if (ev.status === "end" && /memor|remember|forget/i.test(key)) scheduleMemoryRefresh(800);
        break;
      }
      case "delta": {
        view.text += ev.text || "";
        clear(view.bubble);
        view.bubble.appendChild(renderMarkdown(view.text));
        view.bubble.appendChild(el("span", { class: "cursor" }));
        break;
      }
      case "memory_instant": {
        // user-input hook: durable items extracted from this message and stored right away
        const items = (ev.items || []).filter((i) => i && i.text);
        if (!items.length) break;
        const label = { preference: "偏好", fact: "事实" };
        for (const it of items) {
          view.extras.appendChild(el("div", { class: "instant-mem" + (it.skipped ? " known" : "") },
            el("span", { class: "instant-icon", text: it.skipped ? "✓" : "⚡" }),
            el("span", { text: it.skipped ? `已有相同记忆：${it.text}` : `已即时记下（${label[it.kind] || it.kind}）：${it.text}` })));
        }
        scheduleMemoryRefresh(300);
        break;
      }
      case "auth_required": renderAuthCard(ev, view); break;
      case "error":
        view.extras.appendChild(el("div", { class: "notice error", text: "出错了：" + (ev.message || "未知错误") }));
        break;
      case "done": break;
      default: break;
    }
    scrollDown();
  }

  async function send() {
    const input = $("input");
    const text = input.value.trim();
    if (!text || state.busy) return;
    if (state.loading[state.currentSid]) { toast("正在恢复历史消息，请稍候"); return; }
    input.value = "";
    state.busy = true; $("send-btn").disabled = true;
    const sid = state.currentSid;
    state.restored[sid] = true; // local messages now exist; never overwrite them with a restore
    if (history().length === 0) $("messages").textContent = "";
    $("messages").appendChild(addUserMsg(text));
    const view = addAssistantMsg(); view.sid = sid; view.prompt = text;
    $("messages").appendChild(view.node);
    renderSuggestions();
    scrollDown();
    let sawDone = false, sawError = false;
    try {
      const res = await rawCall("chat", { message: text }, sid);
      for await (const ev of sseEvents(res)) {
        if (ev.type === "done") sawDone = true;
        if (ev.type === "error") sawError = true;
        handleEvent(ev, view);
      }
      if (!sawDone && !sawError && !view.text) handleEvent({ type: "error", message: "响应意外中断" }, view);
    } catch (e) {
      if (!(e instanceof AuthError)) handleEvent({ type: "error", message: e.message }, view);
    } finally {
      const cursor = view.bubble.querySelector(".cursor"); if (cursor) cursor.remove();
      const typing = view.bubble.querySelector(".typing");
      if (typing) { if (view.text) typing.remove(); else view.bubble.remove(); }
      state.busy = false; $("send-btn").disabled = false;
      input.focus();
      if (!state.store.titles[sid]) { state.store.titles[sid] = text.slice(0, 20); saveStore(); }
      scheduleMemoryRefresh(1500);
      // Managed long-term extraction is async (measured ~60–70 s): poll a few times and show a hint.
      startExtractionPolling();
      setTimeout(refreshChats, 1200);
    }
  }

  // ---------- Memory panel ----------
  let memTimer = null;
  let pollTimers = [];
  function startExtractionPolling() {
    pollTimers.forEach(clearTimeout);
    const steps = CFG.mock ? [3000, 6000] : [30000, 60000, 90000, 120000];
    const hint = $("extract-hint");
    if (hint) { hint.hidden = false; hint.textContent = "正在从对话中抽取长期记忆（通常约 1 分钟），面板会自动刷新…"; }
    pollTimers = steps.map((ms, i) => setTimeout(async () => {
      await refreshMemories();
      if (i === steps.length - 1 && hint) hint.hidden = true;
    }, ms));
  }
  function scheduleMemoryRefresh(ms) { clearTimeout(memTimer); memTimer = setTimeout(refreshMemories, ms); }
  async function refreshMemories() {
    const btn = $("refresh-memories"); btn.disabled = true;
    try {
      const r = await call("list_memories", {}, state.utilSid);
      state.memories = { records: r.records || [], profile: r.profile || {}, goals: r.goals || [] };
      renderMemories();
    } catch (e) {
      if (!(e instanceof AuthError)) toast("加载记忆失败：" + e.message);
    } finally { btn.disabled = false; }
  }
  function renderMemories() {
    const { records, profile, goals } = state.memories;
    // profile
    const pb = $("profile-box"); clear(pb);
    pb.appendChild(el("div", { class: "sub-title", text: "用户画像（DynamoDB）" }));
    const entries = Object.entries(profile || {}).filter(([k]) => !["actor_id", "item"].includes(k));
    if (!entries.length) pb.appendChild(el("div", { class: "empty", text: "暂无画像信息" }));
    else {
      const kv = el("div", { class: "kv" });
      const label = { nickname: "昵称", name: "姓名", city: "城市", timezone: "时区", language: "语言", updated_at: "更新时间" };
      for (const [k, v] of entries) {
        kv.appendChild(el("span", { class: "k", text: label[k] || k }));
        kv.appendChild(el("span", { text: k.endsWith("_at") ? fmtTime(v) : (typeof v === "object" ? JSON.stringify(v) : String(v)) }));
      }
      pb.appendChild(kv);
    }
    // goals
    const gb = $("goals-box"); clear(gb);
    gb.appendChild(el("div", { class: "sub-title", text: "目标" }));
    if (!goals.length) gb.appendChild(el("div", { class: "empty", text: "暂无目标，试着告诉 Muse 你想达成什么" }));
    const statusLabel = { active: "进行中", done: "已完成", completed: "已完成", paused: "已暂停" };
    for (const g of goals) {
      let p = Number(g.progress) || 0; if (p <= 1) p = p * 100;
      p = Math.max(0, Math.min(100, Math.round(p)));
      const bar = el("progress", { max: "100", value: String(p) });
      gb.appendChild(el("div", { class: "goal" },
        el("div", { class: "goal-row" }, el("span", { text: g.title || g.goal_id }),
          el("span", { class: "goal-status", text: `${statusLabel[g.status] || g.status || ""} · ${p}%` })),
        bar));
    }
    // records
    const box = $("memory-groups"); clear(box);
    if (!records.length) { box.appendChild(el("div", { class: "empty", text: "还没有长期记忆。和 Muse 聊聊你自己吧。" })); return; }
    const groups = {};
    for (const r of records) (groups[r.kind] = groups[r.kind] || []).push(r);
    const kinds = KIND_ORDER.concat(Object.keys(groups).filter((k) => !KIND_ORDER.includes(k)));
    for (const k of kinds) {
      const list = groups[k]; if (!list || !list.length) continue;
      list.sort((a, b) => String(b.created_at || "").localeCompare(String(a.created_at || "")));
      const g = el("div", { class: "mem-group", "data-kind": k },
        el("div", { class: "mem-group-head" }, el("span", { class: "kind-dot kind-" + k }),
          el("span", { text: KIND_LABEL[k] || k }), el("span", { class: "count", text: String(list.length) })));
      for (const r of list) {
        g.appendChild(el("div", { class: "mem-item", "data-id": r.id },
          el("div", { class: "mem-body" },
            el("div", { class: "mem-text", text: r.text }),
            el("div", { class: "mem-meta", text: r.instant
              ? `⚡ 即时记忆（用户输入 hook）· 长期抽取完成后由托管记录替代 · ${fmtTime(r.created_at)}`
              : `${fmtTime(r.created_at)} · ${r.namespace || ""}` })),
          el("button", { class: "icon-btn mem-del", type: "button", title: "删除", "aria-label": "删除记忆",
            onclick: () => deleteMemory(r) }, "✕")));
      }
      box.appendChild(g);
    }
  }
  async function deleteMemory(r) {
    const ok = await confirmDialog(`确定删除这条记忆吗？\n“${r.text}”`);
    if (!ok) return;
    try {
      const res = await call("delete_memory", { record_id: r.id }, state.utilSid);
      if (res.ok === false) throw new Error(res.error || "删除被拒绝");
      state.memories.records = state.memories.records.filter((x) => x.id !== r.id);
      renderMemories();
      toast("已删除");
    } catch (e) { if (!(e instanceof AuthError)) toast("删除失败：" + e.message); }
  }
  async function remember(ev) {
    ev.preventDefault();
    const input = $("remember-input");
    const text = input.value.trim(); if (!text) return;
    input.disabled = true;
    try {
      const r = await call("remember", { text }, state.utilSid);
      if (r.ok === false) throw new Error(r.error || "写入失败");
      input.value = "";
      toast("已记住");
      await refreshMemories();
    } catch (e) { if (!(e instanceof AuthError)) toast("记住失败：" + e.message); }
    finally { input.disabled = false; input.focus(); }
  }

  // ---------- Context inspector ----------
  function showTurnContext(view) {
    state.ctxView = view;
    renderContext();
    showTab("context");
  }
  function ctxBlock(b) {
    const items = Array.isArray(b.items) ? b.items : [];
    const cnt = Number(b.count) || items.length;
    return el("div", { class: "ctx-block", "data-source": b.source },
      el("div", { class: "ctx-head" },
        el("span", { class: "ctx-src" }, el("span", { class: "kind-dot kind-" + b.source }),
          SOURCE_LABEL[b.source] || b.source, el("code", { text: b.source })),
        el("span", { class: "badge", text: cnt + " 条" })),
      items.length ? el("ul", { class: "ctx-items" }, items.map((t) => el("li", { text: String(t) })))
        : el("div", { class: "ctx-zero", text: "（空）" }));
  }
  function renderContext(opts) {
    const view = state.ctxView;
    const ev = view && view.context;
    const box = $("context-blocks"); clear(box);
    const ms = $("retrieval-ms");
    if (!ev) { box.appendChild(el("div", { class: "empty", text: "发送一条消息后，这里会显示本轮注入的上下文。" })); ms.hidden = true; return; }
    ms.hidden = false; ms.textContent = `检索耗时 ${ev.retrieval_ms ?? "?"} ms`;
    const metaBits = [];
    if (ev.turn_index) metaBits.push(view.preview || ev.preview ? `下一轮为第 ${ev.turn_index} 轮` : `第 ${ev.turn_index} 轮`);
    if (ev.built_at) metaBits.push(`构建于 ${fmtClock(ev.built_at)}`);
    if (view.sid) metaBits.push(titleOf(view.sid));
    const preview = !!(view.preview || ev.preview);
    box.appendChild(el("div", { class: "ctx-section" + (preview ? " preview" : ""), id: "ctx-snapshot" },
      el("div", { class: "sub-title", text: preview ? "当前会话上下文预览（下一轮将注入，未发送）" : "本轮注入的上下文（发送时快照）" }),
      el("div", { class: "ctx-meta", id: "ctx-snapshot-meta", text: metaBits.join(" · ") }),
      el("div", { class: "ctx-meta", text: preview
        ? "按本会话最后一条用户消息检索组装，未调用模型、未写入事件；发送消息后由真实快照替换。"
        : "在本轮用户消息写入前组装，“近期对话”只含之前的轮次。" })));
    const blocks = ev.blocks || [];
    if (!blocks.length) box.appendChild(el("div", { class: "empty", text: "本轮没有注入任何个人上下文。" }));
    for (const b of blocks) box.appendChild(ctxBlock(b));
    if (preview) return;
    const after = view.after;
    const rt = after && after.recent_turns;
    const sec = el("div", { class: "ctx-section ctx-after", id: "ctx-after" },
      el("div", { class: "sub-title", text: "会话记录（含本轮，回复完成后更新）" }),
      rt ? ctxBlock({ source: "recent_turns", count: rt.count, items: rt.items })
        : el("div", { class: "ctx-zero", text: "等待本轮回复完成…" }));
    box.appendChild(sec);
    if (opts && opts.flash) {
      sec.classList.add("flash");
      setTimeout(() => sec.classList.remove("flash"), 1600);
    }
  }

  // ---------- Isolation lab ----------
  async function runProbe(ev) {
    ev.preventDefault();
    const target = $("probe-target").value.trim();
    const btn = $("probe-btn"); btn.disabled = true; btn.textContent = "探测中…";
    const box = $("probe-result"); clear(box);
    try {
      const r = await call("isolation_probe", target ? { target_actor_id: target } : {}, state.utilSid);
      const checks = r.checks || [];
      const pass = checks.filter((c) => c.result === c.expected).length;
      const allPass = checks.length > 0 && pass === checks.length;
      box.appendChild(el("div", { class: "probe-summary " + (allPass ? "pass" : "fail"),
        text: allPass ? `✓ ${pass}/${checks.length} 项符合预期：越权访问全部被 AWS 拒绝` : `✗ ${pass}/${checks.length} 项符合预期，请检查红色项` }));
      const t = el("table", { class: "checks" },
        el("thead", null, el("tr", null, ["检查项", "凭证", "预期", "结果"].map((h) => el("th", { text: h })))),
        el("tbody", null, checks.map((c) => {
          const ok = c.result === c.expected;
          return el("tr", { class: ok ? "ok" : "bad" },
            el("td", null, el("div", { class: "check-name", text: c.name }),
              el("div", { class: "check-detail", text: [c.target, c.detail].filter(Boolean).join(" · ") })),
            el("td", null, el("span", { class: "cred " + (c.credential === "user" ? "user" : ""), text: c.credential === "user" ? "用户凭证" : "执行角色" })),
            el("td", null, el("span", { class: "verdict " + c.expected, text: c.expected })),
            el("td", null, el("span", { class: "verdict res " + c.result, text: c.result })));
        })));
      box.appendChild(t);
    } catch (e) {
      if (!(e instanceof AuthError)) box.appendChild(el("div", { class: "notice error", text: "探针运行失败：" + e.message }));
    } finally { btn.disabled = false; btn.textContent = "运行探针"; }
  }

  // ---------- Tabs ----------
  function showTab(name) {
    document.querySelectorAll(".tab").forEach((t) => t.classList.toggle("active", t.dataset.tab === name));
    document.querySelectorAll(".tab-pane").forEach((p) => p.classList.toggle("active", p.id === "pane-" + name));
    if (name === "context") $("context-dot").hidden = true;
  }

  // ---------- Boot ----------
  function loadScript(src) {
    return new Promise((resolve, reject) => {
      const s = document.createElement("script");
      s.src = src; s.onload = resolve; s.onerror = () => reject(new Error("无法加载 " + src));
      document.head.appendChild(s);
    });
  }

  async function boot() {
    $("logout-link").setAttribute("href", CFG.logoutPath);
    // clear local chat state on logout; the click handler runs before the default navigation
    $("logout-link").addEventListener("click", () => clearMuseKeys());
    document.querySelectorAll(".tab").forEach((t) => t.addEventListener("click", () => showTab(t.dataset.tab)));
    $("composer").addEventListener("submit", (e) => { e.preventDefault(); send(); });
    $("input").addEventListener("keydown", (e) => {
      if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); send(); }
    });
    $("new-side-chat").addEventListener("click", newSideChat);
    $("refresh-chats").addEventListener("click", refreshChats);
    $("refresh-memories").addEventListener("click", refreshMemories);
    $("remember-form").addEventListener("submit", remember);
    $("probe-form").addEventListener("submit", runProbe);

    if (CFG.mock) {
      $("mock-badge").hidden = false;
      await loadScript("mock-api.js");
      $("logout-link").setAttribute("href", "?mock=1&user=" + (params.get("user") === "bob" ? "alice" : "bob"));
      $("logout-link").textContent = "切换用户";
    }

    try {
      state.me = await call("whoami", {}, state.utilSid);
    } catch (e) {
      if (e instanceof AuthError) return;
      $("user-email").textContent = "无法获取用户信息";
      toast(e.message);
      state.me = { actor_id: "anon" };
    }
    const me = state.me;
    if (me.actor_id && me.actor_id !== "anon") {
      let prev = null;
      try { prev = localStorage.getItem("muse:lastActor"); } catch (_) { prev = null; }
      if (prev && prev !== me.actor_id) clearMuseKeys((k) => k.includes(prev));
      try { localStorage.setItem("muse:lastActor", me.actor_id); } catch (_) { /* ignore */ }
    }
    $("user-email").textContent = me.email || me.username || "未知用户";
    $("user-actor").textContent = me.actor_id ? "actor " + String(me.actor_id).slice(0, 8) + "…" : "";
    $("user-actor").title = "actorId: " + (me.actor_id || "");
    $("user-avatar").textContent = (displayName(me) || "?").slice(0, 1).toUpperCase();

    loadStore();
    let last = null;
    try { last = localStorage.getItem(currentKey()); } catch (_) { last = null; }
    const local = last && (last === state.store.main || state.store.side.some((x) => x.sid === last));
    switchChat(local ? last : state.store.main);
    renderContext();
    refreshChats().then(() => {
      // reopen a past (server-listed) chat once list_chats has confirmed it belongs to this user
      if (!local && last && last !== state.currentSid && isKnownChat(last) && !state.busy &&
          state.currentSid === state.store.main && !history().some((m) => m.role !== "note")) switchChat(last);
    });
    refreshMemories();
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", boot);
  else boot();
})();
