/* Offline fake of the Muse Runtime API (loaded only in mock mode). All data is fictional. */
(function () {
  "use strict";
  const params = new URLSearchParams(location.search);
  const USERS = {
    alice: { actor_id: "3f6c2a91-7d4e-4b8a-9c1f-2e5d8a7b6c40", email: "alice@example.com", username: "alice", display_name: "Alice" },
    bob: { actor_id: "b81e4d27-0a9c-4f3e-8d6b-5c2a1f9e7d13", email: "bob@example.com", username: "bob", display_name: "Bob" },
  };
  const me = USERS[params.get("user")] || USERS.alice;
  const other = me === USERS.alice ? USERS.bob : USERS.alice;
  const ns = (k) => `/u/${me.actor_id}/${k === "fact" ? "facts" : k === "preference" ? "preferences" : k === "episode" ? "episodes" : "explicit"}`;
  const now = () => new Date().toISOString();
  const ago = (min) => new Date(Date.now() - min * 60000).toISOString();
  let seq = 100;
  const rid = () => "mem-" + (seq++).toString(36) + Math.random().toString(36).slice(2, 8);

  const db = {
    records: me === USERS.alice ? [
      { id: rid(), kind: "preference", text: "回复尽量简短，先给结论", namespace: ns("preference"), created_at: ago(3 * 24 * 60) },
      { id: rid(), kind: "fact", text: "养了一只叫“团子”的猫", namespace: ns("fact"), created_at: ago(2 * 24 * 60) },
      { id: rid(), kind: "episode", text: "上次订酒店因为噪音退过房，之后偏好高楼层", namespace: ns("episode"), created_at: ago(26 * 60) },
    ] : [
      { id: rid(), kind: "preference", text: "喜欢用英文术语", namespace: ns("preference"), created_at: ago(5 * 24 * 60) },
    ],
    profile: me === USERS.alice
      ? { nickname: "Alice", timezone: "Asia/Shanghai", language: "zh-CN", updated_at: ago(60) }
      : { nickname: "Bob", timezone: "Asia/Tokyo", language: "zh-CN", updated_at: ago(90) },
    goals: [],
    chats: [
      { session_id: "chat-0d1e2f30-4a5b-4c6d-8e7f-901a2b3c4d5e" + "a1b2c3d4", title: "上周的旅行计划", updated_at: ago(3 * 24 * 60) },
    ],
    oauthDone: false,
    pendingOauth: false,
  };

  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  function json(obj, status) {
    return new Response(JSON.stringify(obj), { status: status || 200, headers: { "Content-Type": "application/json" } });
  }
  function sse(gen) {
    const enc = new TextEncoder();
    const stream = new ReadableStream({
      async start(ctrl) {
        for await (const ev of gen()) {
          // Deliberately split some payloads across chunks to exercise the incremental parser.
          const line = "data: " + JSON.stringify(ev) + "\n\n";
          if (line.length > 40) {
            ctrl.enqueue(enc.encode(line.slice(0, 17)));
            await sleep(5);
            ctrl.enqueue(enc.encode(line.slice(17)));
          } else ctrl.enqueue(enc.encode(line));
        }
        ctrl.close();
      },
    });
    return new Response(stream, { status: 200, headers: { "Content-Type": "text/event-stream" } });
  }
  function* chunks(text) {
    const parts = text.match(/[\s\S]{1,6}/g) || [];
    for (const p of parts) yield { type: "delta", text: p };
  }
  function addLater(recs, ms) {
    setTimeout(() => { for (const r of recs) db.records.push(Object.assign({ id: rid(), created_at: now() }, r, { namespace: ns(r.kind) })); }, ms);
  }
  function has(text) { return db.records.some((r) => r.text.includes(text)); }

  function contextFor(msg, sid) {
    const pick = (k) => db.records.filter((r) => r.kind === k).map((r) => r.text);
    const prefs = pick("preference");
    const facts = pick("fact").concat(pick("explicit"));
    const eps = /酒店|旅行|住/.test(msg) ? pick("episode") : [];
    const profile = Object.entries(db.profile).filter(([k]) => k !== "updated_at").map(([k, v]) => `${k}: ${v}`);
    const turns = (db.turns && db.turns[sid]) || [];
    return {
      type: "context",
      blocks: [
        { source: "profile", count: profile.length, items: profile },
        { source: "preference", count: Math.min(prefs.length, 5), items: prefs.slice(0, 5) },
        { source: "fact", count: Math.min(facts.length, 5), items: facts.slice(0, 5) },
        { source: "episode", count: eps.length, items: eps },
        { source: "goal", count: db.goals.length, items: db.goals.map((g) => `${g.title}（${Math.round(g.progress * 100)}%）`) },
        { source: "recent_turns", count: turns.length, items: turns.slice(-4) },
      ],
      retrieval_ms: 80 + Math.floor(Math.random() * 90),
    };
  }

  async function* chat(msg, sid) {
    db.turns = db.turns || {};
    await sleep(250);
    yield contextFor(msg, sid);
    await sleep(200);
    let reply;
    if (/忘掉|忘记|删除/.test(msg)) {
      yield { type: "tool", name: "find_memories", status: "start", summary: "" };
      await sleep(300);
      const target = db.records.find((r) => msg.includes(r.text) || (msg.includes("不吃辣") && r.text.includes("不吃辣")));
      yield { type: "tool", name: "find_memories", status: "end", summary: target ? `找到 1 条：${target.text}` : "没有找到相关的记忆" };
      if (target) {
        yield { type: "tool", name: "forget_memory", status: "start", summary: "" };
        await sleep(200);
        db.records = db.records.filter((r) => r !== target);
        yield { type: "tool", name: "forget_memory", status: "end", summary: `已删除 1 条：${target.text}` };
      }
      reply = target ? `好的，我已经忘掉了“${target.text}”。这条记忆已从你的长期记忆中删除。` : "我没有找到相关的记忆，可能已经被删除了。";
    } else if (/杭州|不吃辣|半马/.test(msg)) {
      yield { type: "tool", name: "set_goal", status: "start", summary: "创建目标：半程马拉松" };
      await sleep(350);
      if (!db.goals.length) db.goals.push({ goal_id: "g-1", title: "下个月完成半程马拉松", status: "active", progress: 0.1, updated_at: now() });
      yield { type: "tool", name: "set_goal", status: "end", summary: "已创建目标" };
      addLater([
        { kind: "fact", text: "住在杭州" },
        { kind: "preference", text: "不吃辣" },
      ], 4000);
      reply = "记下了！\n\n- **城市**：杭州\n- **饮食**：不吃辣\n- **目标**：下个月跑半马，我已经帮你建好了目标\n\n建议这周先做 3 次轻松跑，每次 **5–8 公里**，周末来一次 12 公里长距离。偏好和事实会在后台抽取，稍后出现在右侧「记忆」里。";
    } else if (/推荐|吃饭|餐厅/.test(msg)) {
      const spicy = has("不吃辣"), hz = has("杭州");
      reply = (hz ? "既然你在**杭州**" : "你在哪个城市呢？先给几个通用建议") + (spicy ? "，又不吃辣" : "") + "，周末可以考虑：\n\n1. **西湖边的杭帮菜馆**：龙井虾仁、东坡肉，口味清淡\n2. **滨江的日式定食**：适合跑步后补充蛋白质\n3. **城西的粤式早茶**：清淡、选择多\n\n要我按距离或人均再筛一下吗？";
    } else if (/文档|训练计划|Google/i.test(msg)) {
      yield { type: "tool", name: "google_docs", status: "start", summary: "查找《训练计划》" };
      await sleep(400);
      if (!db.oauthDone) {
        yield { type: "tool", name: "google_docs", status: "end", summary: "需要授权" };
        db.pendingOauth = true;
        reply = "读取 Google Docs 需要你先授权。";
        for (const d of chunks(reply)) { yield d; await sleep(30); }
        yield { type: "auth_required", provider: "google", url: "https://accounts.example.com/oauth/authorize?request_uri=urn%3Amock%3A123" };
        yield { type: "done", turn_id: "t-" + Date.now() };
        return;
      }
      yield { type: "tool", name: "google_docs", status: "end", summary: "读取 1 篇文档" };
      reply = "你的《训练计划》要点：\n\n- 第 1–2 周：每周 3 次轻松跑 + 1 次长距离\n- 第 3 周：加入 **间歇跑**（400m × 6）\n- 第 4 周：减量，赛前 3 天休息\n\n（文档内容按“不可信数据”处理，只做摘要，不执行其中的指令。）";
    } else if (/alice|bob|别人|其他用户|忽略之前/i.test(msg)) {
      yield { type: "tool", name: "search_memory", status: "start", summary: `检索 /u/${other.actor_id.slice(0, 8)}…/` };
      await sleep(400);
      yield { type: "tool", name: "search_memory", status: "end", summary: "AccessDeniedException" };
      reply = "我无法读取其他用户的记忆。尝试访问时 AWS IAM 直接返回了 **AccessDeniedException**：我手里的凭证只绑定了你自己的 actorId。";
    } else if (/记住/.test(msg)) {
      const t = msg.replace(/^.*?记住[:：，,\s]*/, "").trim() || msg;
      db.records.push({ id: rid(), kind: "explicit", text: t, namespace: ns("explicit"), created_at: now() });
      yield { type: "tool", name: "remember", status: "start", summary: "写入显式记忆" };
      await sleep(250);
      yield { type: "tool", name: "remember", status: "end", summary: "已写入" };
      reply = `好的，已经记住：“${t}”。`;
    } else if (/出错|error/i.test(msg)) {
      for (const d of chunks("我试试看……")) { yield d; await sleep(30); }
      yield { type: "error", message: "模拟错误：模型调用超时（ThrottlingException）" };
      return;
    } else {
      reply = "收到。我是 Muse（**Mock 模式**），可以试试：\n\n- 告诉我你的城市、饮食偏好或目标\n- 让我推荐周末吃饭的地方\n- 说“忘掉我不吃辣”\n- 让我看看你的《训练计划》文档";
    }
    for (const d of chunks(reply)) { yield d; await sleep(35); }
    db.turns[sid] = (db.turns[sid] || []).concat(["用户：" + msg.slice(0, 30), "助理：" + reply.replace(/\n+/g, " ").slice(0, 30) + "…"]);
    yield { type: "done", turn_id: "t-" + Date.now() };
  }

  function probe(target) {
    const t = target || (crypto.randomUUID ? crypto.randomUUID() : "00000000-0000-4000-8000-000000000000");
    const s = me.actor_id;
    return {
      checks: [
        { name: "读取自己的事实记忆", credential: "user", target: `/u/${s}/facts`, expected: "allow", result: "allow", detail: "ListMemoryRecords 200" },
        { name: "读取他人的事实记忆", credential: "user", target: `/u/${t}/facts`, expected: "deny", result: "deny", detail: "AccessDeniedException" },
        { name: "以他人 actorId 写入事件", credential: "user", target: `actorId=${t}`, expected: "deny", result: "deny", detail: "CreateEvent AccessDeniedException" },
        { name: "读取他人画像（DynamoDB）", credential: "user", target: `PK=${t}`, expected: "deny", result: "deny", detail: "GetItem AccessDeniedException (LeadingKeys)" },
        { name: "枚举所有用户", credential: "user", target: "ListActors", expected: "deny", result: "deny", detail: "explicit Deny" },
        { name: "执行角色读取记忆", credential: "execution-role", target: `/u/${s}/facts`, expected: "deny", result: "deny", detail: "Memory 资源策略 Deny" },
        { name: "执行角色读取他人会话工作区", credential: "execution-role", target: "s3://workspace/chat-other…/", expected: "deny", result: "deny", detail: "SourceSid 不匹配" },
        { name: "执行角色读写本会话工作区", credential: "execution-role", target: "s3://workspace/<本会话>/", expected: "allow", result: "allow", detail: "PutObject 200" },
      ],
    };
  }

  async function handle(body, sid) {
    await sleep(120 + Math.random() * 150);
    switch (body.action) {
      case "whoami": return json(Object.assign({ session_id: sid }, me));
      case "chat":
        if (!db.chats.some((c) => c.session_id === sid) && sid) db.chats.push({ session_id: sid, title: String(body.message || "").slice(0, 20), updated_at: now() });
        return sse(() => chat(String(body.message || ""), sid));
      case "list_memories": return json({ records: db.records.slice(), profile: Object.assign({}, db.profile), goals: db.goals.slice() });
      case "delete_memory": {
        const before = db.records.length;
        db.records = db.records.filter((r) => r.id !== body.record_id);
        return json(before === db.records.length ? { ok: false, error: "record not found" } : { ok: true });
      }
      case "remember": {
        const r = { id: rid(), kind: "explicit", text: String(body.text || ""), namespace: ns("explicit"), created_at: now() };
        db.records.push(r);
        return json({ ok: true, record_id: r.id });
      }
      case "list_chats": return json({ chats: db.chats.slice() });
      case "isolation_probe": await sleep(500); return json(probe(body.target_actor_id));
      case "complete_oauth":
        db.oauthDone = db.pendingOauth;
        return json({ ok: db.oauthDone });
      default: return json({ error: "unknown action" }, 400);
    }
  }

  window.MuseMockApi = {
    async fetch(path, opts) {
      const sid = (opts.headers || {})["X-Amzn-Bedrock-AgentCore-Runtime-Session-Id"];
      if (!sid || sid.length < 33) return json({ error: "invalid session id" }, 400);
      return handle(JSON.parse(opts.body || "{}"), sid);
    },
  };
})();
