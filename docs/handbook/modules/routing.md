# 请求分配、租约、排空与结算

## 职责与边界

LiteLLM 保留用户鉴权、原生计价和日志集成，号池网关限制卡片/模型范围并取得 Manager 租约。推理正文由网关转发到 CPA 或兼容上游，不经过 Manager；控制面健康不等于数据面正常

OpenAI 的 `gpt-6-astra/luna/sol`、`gpt-6.1-sol/terra`、`gpt-6.2-astra/sol`、`gpt-6.3-astra`、`gpt-5.6-sol/terra/luna` 和 `codex-auto-review` 共用 Chat、Responses 和 Messages 的推理参数适配。`reasoning_effort`、`thinking`、原生 `reasoning` 及 Messages 的 `output_config.effort` 在对应入口合并校验，冲突或非法值返回 400，不全局丢弃参数，也不把 `max` 静默降为 `high`。Chat 只传递推理强度；摘要、`mode`、`context` 和 `experimental.persistent` 使用 Responses，Messages 通过 Responses 保留摘要显示意图

`thinking.budget_tokens` 按现有阈值转换为推理强度，最低档映射为这些模型支持的 `low`。`gpt-6-astra`、`gpt-6.1-sol`、`gpt-6.2-astra` 与 `gpt-6.3-astra` 不接受关闭推理（`effort="none"` 或 `thinking.type="disabled"`），其余明确支持 `none` 的型号可关闭；`ultra` 不是这里的 API 推理档位。`gpt-6.3-astra` 的 Codex 持续模式（`reasoning.experimental.persistent={"deadline": "24h"}`）仅限 Responses 链路且与 `effort`/`thinking` 互斥，Chat 入口直接返回 400；端到端 Codex OAuth 持续模式仍需将 `account-pool/cliproxy-adapter/sources.json` 固定的 `VVV-345/CLIProxyAPI`（当前 `a628a52688`）同步过上游 `router-for-me/CLIProxyAPI` PR #9187（`cf354bbb0e`）。别名 `codex-auto-review` 的具体可用档位仍由上游校验。不根据名称前缀放开未知型号，不替上游账号开放尚未支持的模型。流式和非流式采用同一套参数规则；本地回归检查实际序列化请求，不代表生产账号额度、权限或网络已通过验收

## 关键入口

[GatewayService](../../../account-pool/account_pool/gateway_service.py)、[租约仓库及 lock_version](../../../account-pool/account_pool/gateway_repository.py)、[控制协议](../../../account-pool/account_pool/gateway_contracts.py)、[LiteLLM 网关](../../../litellm/proxy/management_endpoints/account_pool_gateway.py)、[转发](../../../litellm/proxy/management_endpoints/account_pool_gateway_forwarder.py)、[重试](../../../litellm/proxy/management_endpoints/account_pool_retry.py)、[流式处理](../../../litellm/proxy/management_endpoints/account_pool_stream.py)

## 输入输出与流程

卡片 Key 或受信任的卡片/Key 绑定进入解析，得到候选与策略快照；准入再次核对环境和策略版本、Key、模型冷却、并发与 token 预算，然后签发租约。转发结束后结算，记录请求结果及满足条件的调用证据

会话粘性不允许越权跨卡，模型级和整卡故障要分开处理。流式已输出或可能重复执行工具时，不能像未发送的普通请求一样重放

原生异步 Router 在卡片权限、会话绑定、优先级和排除名单筛选后，先检查当前进程的整卡共享并发槽位，再应用额度、套餐等选卡偏好。同一优先级有空闲候选时避开已满卡，其他模型占用的整卡槽位也计入；全部候选已满或请求只允许一张卡时，保留原来的等待与准入行为。least-busy 只比较本次可用候选的请求计数，未使用过的候选按 0 计算，不再被已排除部署的计数干扰

号池流式 Chat 和 Responses 在返回迭代器后继续占用整卡槽位，直到流结束、显式关闭、上游异常或取消才释放，且只释放一次。拿到流对象不代表请求完成；客户端不应丢弃未关闭的流对象

并发槽位只是进程内的选卡提示，不是跨进程预约，也不保证高并发下绝不排队。实际执行仍需获取共享信号量，并通过 Manager 的数据库租约校验；不会增加并发上限、放宽 Key 范围或自动迁移已绑定的续聊。该优化不能单独证明 `500 upstream error: do request failed` 的网络或上游故障已解决

Responses 按 Key、模型和响应 ID 加密保存可重放历史。每轮成功保存的新响应有独立的 7 天有效期，不刷新旧 ID；读取不会续期。容量淘汰、超限、写入失败或 `store:false` 都可能使历史不可用。按响应 ID 查询原卡，不再维护每张卡的响应 ID 列表；旧版列表由缓存按原有效期自动清理。跨卡迁移时先确认新记录可读，再清理旧记录。压缩前历史使用独立的 1 小时短期缓存，`store:false` 不写入。

虚拟 Key 的 Responses HTTP 和 SSE 优先复用本轮完整输入。带旧 ID 时，本进程用 Key、模型和响应 ID 隔离的短时指纹核对上轮完整可见历史、指令和工具定义，匹配且有新输入就不必读缓存正文。不匹配时仍查原有加密历史，不根据消息条数或助手消息猜测。指纹只含摘要、条数和原部署，最多 1024 条、10 分钟，不写 Redis；包括 `store:false` 在内均不能通过指纹找回正文。进程重启或指纹过期后，如无历史可查，客户端需去掉旧 ID 并自行补齐历史。

换卡只重建准备发给备卡的输入，不改原卡首发。HTTP、SSE 和原生 WebSocket 查找压缩快照时识别 LiteLLM 附加的部署标记，仍按各自 Key 作用域匹配原始密文。未知或过期的压缩块不能凭空展开。续聊输入开头的 `item_reference` 只有按顺序精确匹配已知父轮末尾且后面有新输入时才可合并，不按裸 ID 跨会话查找。

Responses 可迁移客户端工具搜索、补丁和本地 Shell 的已结束记录。保留调用和结果，核对类型、顺序、唯一的 `call_id` 和完成状态；协议允许省略状态时仍须有配对结果。托管执行、未完成、错配、重复或依赖上游容器的记录不可重放。

普通缓存未命中不会单独触发换卡。携带 `previous_response_id` 的续聊需要换卡却无法安全重建历史时，返回 `400 previous_response_not_found`，引导支持恢复的客户端移除旧 ID 并补发完整可重放输入；不携带 `previous_response_id` 的请求无法安全重建时返回 `422 account_pool_conversation_unavailable` 并附带 `x-account-pool-retryable: false`，避免外层网关将其误判为渠道 503 故障而触发全渠道冷却。HTTP/SSE 的 `reason=unsupported_input` 日志附带 `origin_reason`、重建输入中首个失败项的 `input_index`、固定分类 `detail` 以及白名单 `item_type`（未收录统一记为 `other`）与 `sub_reason`，不记录正文、密文或任意客户端类型。关闭回退或无可用备卡等策略限制不伪装为旧 ID 失效，也不能假定所有客户端都会自动补发。

默认开启 `ACCOUNT_POOL_CONVERSATION_DEGRADE_UNKNOWN_ITEMS` 时，虚拟 Key 跨号迁移遇到五类不可原样重放的历史项（非规范/未完成 `web_search_call`、`mcp_*`/`file_search_call`/`code_interpreter_call`/`computer_call*`/`local_shell_call*` 等工具记录、带未知内容块或原账号私有 `file_id` 的消息与工具输出、未完成或格式不支持的 `image_generation_call`、以及其他未知新 `type`）会先递归剥离密文/签名/`file_id`/容器及审批绑定字段并做长度截断，再转为明确标注的只读历史说明消息带往备卡，不静默丢弃历史、不重放副作用；压缩块、未解析 `item_reference` 和不合法的 Codex 客户端工具项仍保持严格拦截。设为 `false` 可恢复全部五类严格拦截。

原生 Responses WebSocket 使用同连接历史。旧 ID 缺少对应的完整历史、允许换卡且有备选、尚未输出时，原卡额度耗尽、订阅过期、账号或模型不可用、租约冷却会触发 `400 previous_response_not_found` 错误帧，支持的客户端可以补发。不会把一次成功的增量续聊当成完整历史，也不在已输出后重放。

Responses 收到明确的旧响应 ID 失效错误时，只有完整、可重放历史可用且本轮尚未输出，才去掉旧 ID 在同一部署重试一次。已完成、可读的原生网页搜索记录可随完整历史转给同模型的 Codex CPA 备卡，缺搜索声明时按请求结构补齐；未完成搜索、外站引用和其他不支持的服务端工具不放行。不为 `store:false` 写入持久历史

同卡重建仍遇额度不足时，按原请求的候选范围、排除名单与回退开关尝试备卡，不携带同卡重试临时排除的备卡列表。所有尝试共享原有次数和截止时间；再次返回旧 ID 失效不循环重试。文字、推理摘要或工具参数已经输出后发生异常，直接结束并报错，不换卡重新吐字。换卡成功后保存新响应的归属，下一轮继续绑定新卡

每次续聊请求最多跨卡切换 5 次；按请求的 `max_fallbacks`（未指定时取路由默认值）与 5 的较小值执行，关闭回退仍有效。同卡旧 ID 重建只消耗总尝试次数，不消耗换卡次数；请求发出前因原卡额度不足而提前迁移也计入换卡次数。第 5 次切换后仍失败就返回错误，不再尝试第 6 张备卡；总尝试次数或截止时间先耗尽时提前停止

换站时请去掉旧站的 `previous_response_id`，带上客户端持有的完整可重放历史重新发送。本站返回新 ID 后，下一轮使用新 ID。旧 ID 明确无法在本站使用且没有可安全重建的历史时，Responses 返回 HTTP 400，错误码为 `previous_response_not_found`。普通缓存未命中、卡片不可用或限流不等于旧 ID 失效。只有增量、工具引用或不可移植签名时不要自动重放；客户端不支持重发时，需手动补齐可见历史或新开会话

多卡故障切换、短冷却与无损续聊补充约束：
- **默认重试与跨卡范围**：卡片与网关路由默认 `session_affinity=true`、`fallback_enabled=true`、`retryable_statuses=(408, 429, 500, 502, 503, 504, 529)`（保持 `403` 不在其中，避免 Cloudflare 1010 误重试或盲目换卡），内部转发策略 `ForwardRetryPolicy` 同步将 `529` 纳入 `server_error` 同卡重试；`max_attempts` 表示**单卡同卡重试次数**（HTTP 与 WebSocket 均已统一语义，设为 `1` 时只要开启 `fallback_enabled=true` 即可在 10 个候选与 90 秒截止时间内立即切到下一张可用卡；额度耗尽、订阅过期、旧响应 ID 失效或无可用备卡时立即换卡或尽快报错，不在原卡冷却上干等；暂时性故障的额外退避/重试等待预算压在 12 秒内，上游建连与 WebSocket 握手上限为 10 秒，同时保持正常慢速推理的 `request_timeout_seconds` / `read_timeout_seconds` 不变；WebSocket 在尚无可见输出前收到 `rate_limit_exceeded`、`server_error`、`overloaded_error` 等可重试错误帧时同样自动切换备卡并在日志保留真实状态码与失败原因，而 4xx 参数错误或已输出内容后的错误不换卡）；带客户端工具且历史完整可安全重建的请求（`failover_rebuildable`）在尚未输出前，同卡重试预算耗尽或遇到连接建立前 `RemoteProtocolError` / `quota_exhausted` / `subscription_expired` / `account_unavailable` / `model_unavailable` 时允许自动切换备卡；外层 Router 内部转发已经选定目标卡时，网关以目标卡为准并用 `allow_session_rebind` 把旧会话粘性改绑到新卡，避免被原失败卡的会话粘性拦截成 503
- **多卡即时短冷却**：多卡池内某卡返回可重试失败且最终切换/`retry-exhausted` 时，外层 Router 本地快照立即写短期模型冷却（`account_unavailable` / `model_unavailable` / `subscription_expired` 默认 60 秒，`rate_limit` / 耗尽后 `upstream_unavailable` 默认 15 秒，取 `Retry-After` 最大值；单卡池不触发局部自锁），定期对账同步时会保留尚在有效期内的本地短冷却而不固化已解除的数据库冷却；Manager `finish` 亦为耗尽后的 `rate_limit`、`upstream_unavailable` 与 `model_unavailable` 保底写入 15 秒 / 60 秒冷却，避免后续请求立刻重复撞向刚失败的卡
- **默认降级续聊与 `/v1/responses/compact` 影史**：默认开启 `ACCOUNT_POOL_DEGRADED_CONTINUATION` 时，明确分类的 `account_unavailable`、`model_unavailable`、`subscription_expired`、`rate_limit` 与重试耗尽的 `upstream_unavailable` 均可触发安全历史迁移（裸未分类异常与 `request_rejected` 仍不降级）；本网关转发的 `/v1/responses/compact` 会把压缩前可见历史按 Key + 密文摘要短期缓存，换卡遇到该压缩块时可无损展开重建，外部陌生压缩密文仍按设计拒绝。
- **Chat 真实思考缓存**：网关在按 Key + 会话标识（`x-session-id` 等）及前置对话摘要隔离的短期内存缓存中保存自身观察到的助手 `reasoning_content`（非流式及流式 delta），下轮客户端漏传时按同上下文指纹原值回补；遇到同名碰撞歧义或外部历史绝不填假或错填，原生 `/v1/messages` 本地 Token 预算结算同步计入 `cache_read_input_tokens` 与 `cache_creation_input_tokens`。
- **三协议支持与卡片连通性测试**：CPA 卡片支持 Chat / Responses / Anthropic Messages 原生处理；仅 Chat 的 `openai_compatible` 卡片在虚拟 Key 下自动桥接 `/v1/responses` 与 `/v1/messages` -> `/chat/completions`，卡片模型测试接口与前端弹窗现同步支持 `chat`、`responses`、`messages` 三种协议。

## 配置与最小使用

Responses 的降级续聊和调用前迁移同样遵守原卡的换卡开关：额度耗尽由 `quota_switch_project` 控制，其他可迁移故障由 `fallback_enabled` 控制。并发执行前拒绝仍保留 `account_unavailable` 加 `quota_switch_project` 的既有换卡特例，不因开启降级续聊而绕过管理员关闭的策略

先在已授权的测试卡核对启用模型与并发，再用该卡作用域的 Key 测试正常网关入口。Manager token 只用于内部管理，不能当成推理 Key

真实请求会消耗额度并可能产生费用，必须另有授权。最小检查要记录卡片、模型、请求 ID、完成状态和结算结果，不能只看 HTTP 200。文档任务只引用[现有网关测试](../../../account-pool/tests/account_pool/test_gateway_service.py)，不发送上游请求

## 依赖与改动影响

路由依赖生命周期、策略、额度、凭据归属和数据库租约。改变准入理由、快照字段或重试边界时，须同步 LiteLLM 协议与结算调用方，保留用户限制、计价与原请求归属

## 热路径资源与时限

Manager 在应用生命周期内按事件循环和完整数据库 DSN 复用 PostgreSQL 连接池，每个进程的短查询池最多 10 个连接，借用等待最多 30 秒；跨请求的 OAuth、卡片和出口长操作锁使用独立的 6 个连接名额，满载立即返回可重试的 503 和 Retry-After: 1，不在已有锁内等待新名额。两池合计最多 16 个连接。池连接的 SQL 超时最多 30 秒，DSN 已配置的更短超时保持不变；事务异常或取消后归还连接，应用退出关闭连接池。候选策略与凭据归属批量读取，准入仍重新检查权限、版本和冷却，并保留防超卖行锁

LiteLLM 网关分开复用控制面、直连上游和按代理隔离的 HTTP 连接池，不保存上游 Cookie 或跨卡默认认证。代理池有界，不淘汰仍被使用的客户端。请求取得租约后的 DNS、准备、连接和流式读取共用截止时间，不在前置准备超时后继续调用上游

请求结束先从已收到的用量计算 token 和费用，再结算数据库租约；后续 LiteLLM 记账及全量日志 I/O 不再占住卡片并发槽，失败或取消也不会再次 finish 同一个租约。日志保存完成后，仅回写原请求的 full_log_state 和 spend_sync_state，不重复 finish、结算或改写 token 与费用；此内部接口沿用 Manager 鉴权。Manager 内部的预算、冷却、准入事务没有拆开。WebSocket 完成或取消的终止帧可见前归还槽位，日志仍在发帧后保存；同一个连接下一轮重新准入。日志保存仍有原来的有界等待，不能把结算成功当作日志也已写完；取消后的清理任务保留等待者，在客户端关闭前完成，应用退出先排空清理。号池网关在取得租约前限制每进程最多 100 个在途请求，等待者仍受原有请求取消和服务超时约束；这不提高卡片并发上限，也不保证排队请求全部成功

Manager 连续故障会使新请求返回 503 和 Retry-After，不缓存准入结果，也不在网关本地伪造租约。resolve 和 acquire 分别累计连接故障、超时及 Manager 5xx，resolve 成功不能清掉 acquire 的故障；业务拒绝、本地连接池等待和配置错误不算 Manager 故障。只有实际调用领取半开探针，取消只归还探针而不宣称恢复，过期或旧代际的成功回包不能关闭新熔断。单次观察另有 15 秒总时限，Manager HTTP 单次 I/O 10 秒、本地池等待 1 秒；finish 不受熔断阻拦

WebSocket 在接受连接前遇到熔断或控制面错误，使用 ASGI 拒绝响应返回 HTTP 503 和 Retry-After，未达到熔断阈值也返回 Retry-After: 1，达到后返回剩余冷却时间；不再让 accept 前的 close(1013) 被客户端看成 403；已接受连接的错误仍按原 WebSocket 关闭协议处理。发布门禁的根目录冻结开发依赖包含 psycopg-pool，不依赖额外手工安装 Manager 包

配置文件的读取、YAML 编解码和原子写入在工作线程完成，配置写入和失败补偿结束前仍持有注册锁，不因调用方取消而留下失去锁保护的写线程

## 风险与禁止事项

维护门禁在环境行锁内持久化，`phase != verified` 时拒绝新准入。安装门禁后先释放环境行锁再等在途租约排空；结算仍需该行锁，持锁等待会形成阻塞。排空前不得停止 CPA 或禁用其在途凭据，也不得通过永久降低并发掩盖升级问题

## 测试与通过标准

[网关行为](../../../account-pool/tests/account_pool/test_gateway_service.py)、[真实 PostgreSQL 排空](../../../account-pool/tests/account_pool/test_runtime_rollout_postgres.py)及 [LiteLLM 集成测试目录](../../../tests/test_litellm/proxy/management_endpoints/)。通过标准包括：旧快照/撤销 Key 被拒绝，新门禁拒绝新租约，原租约正常结算，恢复不越过原卡片和模型范围

## 故障排查

HTTP 准入时，候选全部并发满且未发出请求，剩余时间允许时只等 150 毫秒后重新准入一次；仍满返回 503 和 `Retry-After: 1`。纯模型冷却对外返回 429 和 `account_pool_model_cooldown`，内部转发保留 503，并附最短已知等待秒数，不再记为额度耗尽。503 仅在有明确结构化额度码时按额度处理，普通服务异常仍走故障策略。

只有明确的配置版本冲突才在发送前重新解析一次权限和候选；其他冲突原样拒绝。已同步卡片只改名不下发路由配置。兼容卡明确的自动冷却到期后可由正常请求验证，完整成功解除、上游故障续冷。无明确权限码的 403 整卡等待 60 秒；401、402 和明确拒绝保留至少 300 秒，更长的 Retry-After 优先。

configuration 拒绝先查版本、待同步配置、Key 与维护门禁；concurrency 查有效租约；cooldown 查具体模型及运行时冷却。draining 停住时按请求 ID 查超时与结算，不先杀容器，也不直接删除租约行伪造“排空”

## 恢复与回滚

进程重启不自动解除持久门禁；只在固定目标的运行时核验成功后放行。切换失败保留新 Manager 以识别门禁，按[同版本续跑](../deployment.md)恢复，不能用旧 Manager 忽略门禁来恢复流量
