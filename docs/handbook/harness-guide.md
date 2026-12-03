# Harness 开发与判断指南

本指南用于指导所有在本仓库工作的 AI Agent / Harness（代码助手、修复代理与评审代理）：核心目标是**优先解决用户的真实端到端问题**，既守住不可妥协的安全红线，也不再机械套用有缺陷的历史默认值、脱节链路或死板旧设计。

---

## 1. 硬红线 vs 灵活工程判断

| 维度 | 硬红线（绝对不可突破） | 灵活工程判断（优先于盲从旧设计） |
| --- | --- | --- |
| Git 与线上环境 | 不自动 `git push`；不擅自部署或修改线上配置/凭据；只在 `CLIProxyAPI分支` 工作（除非用户明确要求）；提交前跑 `scripts/verify_release_gate.py --mode quick`，获准 push 前跑 `--mode full`（见 [推送前 CI 门禁规范](ci-prepush-gate.md)） | 发现旧默认值（如多卡默认不换卡、`session_affinity` 关闭、前端弹窗默认值与后端不一致）导致真实故障时，主动指出并从根因修复，同步更新测试与文档 |
| 安全与合规边界 | 不伪造推理/思考内容；不把未知额度或人民币费用强折算为美元入账；不静默绕过出站代理、Key 作用域或 TLS/SSRF 校验；不打印真实密钥或认证文件 | 纯结构重构不改默认行为；但只要是在修复产品缺陷或优化交互，允许同步改进合理默认值（如交互式状态码胶囊替代手填逗号、补齐一键修复旧卡批量动作） |
| 持久化模型兼容 | `AccountPoolSettings` 等持久化 JSONB 模型保持严格校验与发布兼容性，修改 `False -> True` 默认升级须同步检查 [release_compatibility.py](../../account-pool/account_pool/release_compatibility.py) | 优先复用网关运行态元数据（如 `model_info` 标记、现有全局开关与卡片策略），不轻率新增破坏旧 Manager 回滚的数据库表或持久化字段 |
| 验证与结果报告 | 绝不跳过或伪造测试结果；必须如实区分静态检查、mock 单测、本地真实 Router 集成、真实 PostgreSQL 与真实上游调用 | 避免只看孤立 mock 单测就宣布“已解决”；必须从用户真实入口跑到终点，并在交付中补齐跨模块集成测试 |

---

## 2. 跨模块改动端到端 8 步自查清单

修改任何号池、协议、路由、计价或页面能力时，务必按用户真实请求路径完整走一遍，确认无断点：

1. **入口协议**：`/v1/chat/completions`、`/v1/responses`（含 `/v1/responses/compact` 与 WS `/v1/responses`）、`/v1/messages` 是否均已考虑？
2. **鉴权与作用域**：虚拟 Key（走 LiteLLM Router + 协议转换桥）与直接卡片 Key（`sk-cpk_`，直通网关转发）的行为差异是否清楚、未混为一谈？
3. **路由与会话粘性**：`RoutingPolicy` 默认值（`session_affinity=True`、`fallback_enabled=True`、`retryable_statuses=(408,429,500,502,503,504,529)`）与前后端初始表单、原生 `Router` 偏好、整卡并发槽是否一致？
4. **转发与隐私边界**：`openai_compatible` 出站是否保留了私有头与内部元数据剥离？受管 `openai_compatible` 是否保留卡内化名等策略？
5. **重试、冷却与换卡**：`max_attempts`（单卡重试）与跨卡切换（`fallback_enabled`）语义在 HTTP 和 WebSocket 上是否一致？失败后本地快照和 Manager `finish` 是否写入了短期冷却，避免下个请求重复撞同一张坏卡？
6. **多轮续聊连续性**：Anthropic 客户端内建工具/Thinking 签名恢复、Codex `/v1/responses/compact` 影史重建、Chat `reasoning_content` 真实短期缓存（无假占位符）是否在对应通道与降级路径生效？
7. **计价与日志**：`account_pool_price_reference` 是否正确映射美元参考价且不跨币种误算人民币定价？完整日志、思考强度摘要与 `spend_sync_state` 是否按规范记录？
8. **前端契约与文档**：卡片弹窗、Policy Center、批量升级动作、Model Test 与国际化文案是否联调自洽？`docs/handbook/` 所属章节是否同步更新？

---

## 3. 三协议与卡片类型速查矩阵

| 卡片通道 | 入口密钥类型 | Chat Completions | Responses API | Anthropic Messages | 关键约束 |
| --- | --- | --- | --- | --- | --- |
| `cliproxyapi`（Codex / Claude / Gemini / Kimi / xAI / Antigravity / Vertex） | LiteLLM 虚拟 Key 或直接卡片 Key | 原生支持 | 原生支持（按模型/客户端策略约束） | 原生支持（`supported_endpoints` 含 `/v1/messages`） | 遵守各供应商客户端/指纹/thinking 规则 |
| `openai_compatible`（GLM / DeepSeek / Moonshot / 百炼 / 火山 / OpenCode / 通用兼容） | **LiteLLM 虚拟 Key（推荐）** | 原生 Chat 转发 | 自动桥接 `/responses` -> `/chat/completions`（仅当未开启 `passthrough_enabled` 且非 OpenAI/xAI/Azure 原生地址） | 自动桥接 `/messages` -> `/chat/completions`（不经过 `/responses`） | GLM 标准/Coding 站已支持将 Messages `thinking` 转为 GLM Chat 开关与档位；各类编程 Harness（Claude Code、Codex、OpenCode、Cline、Roo Code、Cursor、Aider、Gemini CLI 等）默认开启 `drop_params` 兼容且自动剥离 `top_k`/二轮 `thinking_blocks`；开启 `passthrough_enabled` 则关闭自动桥接、原样透传 |
| `openai_compatible` | **直接卡片 Key (`sk-cpk_`)** | 原生转发至上游 `/chat/completions` | 直发上游 `/responses`（不经 LiteLLM 桥接） | 直发上游 `/messages`（不经 LiteLLM 桥接） | 若兼容上游本身无 `/responses` 或 `/messages` 端点，客户端应改用 LiteLLM 虚拟 Key |

---

## 4. 本地开发与验证避坑指南（Windows 环境）

- **Python 环境**：禁止使用可能触发权限失败的 `uv run`，直接调用项目内既有虚拟环境：
  - LiteLLM 与 gates：`$env:PYTHONPATH='account-pool;.'`; `.local\ci-repair-20261123-236d1ad6c8\test-venv\Scripts\python.exe`
  - `account-pool` 测试：`$env:PYTHONPATH='account-pool;account-pool/tests'`; `account-pool\.venv\Scripts\python.exe`
- **Pytest 临时目录**：Windows 上统一加 `--basetemp=C:\Users\42117\AppData\Local\Temp\pytest-<tag>`，防止清理临时目录报错。
- **PowerShell 语法**：Windows PowerShell 5.1 不支持 `&&`，改用 `;` 或独立命令；含括号路径（如 `src/app/(dashboard)/...`）必须加双引号。
- **静态门禁与一键发布预检**：Python 修改后必须运行 `ruff check`、`scripts/ruff_strict_gate.py --base <head>` 和 `scripts/type_discipline_gate.py --base <head>`；所有涉及发布链路或推送前的整体验证统一通过 `scripts/verify_release_gate.py`（详见 [推送前 CI 门禁规范](ci-prepush-gate.md)）。
- **前端 OpenAPI Schema**：本地运行 `npm run gen:api` 会剥离大量企业版路由导致上千行无关 diff；修改接口模型后应**只对目标 schema 做最小定向编辑**，禁止提交无关的 `schema.d.ts` 全量改动。
- **前端检查**：在 `ui/litellm-dashboard` 下运行 `npx tsc --noEmit` 后记得 `git checkout -- ui/litellm-dashboard/tsconfig.tsbuildinfo`；ESLint 需遵守 `max-lines`（<= 800）和 `no-nested-ternary`；Vitest 须带 `$env:CI='true'` 与 `--pool=forks`；最后跑通 `npm run build`。
- **工作区整洁**：保留并与用户汇报但**不要修改或误提交**工作区既有脏文件/本地产物（例如 `ui/litellm-dashboard/CLAUDE.md`、`.local/`、`%SystemDrive%/`、`docs/superpowers/plans/2026-10-*`）。

---

## 5. 沟通与测试诚实度规范

- **用日常中文写结论**：面向用户解释改动时，先说用户实际遇到的问题和改动后的效果，少堆砌内部函数名或状态字段；技术文件路径用可点击链接给出。
- **明确边界**：如果某项协议仅在本地模拟上游/真实 Router 验证而未对线上/真实供应商发包（如无有效线上测试 Key），必须在汇报中明说“真实上游未实测”，绝不能用 mock 通过代替真实上游验收。
