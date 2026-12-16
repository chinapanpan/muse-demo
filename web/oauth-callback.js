/* Google 3LO return page (AgentCore Identity USER_FEDERATION session binding). CSP-safe: no inline script.
 *
 * After Google consent, AgentCore Identity redirects the browser to the workload identity's
 * allowedResourceOauth2ReturnUrls entry (this page) with ?session_id=<sessionUri>. The page is behind the
 * Lambda@Edge login check, so the user's Cognito cookies are present; complete_oauth is executed by the
 * Runtime with that same user's access token (CompleteResourceTokenAuth userIdentifier.userToken). Only
 * the user who started the flow can complete it.
 * Fallback for the session URI: the one the chat tab saved in localStorage when it showed the auth card.
 */
(function () {
  "use strict";

  const params = new URLSearchParams(location.search);
  const CFG = Object.assign({ apiPath: "/api/invoke", mock: false }, window.MUSE_CONFIG || {});
  if (params.get("mock") === "1") CFG.mock = true;
  if (params.get("mock") === "0") CFG.mock = false;

  const PENDING_KEY = "muse:oauth:pending";
  const DONE_KEY = "muse:oauth:done";
  const PENDING_TTL_MS = 10 * 60 * 1000; // authorization URL / sessionUri validity
  const $ = (id) => document.getElementById(id);

  function readPending() {
    try {
      const p = JSON.parse(localStorage.getItem(PENDING_KEY) || "null");
      if (p && p.session_uri && Date.now() - (p.ts || 0) < PENDING_TTL_MS) return p;
    } catch (_) { /* ignore */ }
    return null;
  }
  function newSessionId() {
    const hex = Array.from(crypto.getRandomValues(new Uint8Array(4)), (b) => b.toString(16).padStart(2, "0")).join("");
    return "chat-" + crypto.randomUUID() + hex;
  }
  const validSid = (s) => typeof s === "string" && s.length >= 33 && s.length <= 256 && /^[A-Za-z0-9._:-]+$/.test(s);

  function show(kind, title, detail) {
    const box = $("oauth-box");
    box.classList.toggle("ok", kind === "ok");
    box.classList.toggle("err", kind === "err");
    $("oauth-title").textContent = title;
    $("oauth-detail").textContent = detail;
    $("oauth-retry").hidden = kind !== "err";
  }

  const provided = params.get("session_id") || params.get("session_uri") || params.get("sessionUri") || "";
  const providerError = params.get("error") || "";
  const pending = readPending();
  const sessionUri = provided || (pending && pending.session_uri) || "";
  const sid = pending && validSid(pending.sid) ? pending.sid : newSessionId();

  async function post(body) {
    const opts = () => ({
      method: "POST",
      credentials: "same-origin",
      redirect: "manual",
      headers: { "Content-Type": "application/json", "X-Amzn-Bedrock-AgentCore-Runtime-Session-Id": sid },
      body: JSON.stringify(body),
    });
    const once = () => (CFG.mock ? window.MuseMockApi.fetch(CFG.apiPath, opts()) : fetch(CFG.apiPath, opts()));
    const isRedirect = (r) => r.type === "opaqueredirect" || r.redirected || (r.status >= 300 && r.status < 400);
    let res = await once();
    if (isRedirect(res)) res = await once(); // edge refreshed the token cookies (307)
    if (isRedirect(res) || res.status === 401 || res.status === 403) {
      throw new Error("登录状态已过期，请刷新本页（会先跳转登录，回来后自动继续）。");
    }
    const text = await res.text();
    if (!res.ok) throw new Error("HTTP " + res.status + (text ? "：" + text.slice(0, 200) : ""));
    let v = {};
    try { v = text ? JSON.parse(text) : {}; } catch (_) { v = {}; }
    if (typeof v === "string") { try { v = JSON.parse(v); } catch (_) { v = {}; } }
    return v || {};
  }

  async function complete() {
    if (providerError) {
      show("err", "授权未完成", "Google 返回：" + providerError +
        "。如果是 access_denied，通常是你取消了授权，或者当前 Google 账号不在 OAuth 同意屏幕的测试用户名单里。");
      return;
    }
    if (!sessionUri) {
      show("err", "缺少授权会话", "地址里没有 session_id，本地也没有 10 分钟内的待完成授权。请回到对话重新发起请求。");
      return;
    }
    show("", "正在完成授权…", "正在把这次 Google 授权绑定到你当前登录的 Muse 账号（CompleteResourceTokenAuth）。");
    try {
      const r = await post({ action: "complete_oauth", session_uri: sessionUri });
      if (r.ok) {
        try {
          localStorage.setItem(DONE_KEY, JSON.stringify({ session_uri: sessionUri, ts: Date.now() }));
          const p = readPending();
          if (p && p.session_uri === sessionUri) localStorage.removeItem(PENDING_KEY);
        } catch (_) { /* ignore */ }
        show("ok", "授权完成，可以关闭此页并回到对话",
          "Google 令牌已保存到 AgentCore Identity Token Vault（只属于你这个账号）。回到对话点“重试”即可读取文档。");
      } else {
        show("err", "授权未能完成",
          "AgentCore Identity 拒绝了这次绑定：" + (r.error || "未知原因") +
          "。常见原因：授权链接超过 10 分钟已过期、已经完成过一次，或者发起授权和完成授权的不是同一个 Muse 用户。");
      }
    } catch (e) {
      show("err", "授权未能完成", e && e.message ? e.message : String(e));
    }
  }

  function loadScript(src) {
    return new Promise((resolve, reject) => {
      const s = document.createElement("script");
      s.src = src; s.onload = resolve; s.onerror = () => reject(new Error("无法加载 " + src));
      document.head.appendChild(s);
    });
  }

  async function boot() {
    $("oauth-close").addEventListener("click", () => {
      window.close();
      setTimeout(() => { $("oauth-close").textContent = "浏览器不允许脚本关闭，请手动关闭此标签页"; }, 300);
    });
    $("oauth-retry").addEventListener("click", complete);
    $("oauth-home").setAttribute("href", CFG.mock ? "/?mock=1" + (params.get("user") ? "&user=" + encodeURIComponent(params.get("user")) : "") : "/");
    $("oauth-sess").textContent = sessionUri ? "sessionUri：" + sessionUri : "";
    if (CFG.mock) {
      $("mock-badge").hidden = false;
      $("oauth-mock-note").hidden = false;
      try { await loadScript("mock-api.js"); } catch (e) { show("err", "Mock 加载失败", e.message); return; }
    }
    await complete();
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", boot);
  else boot();
})();
