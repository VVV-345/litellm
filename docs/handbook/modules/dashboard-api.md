# Dashboard、管理 API 与原生 LiteLLM 集成

## 职责与边界

页面装配、API 请求、查询缓存和业务控件分层。号池复用原生 LiteLLM 管理鉴权、HTTP 客户端、路由、计价、日志和 UI 设计，不复制一套原生网关，也不把所有供应商能力描述成 CPA 卡片能力

## 关键入口

[页面装配](../../../ui/litellm-dashboard/src/app/%28dashboard%29/account-pool/page.tsx)、[功能模块](../../../ui/litellm-dashboard/src/features/account-pool/)、[API 客户端](../../../ui/litellm-dashboard/src/features/account-pool/api/AccountPoolApi.ts)、[查询键](../../../ui/litellm-dashboard/src/features/account-pool/hooks/accountPoolQueryKeys.ts)、[LiteLLM 管理接口](../../../litellm/proxy/management_endpoints/account_pool_endpoints.py)、[Manager API](../../../account-pool/account_pool/api.py)、[Manager 装配](../../../account-pool/account_pool/app.py)

## 输入输出与流程

用户按既有权限进入号池，UI 经 LiteLLM 管理 API 转发到 Manager；内部 Manager token 不暴露给浏览器作为通用凭据。表单显式保存后展示成功/失败并失效对应查询；前端乐观显示不能替代后台任务完成

卡片、认证、额度、代理、上号、插件、反馈、上游和发布拥有各自状态。Key、日志、路由和运行设置页面引用功能组件，不反向依赖号池 page.tsx；字段调整还要同步管理协议和生成类型

## 配置与最小使用

前端启动与环境见[开发说明](../development.md)。最小只读检查是在页面查看卡片、版本和任务，并核对 API 的实际响应、用户身份及加载状态；不点击兑换、删除、发布或刷新凭据来验证文档

管理员在「模型和端点 -> 已启用模型价格」查看已启用卡片选定的模型和参考价。同一供应商目录中的同一模型合并为一组，保留地区、币种及价格档位；没有匹配的条目显示「暂无匹配价格」。该页复用现有模型价格目录，不改变套餐扣费、网关计价或「全部模型」的部署列表。完整价目可在「高级连接与路由 -> 重新加载价格数据」查看

参考价目录保留运行时部署条目，其余条目按固定来源顺序按型号合并，先命中的来源覆盖后续来源：1. OpenCode / OpenCode Go 卡片公布的美元价（`provider`）；2. 核实过的官方参考价（`official`）；3. 随前端打包的 BaseLLM 国内站人民币价（`basellm`，仅收带人民币标记的 `bigmodel.cn`、`moonshot_cn`、`minimax_cn`、`volcengine`）；4. LiteLLM 运行时价目表（`catalog`）；5. BaseLLM 国际站美元价（`basellm`，补齐 `zai`、`moonshot`、`deepseek` 的缺口）。BaseLLM 快照随源码打包，发版前在仓库根目录运行 `.venv/Scripts/python.exe scripts/sync_basellm_reference_prices.py` 刷新并随代码提交，运行时不联网下载；OpenCode 卡片在刷新模型列表时记录 `published_prices`，已停用卡片仍留在合并目录中以保留既有「API 参考估算」，只有能管理号池的管理员会在「全部模型」和「价格数据」加载卡片公布价

GLM 同一型号在「已启用模型价格」中只显示一组，按启用卡片的实际端点列出智谱国内或 Z.AI 国际的价目。同一张卡重复选择同一型号的不同写法只计一次。「全部模型」保留各个部署，成本列分别列出部署费率及匹配的 API 参考价。号池 Manager 和代理升级后，下一次成功同步会为已有卡片按原部署 ID 补齐参考价标识，不改转发名或自定义费率。未识别的兼容端点不会因为使用 OpenAI 接口格式而套用 OpenAI 价格

号池卡片分开显示「日志费用」和「API 参考估算」。估算按所选周期内每个实际处理请求的卡片、模型和当前目录单价统计，缓存命中从普通输入中扣除，不同币种分别显示。无法归属模型、缺少可用 Token 明细或无法确定适用费率的请求标为「未估价」，不当作免费。旧请求使用相同的只读规则，无需重建卡片。目录估算不改变日志、额度或套餐账单

本地 UI 测试在 `ui/litellm-dashboard` 目录执行，预期退出 0；它使用本机 fixture，不等于线上操作通过：

```sh
node node_modules/vitest/vitest.mjs run src/features/account-pool/components/credentials/AccountPoolAuthorizationPanel.integration.test.tsx
```

## 依赖与改动影响

依赖 Manager 契约、LiteLLM 权限与管理代理、OpenAPI 类型和共享查询键。更改保存后刷新范围时，要验证切页返回、切换用户和退出登录，避免旧缓存或跨用户串数据。源类型、测试类型、生产构建与浏览器实际交互分开记录

## 风险与禁止事项

不在 UI 打印 token，不在模块局部创建一套重复客户端或控件。不因前端包装无调用方就删除服务端 API，不依赖已撤销的 `src/lib/http/api-modules` 目录。生成链接、点击保存或拿到 200 不等于 OAuth、配置或发布已完成

## 测试与通过标准

[功能测试目录](../../../ui/litellm-dashboard/src/features/account-pool/)、[前端脚本](../../../ui/litellm-dashboard/package.json)及 [LiteLLM 接口测试](../../../tests/test_litellm/proxy/management_endpoints/)。应覆盖权限、加载/失败状态、显式保存、查询失效、手动回调和重复渲染；不能用截图代替契约测试，也不能用 mock 替代真实账号验收

## 故障排查

页面与后台不一致先查当前用户、API 返回和 query key，再查任务及配置版本。只在页面有问题时定位缓存或组件；接口已返回 pending/error 时转查对应后台模块。浏览器或本地代理自身错误不直接归因于模型供应商

## 恢复与回滚

保留接口字段和持久化契约，在本分支做最小修复及独立提交。前端回滚不改变后台任务、数据库或认证卷，版本不兼容时停止发布，不靠缓存清空或改文案伪装恢复


## 仪表盘统计范围与卡片摘要

号池调用统计可选择近 1、7、14、30、90 天，默认 30 天。`GET /account_pool/dashboard?days=N` 的 N 范围为 1 至 90，汇总和逐卡数据使用相同时间下界；更换天数使用独立查询缓存。代理网关延迟仍明确标注近 7 天，供应商额度仍独立刷新，不与调用量统计混用

数字默认以 K/M/B 简写，可切换完整数字；切换仅影响展示，不改变计费或统计数据。卡片直接显示出口代理、请求总数、失败数、Tokens 和成功率。额度重置、查看卡片日志使用小按钮，重置仍打开原确认流程，不直接消耗权益

### 卡片榜单

代理管理员可以从侧边栏查看只读榜单。每行对应一个卡片 ID；按供应商筛选或勾选「同供应商排在一起」后仍可点击列头排序。5 小时和周额度取最近展示快照的同周期最低剩余百分比，缺失显示「—」，旧快照带提醒。「平均请求耗时」是所选 1、7 或 30 天内已归属该卡的完整请求平均时长，不是网络 RTT。悬停或键盘聚焦卡名可看重置时间、启用模型及成功/失败数。榜单复用号池和标准请求统计，不触发额外上游测速。「成本优化」和「技能」不在控制台展示，不删除后端配置或历史数据。
