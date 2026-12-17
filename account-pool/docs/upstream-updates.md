# CLIProxyAPI 与 LiteLLM 源码维护

号池已下线「上游更新」。控制台不再检测官方版本、生成审查包或发起合并，Manager 和网关不再提供相关接口，也不再需要配置专用 GitHub Token。历史报告不迁移、不删除。项目版本管理、自动发布及逐卡升级仍按[统一更新手册](../../deploy/UPDATE_RUNBOOK.md)执行。

## 手工维护

- LiteLLM：以本项目业务分支为基线，核对 `BerriAI/litellm` 的目标提交、差异和依赖，按需移植。不要用官方最新分支覆盖号池定制代码。验证管理权限、路由、计费、日志与数据兼容。
- CLIProxyAPI：核对 `router-for-me/CLIProxyAPI` 的[固定来源](../cliproxy-adapter/sources.json)、[适配补丁](../cliproxy-adapter/settings-adaptation.patch)和[应用脚本](../cliproxy-adapter/apply.py)。检查源码修订、补丁哈希和发布镜像身份，保留现有账号凭据、代理和网络。其他仓库的工作流不由本项目管理。
- 修改源码、推送、构建镜像、部署、验证卡片是不同操作。按[项目约定](../../docs/handbook/harness-guide.md)分别确认授权和验证范围，不能把本地测试通过当作已上线。

## 2026-10-17：加密思考续聊修复的定向移植

本次以业务提交 `57895bd24a8cd378b09ca057e45fce39714eb8ba` 为基线，只移植以下官方修复及必需的共享方法，不整体升级官方分支：

| 官方 PR | 合并提交 | 接入行为 |
| --- | --- | --- |
| [#43015](https://github.com/BerriAI/litellm/pull/43015) | `e450f2d54c113a962c38e32cf3d0d29341991c3e` | 普通路由的原部署不可用且无同凭据边界候选时，移除不兼容的加密 reasoning，保留可读历史；支持运行时关闭全局加密亲和性 |
| [#43781](https://github.com/BerriAI/litellm/pull/43781) | `2ed9761921aae3062c28b861ca2fa3eb8006554e` | 针对已选部署筛除混合来源的 reasoning，保留可接受的加密内容与其他条目的可读摘要 |
| [#45393](https://github.com/BerriAI/litellm/pull/45393) | `8a176c0f0ac8c82b02b5c13dde894091a4846b0f` | fallback 按目标凭据边界清理思考，尊重目标 order；流式回退保留来源身份；过滤客户端伪造的 fallback 控制字段 |

号池兼容边界：保留 `EncryptedContentOriginUnavailableError` 及 `Conversation` 的受控恢复路径。号池缺少可用原卡时，仍由已有权限范围、换卡开关、额度状态和历史完整性校验决定是否重建，不直接放行其他健康卡片。原卡仍可用时应用官方逐项筛除逻辑。关闭全局加密亲和性不会关闭模型组单独启用的设置，也不会删除其他 Router 仍需使用的回调

本分支仍使用原有私有方法名和流式封装接口，未引入官方无关的批量重命名。未改变数据库、持久化配置、鉴权、计费、网关同卡重试次数或已输出后不再重放的号池规则。带 `previous_response_id` 的号池恢复仍要求现有可用历史缓存

回归覆盖：原部署不可用、未知来源、混合来源、同凭据边界保留、order 切换、原生与桥接流式回退、工具调用及结果保留、运行时开关、客户端控制字段过滤，以及现有号池额度/权限/计费/不可重放请求测试

这次接入不解密外站隐藏思考，也未扩展本地 `unsupported_history:input[0]:invalid_item_or_tools` 校验器的格式支持。自动化测试使用替代上游，不代表外站真实旧会话或生产服务器已经验收。提交、镜像构建、部署和真实会话验证须分别确认
