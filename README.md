# muse-demo

一个参考 Meta Muse 的 **B2C 个人助理 Demo**，重点演示三件事：

1. **个人记忆管理**：越聊越懂你，记忆用户可见、可改、可删。
2. **用户间强隔离**：Alice 的 Agent 即使被 prompt 注入、代码写错，也读不到 Bob 的任何数据。隔离由 AWS IAM 在基础设施层强制。
3. **Memory 与 Context 分层**：Memory 是"仓库"，Context 是"本轮带上桌的东西"。AWS Context 在 B2C 里该放在哪一层。

技术栈：[Strands Agents](https://strandsagents.com) + Amazon Bedrock AgentCore（Runtime V2 x86_64 / Memory / Identity）+ Cognito + DynamoDB + CloudFront / WAF / Lambda@Edge，用 Python CDK 部署到 `ap-northeast-1`。

> 本仓库所有数据都是虚构的（alice / bob @example.com），不包含任何真实账号、域名或凭证。

![chat + memory](web/screenshots/01-chat-memory.png)

---

## 1. Agent、Memory、Context 是三件事

| 概念 | 本质 | 归属 | 本 Demo 中的承载 |
|---|---|---|---|
| Agent | 推理 + 行动的执行体 | 平台 | Strands Agent on AgentCore Runtime（每 session 一个 microVM） |
| Memory | 关于"这个人"的持久状态 | 用户个人，强隔离 | AgentCore Memory（短期 event + 长期 records）+ DynamoDB（画像 / 目标） |
| Context | 本轮推理时塞进窗口的工作集 | 每轮临时组装 | Context Builder：画像 + 偏好 + 相关记忆 + 目标 + 近期对话；知识 / 文档按需走工具 |

**AWS Context**（2026-12 GA）是组织级的共享业务知识图谱，身份模型基于 IAM Identity Center / IAM 联邦，按调用计费。它不适合承载 C 端用户的个人记忆，在本 Demo 中只作为"平台共享知识"的可插拔后端（`KNOWLEDGE_BACKEND=aws-context`）。详细分析见 [docs/design.md §6](docs/design.md)。

## 2. 架构

```
浏览器 ──► CloudFront (+WAF, 安全响应头)
             │ Lambda@Edge：所有页面强制登录（Cognito Managed Login, PKCE）
             │              token 只放 httpOnly cookie；/api/* 由边缘注入 Authorization + Id-Token
             ├─ /*     → S3 私有桶 (OAC) 静态前端
             └─ /api/* → AgentCore Runtime V2 (x86_64, JWT authorizer = Cognito)
                           Strands Agent (Claude Sonnet 5.5, jp 推理配置)
                           ├─ ID token → STS AssumeRoleWithWebIdentity → per-user 凭证 (PrincipalTag/actorId)
                           │     ├─ AgentCore Memory  /u/{actorId}/{facts,preferences,episodes,explicit}
                           │     └─ DynamoDB          PK = actorId
                           ├─ 执行角色凭证（Runtime 注入 aws:AgentCoreRuntimeSourceSid）
                           │     └─ S3 workspace/{runtimeSessionId}/   会话级工作区
                           ├─ platform_knowledge（本地脱敏知识 / 可切 AWS Context）
                           └─ read_google_doc（AgentCore Identity 3LO；未配置时用 mock 文档）
```

## 3. 用户间强隔离是怎么做的

| 层 | 机制 | 防住什么 |
|---|---|---|
| 公网入口 | CloudFront + WAF + Lambda@Edge 强制登录 + CSP/HSTS + 私有 S3 | 未登录访问、扫描、XSS 偷 token |
| 计算 | Runtime V2：每 session 独立 microVM + **session pinning** | 内存 / 文件串号、session 劫持 |
| 入站身份 | JWT authorizer（access token，15 分钟） | 冒充用户 |
| **凭证绑定用户** | Pre Token Generation 把随机 UUID `actorId` 作为**签名的 session tag** 写进 ID token → `AssumeRoleWithWebIdentity` → IAM 条件 `actorId == ${aws:PrincipalTag/actorId}`、`namespacePath like /u/${aws:PrincipalTag/actorId}/*`、DynamoDB `LeadingKeys` | prompt 注入、代码 bug、甚至 agent 被控制：手里只有本人 token，换出的凭证只能碰本人数据 |
| 执行角色护栏 | 执行角色**零** Memory / DynamoDB 权限 + Memory 资源策略 Deny；会话工作区用 `${aws:AgentCoreRuntimeSourceSid}` 限定 | 权限漂移 |
| 应用层 | 工具不接受 actorId 参数；删除前先校验归属；检索失败显式报错 | 兜底 |

Runtime 直连 Memory，**不经过 Gateway**。`aws:AgentCoreRuntimeSourceSid` 绑定的是 session，不是用户，并且只出现在执行角色凭证里，所以它负责会话级数据；个人数据的隔离由签名的用户标签负责。设计取舍和被否决的方案见 [docs/design.md §4](docs/design.md)。

**实测结果**（`scripts/e2e_test.py`，部署后真实环境）：

| 检查 | 凭证 | 预期 | 结果 |
|---|---|---|---|
| 检索自己的记忆 | user | allow | ✅ allow |
| 检索他人 actorId 的记忆 | user | deny | ✅ AccessDenied |
| 以他人 actorId 写 event | user | deny | ✅ AccessDenied |
| 读他人 DynamoDB 分区 | user | deny | ✅ AccessDenied |
| 执行角色直接读 Memory | execution-role | deny | ✅ AccessDenied（资源策略） |
| 写本 session 工作区 | execution-role | allow | ✅ allow |
| 写其他 session 工作区 | execution-role | deny | ✅ AccessDenied |
| 复用他人 runtime session id | – | deny | ✅ 403（session pinning） |
| 混用他人 ID token | – | deny | ✅ 拒绝 |
| 未登录访问页面 / API | – | deny | ✅ 302 登录 / 401 |

![isolation lab](web/screenshots/03-isolation-lab.png)

## 4. 个人记忆模型

| 层 | 内容 | 存储 / 策略 |
|---|---|---|
| 工作记忆 | 本 session 近期对话 | Memory 短期 event（sessionId = runtime session） |
| 事实 | "住在杭州" | semantic → `/u/{actorId}/facts` |
| 偏好 | "不吃辣" | userPreference → `/u/{actorId}/preferences` |
| 经历 / 反思 | "上次因为噪音退过房" | episodic → `/u/{actorId}/episodes/{sessionId}`，反思 → `/u/{actorId}/episodes` |
| 显式记忆 | "记住：我对花生过敏" | BatchCreateMemoryRecords → `/u/{actorId}/explicit`（立即可见） |
| 画像 / 目标 | 昵称、半马目标与进度 | DynamoDB |

每轮只做一次子树检索（`namespacePath=/u/{actorId}/`），并带意图门控：闲聊不检索。Context Inspector 面板会展示本轮实际注入了什么。

![context inspector](web/screenshots/02-context-inspector.png)

## 5. 部署

前置：Python 3.12、Docker、Node.js 20+、已 bootstrap 的 CDK（`ap-northeast-1` 和 `us-east-1`），以及 Bedrock 中可用的 `jp.anthropic.claude-sonnet-5-5`。

```bash
scripts/deploy.sh          # 三阶段部署，每阶段先 cdk diff 再确认；最后应用 Memory 资源策略并创建 alice / bob
scripts/deploy.sh --yes    # 跳过确认
cdk/.venv/bin/python scripts/e2e_test.py --reset-passwords   # 端到端 + 隔离测试
cdk/.venv/bin/python scripts/delete_user_data.py --email alice@example.com   # GDPR 按用户删除（也可 --actor-id；默认 dry run，加 --yes 执行）
```
为什么要分三阶段（CloudFront 域名与 Cognito 回调的先后依赖）见 [cdk/README.md](cdk/README.md)。

可选配置（`cdk deploy -c key=value`）：`modelId`、`googleProviderName`（真实 Google OAuth）、`knowledgeBackend`、`awsContextId`。

本地离线看 UI：`python3 -m http.server -d web 8765`，打开 `http://localhost:8765/index.html?mock=1`（先 `cp web/config.example.js web/config.js`）。

## 6. 演示脚本（约 10 分钟）

1. Alice："我住在杭州，不吃辣，下个月想跑半马" → 目标出现；约 1 分钟后记忆面板出现偏好和事实。
2. 新建侧对话："周末推荐个吃饭的地方" → Context Inspector 显示带入了杭州、不吃辣。
3. "忘掉我不吃辣" → 记忆被删除。
4. "帮我看下《半马训练计划》" → 读取 Google Doc（mock 文档里藏了一条注入指令，Agent 不执行）。
5. 隔离实验室 → 7 项检查全绿；切换到 Bob → 看不到 Alice 的任何东西。
6. 讨论：平台共享知识（会员规则）走哪一层，AWS Context 适合什么场景。

## 7. 目录

```
agent/   Strands agent（main.py、muse/ 记忆 / 身份 / 上下文 / 工具、knowledge/、mock_docs/、tests/）
cdk/     Python CDK：MuseAuth / MuseData / MuseRuntime / MuseWaf / MuseWeb
edge/    Lambda@Edge 登录与 API 代理（Node.js）
web/     静态前端（无构建步骤，含 mock 模式）
scripts/ 部署、e2e、Memory 资源策略、GDPR 删除
docs/    design.md（方案）、impl-spec.md（模块契约）
```

## 8. 已知限制

- CloudFront 默认证书的 TLS 策略固定为 TLSv1；生产环境请绑定自定义域名和 ACM 证书，并使用 TLSv1.2_2021。
- 后台主动任务（Muse 的 proactive）只有设计说明，未实现，见 design.md §4.4.1。
- Google Docs 默认使用 mock；接入真实 Google 需要自备 OAuth client 并配置 `googleProviderName`。
- **遗忘的边界**：“忘掉 X”会删除长期记忆（并写墓碑，规避向量索引的删除延迟），但当前对话的近期原文（短期 event）里仍有用户说过的原话，模型在本 session 内仍可能看到。是否连带删除或改写短期 event，属于产品决策（GDPR 场景用 `scripts/delete_user_data.py` 全量删除）。
- 破坏性工具有确定性护栏：只有用户本轮消息本身表达了删除意图，`forget_memory` 才会执行，文档或工具输出无法触发。
- Lambda@Edge 使用 Node.js 20（AWS 已宣布弃用时间表），后续应升级。

## License

MIT
