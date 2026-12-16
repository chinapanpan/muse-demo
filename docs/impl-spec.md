# muse-demo 实现规格（各模块共享契约）

所有代码 Python 3.12（Lambda@Edge 用 Node.js 20）。Region `ap-northeast-1`（Lambda@Edge / WAF(CLOUDFRONT) 必须 us-east-1）。
设计依据：docs/design.md（v0.2）。调研笔记：research/strands-runtime-cdk.md、research/agentcore-memory-isolation.md。
**所有示例数据必须是虚构 / 脱敏的**（用户 alice / bob，邮箱 `@example.com`，无真实账号 ID、域名、密钥）。代码中不得硬编码 AWS 账号 ID。

## 1. 目录
```
agent/                 # Strands agent（容器部署到 AgentCore Runtime V2 x86_64）
  main.py              # BedrockAgentCoreApp 入口
  muse/…               # identity / memory_store / profile_store / context_builder / tools / workspace
  knowledge/*.md       # 脱敏平台共享知识
  mock_docs/*.md       # Google Docs mock 文档
  Dockerfile           # --platform linux/amd64, python:3.12-slim, 端口 8080
  requirements.txt
  tests/               # pytest，boto3 用 stubber/fake，不连 AWS
cdk/                   # Python CDK app（cdk.json, app.py, stacks/）
edge/                  # Lambda@Edge 鉴权（Node.js 20）
web/                   # 静态前端（index.html, app.js, styles.css；无构建步骤）
scripts/               # 部署后脚本：创建演示用户、e2e 测试、隔离测试、GDPR 删除
```

## 2. 身份与 token
- Cognito User Pool：**禁止自助注册**（admin create only），feature plan ESSENTIALS，自定义不可变属性 `custom:actor_id`（随机 UUID，由 scripts/create_demo_users.py 创建用户时写入）。
- App client `web`：public client（无 secret），授权码 + PKCE，scopes `openid email profile`；callback `https://<cf-domain>/oauth2/callback`，logout `https://<cf-domain>/`。另开启 `ALLOW_ADMIN_USER_PASSWORD_AUTH`（仅供 IAM 认证的测试脚本）+ `ALLOW_REFRESH_TOKEN_AUTH`。Access token 有效期 15 分钟，ID token 15 分钟，refresh 1 天。
- Pre Token Generation **V2** 触发器（Python Lambda）：
  - ID token 增加 claim `https://aws.amazon.com/tags` = `{"principal_tags": {"actorId": ["<actor_id>"]}, "transitive_tag_keys": ["actorId"]}`
  - access token 增加 claim `actor_id`
  - 若用户无 `custom:actor_id` → 抛异常拒绝签发
- IAM OIDC provider：issuer `https://cognito-idp.ap-northeast-1.amazonaws.com/<poolId>`，client id list `[web client id]`。

## 3. 请求链路
浏览器 → CloudFront `/api/invoke`（POST）→ Lambda@Edge（viewer-request）从 httpOnly cookie 取 token，注入：
- `Authorization: Bearer <access_token>`
- `X-Amzn-Bedrock-AgentCore-Runtime-Custom-Id-Token: <id_token>`（Runtime 只透传 `Authorization` 和 `X-Amzn-Bedrock-AgentCore-Runtime-Custom-*` 前缀的 allowlisted header）
- 改写 uri 为 `/runtimes/<url-encoded runtime ARN>/invocations`，querystring `qualifier=DEFAULT`
- 浏览器自带 `X-Amzn-Bedrock-AgentCore-Runtime-Session-Id`（每个对话一个随机 ID，≥33 字符，形如 `chat-<uuid4><uuid4 前 8 位>`）
→ origin `bedrock-agentcore.ap-northeast-1.amazonaws.com`（HTTPS only，CachingDisabled，origin request policy AllViewerExceptHostHeader，read timeout 60s+）

Runtime：JWT authorizer discovery URL = Cognito OIDC，allowedClients = [web client id]；requestHeaderAllowlist = `Authorization`, `X-Amzn-Bedrock-AgentCore-Runtime-Custom-Id-Token`。

## 4. Runtime payload 契约（JSON body）
所有请求：`{"action": "<name>", ...}`。agent 从 `context.request_headers` 读 Authorization（解码 claims；签名已由 Runtime 校验）和 Id-Token header；校验 `id_token.sub == access_token.sub`、`id_token.aud == access_token.client_id`，否则 401 错误。

| action | 请求字段 | 响应 |
|---|---|---|
| `whoami` | – | `{"actor_id","email","username","display_name","session_id"}` (`display_name` = profile nickname, else email local part) |
| `chat` | `message: str` | **SSE 流**（entrypoint 为 async generator，每个 yield 一个 dict）：见下 |
| `list_memories` | – | `{"records":[{"id","kind":"fact\|preference\|episode\|explicit","text","namespace","created_at"}], "profile":{...}, "goals":[{"goal_id","title","status","progress","updated_at"}]}` |
| `delete_memory` | `record_id` | `{"ok":true}`（先 List 校验 record 属于 `/u/{actorId}/`，否则拒绝） |
| `remember` | `text` | `{"ok":true,"record_id"}`（BatchCreateMemoryRecords 写入 `/u/{actorId}/explicit`，立即可见） |
| `list_chats` | – | `{"chats":[{"session_id","title","updated_at"}]}`（ListSessions on actor） |
| `get_history` | –（会话 = 请求头 `X-Amzn-Bedrock-AgentCore-Runtime-Session-Id`；不接受 body 中的 session/actor id） | `{"session_id","messages":[{"role":"user\|assistant","text","tools":[{"name","summary"}],"timestamp"}]}`（用户凭证 ListEvents(actorId, sessionId)，有界分页，旧→新，最多 200 条；assistant 文本开头的 `[工具 name] 摘要` 行解析到 `tools`） |
| `preview_context` | –（会话 = 请求头 session id） | 与 chat `context` 事件同形 + `"preview":true,"query"`：按"下一轮"组装（ContextBuilder，query = 本会话最后一条用户消息；空会话 query 为空 → 跳过检索，只含画像/目标/缓存偏好）。只读：不调用模型、不 CreateEvent |
| `isolation_probe` | `target_actor_id?`（缺省随机 UUID） | `{"checks":[{"name","credential":"user\|execution-role","target","expected":"allow\|deny","result":"allow\|deny\|error","detail"}]}` |
| `complete_oauth` | `session_uri` | `{"ok":bool}`（Google 3LO 回调完成绑定） |

chat SSE 事件（顺序）：
1. `{"type":"context","blocks":[{"source":"profile\|preference\|fact\|episode\|explicit\|goal\|recent_turns","count":n,"items":[str]}],"retrieval_ms":n,"built_at":"<ISO8601>","turn_index":n}` —— 发送时快照：在本轮用户消息写入前组装，`recent_turns` 只含之前的轮次；`turn_index` 为本条用户消息在会话中的序号（1 起）
2. 0..n `{"type":"tool","name","status":"start\|end","summary"}`
3. 0..n `{"type":"delta","text"}`（tool 与 delta 按模型产出顺序交错）
4. `{"type":"context_after","recent_turns":{"count":n,"items":[str]},"turn_index":n}` —— assistant 轮写入后的会话记录（含本轮，多一次 ListEvents；失败时省略）
5. 可选 `{"type":"auth_required","provider":"google","url","session_uri"}`
6. `{"type":"done","turn_id"}` 或 `{"type":"error","message"}`

短期记忆中的 assistant 事件格式：0..n 行 `[工具 <name>] <中文摘要，≤80 字，不含原始 JSON>`，随后是回复正文。context 的 `recent_turns` items 中 assistant 轮渲染为 `assistant: [调用 a, b] 正文…`。

## 5. 数据与隔离
- **AgentCore Memory**（一个共享资源）：strategies
  - semantic → namespace `/u/{actorId}/facts`
  - userPreference → `/u/{actorId}/preferences`
  - episodic → `/u/{actorId}/episodes`（reflection namespace 若需要：`/u/{actorId}/reflections`）
  - 显式记忆（self-managed via BatchCreateMemoryRecords）→ `/u/{actorId}/explicit`
  - 事件保留 30 天；所有 namespace 必须以 `/u/{actorId}/` 开头（CDK 单测断言）
- Memory sessionId = runtime session id；actorId = `custom:actor_id`。
- **DynamoDB** `MuseUserData`：PK `actor_id`(S)，SK `item`(S)（`profile`、`goal#<id>`）。PITR on、加密。
- **S3 workspace 桶**：私有、强制 TLS、`workspace/<runtimeSessionId>/…`。
- **MuseUserDataRole**（AssumeRoleWithWebIdentity，max session 1h，agent 申请 900s）：
  - Memory：`CreateEvent/ListEvents/GetEvent/DeleteEvent/ListSessions` 条件 `bedrock-agentcore:actorId == ${aws:PrincipalTag/actorId}`；`RetrieveMemoryRecords/ListMemoryRecords` 条件 `bedrock-agentcore:namespacePath`（或 namespace）`StringLike /u/${aws:PrincipalTag/actorId}/*`；`GetMemoryRecord/DeleteMemoryRecord/BatchCreateMemoryRecords` 条件 namespace StringLike 同上；Deny 缺失键（Null）；Deny `ListActors`。
  - DynamoDB：`dynamodb:LeadingKeys == ${aws:PrincipalTag/actorId}`（ForAllValues:StringEquals）。
- **Runtime 执行角色**：Bedrock InvokeModel(WithResponseStream)（仅 jp.anthropic.claude-* inference profile + 对应 foundation model）、ECR pull、CloudWatch Logs / X-Ray、AgentCore Identity workload token / OAuth token；S3 workspace：`arn:...:bucket/workspace/${aws:AgentCoreRuntimeSourceSid}/*` 且 `aws:AgentCoreRuntimeSourceArn == <runtime arn>`。**不授予任何 Memory / DynamoDB 权限**。
- **Memory 资源策略**：Deny 执行角色 `bedrock-agentcore:*`（护栏）。通过 scripts/apply_memory_policy.py 部署后应用（PutResourcePolicy），失败时打印原因。
- agent 中所有 AWS client 在 handler 内用新 `boto3.Session()` 创建（session context key 要求）。

## 6. 环境变量（Runtime）
`AWS_REGION`, `MEMORY_ID`, `USER_TABLE`, `USER_DATA_ROLE_ARN`, `WORKSPACE_BUCKET`, `MODEL_ID`（默认 `jp.anthropic.claude-sonnet-5-5`）, `KNOWLEDGE_BACKEND`（`local` 默认 / `aws-context`）, `GOOGLE_PROVIDER_NAME`（空 = mock）, `OAUTH_CALLBACK_URL`。

## 7. 公网安全
- CloudFront：仅 HTTPS（redirect），TLS1.2_2021，WAF（AWSManagedRulesCommonRuleSet、KnownBadInputs、AmazonIpReputationList、rate limit 300/5min/IP），响应头策略（HSTS、CSP `default-src 'self'; connect-src 'self'; img-src 'self' data:; frame-ancestors 'none'`、X-Content-Type-Options、Referrer-Policy、X-Frame-Options DENY）。
- S3 静态桶：Block Public Access + OAC。
- **所有路径**（含 index.html、静态资源）经 Lambda@Edge 校验登录（aws-jwt-verify 校验 cookie 中 ID token；过期用 refresh token 刷新；无效 → 302 Cognito Managed Login）。`/oauth2/callback` 完成 PKCE code 交换；`/logout` 清 cookie 并跳转 Cognito logout。Cookie：`HttpOnly; Secure; SameSite=Lax; Path=/`。
- `/api/*` 仅 POST；edge 校验 Origin header 与 CF 域名一致（CSRF 防护）。
