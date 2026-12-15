# LiteLLM 号池项目编码规范

开始前先读[项目工作约定](docs/handbook/harness-guide.md)。本文件只补充编码与上游贡献要求，不另定分支、提交、推送或部署流程。反馈任务先读[共享反馈工作流](docs/FEEDBACK_WORKFLOW.md)。

## 实现与测试

- 优先保证正确性和安全性。小范围修改沿用现有风格，不为一次调用增加抽象，不顺手重构无关代码。注释只解释不明显的约束、工具标记及有理由的待办；模块要求的文件说明按模块规范写。
- 用小函数、组合、依赖注入和提前返回降低嵌套。优先用标准库或官方 SDK。内部可预期失败用明确的结果类型表达，在边界映射为既有异常或 HTTP 契约。不要改变现有公开接口来迎合编码偏好。
- Chat、Responses 和 Messages 共用的格式识别与转换先查现有适配器和 prompt templates。新增模型按任务指定版本或仓库中可核对的型号验证，不因存在更新型号而替换用户指定的模型。
- 修复先写能重现问题的测试，再验证修复；新增功能覆盖用户可观察的结果和关键失败路径。优先注入测试依赖。不要用增加测试数量代替有效断言。
- [LiteLLM 单测](tests/test_litellm/readme.md)按源码路径定位，优先补到已有文件。只有没有对应测试时再按本目录命名新建。端到端测试遵守 [E2E 规范](tests/e2e/CLAUDE.md)。

## Python 与检查

- 行宽 120。显式标注参数和返回类型。外部数据在边界用 Pydantic 模型或 TypeAdapter 验证，避免让 Any、未指定类型的容器流入核心逻辑。
- 新代码优先使用不可变值、元组、冻结的 dataclass 和带标签的联合类型；用 match 和 assert_never 覆盖分支。遵守 LIT001/002、Final（LIT010）、不重绑或修改参数（LIT011）和 TypedDict 的 ReadOnly（LIT012）要求。
- 不用裸忽略或 `# type: ignore`。无法避免的抑制须指明规则和原因，例如 `# pyright: ignore[reportArgumentType]  # 原因`。自定义规则的 mutable-ok、rebind-ok、writable-ok 也要说明理由。
- 修复预算内问题时，在仅包含本次修复的环境运行 `make lint-budget-update`，审阅并提交下降的预算，不放宽上限。`make check` 输出的日志路径可用于排查，检查排队时等待已有任务，不禁用并发限制。

## 兼容性与交付

- Prisma 迁移在代理启动时同步运行，默认只改结构，不在大表重写数据。确有上界的小规模数据迁移必须说明边界并通过[迁移检查](tests/code_coverage_tests/check_migrations_no_data_rewrites.py)。
- CI 的外部工具固定版本、完整下载地址和校验和，优先用官方 SHA-256 文件验证。不要把下载内容直接管道交给 Shell 执行。
- 提交信息和 PR 标题用 Conventional Commits，不添加工具署名。对外内容不包含客户身份、私密请求或凭据。

## 仅在用户要求向上游 LiteLLM 贡献时

确认目标仓库和基准分支，上游默认 PR 基准为 `litellm_internal_staging`，不改变本项目工作分支。先读[PR 模板](.github/pull_request_template.md)或对应的 [Issue 模板](.github/ISSUE_TEMPLATE/)，按模板填写，已有工单才引用编号。后续提交同步更新 PR 描述。

修复证据说明用户如何复现和观察结果，区分自动化测试与实际操作。提供脱敏的本地请求结果或页面操作步骤。上游希望看到真实调用不构成调用付费服务的授权。
