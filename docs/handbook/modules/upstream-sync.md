# LiteLLM、CLIProxyAPI 与 Cockpit 源码维护

「上游更新」已从号池下线。旧链接 `/ui/account-pool?tab=upstream-sync` 显示仪表盘。管理端不再检查上游版本或调度分析、审阅和晋升任务。下线不删除历史报告，也不关闭版本管理的镜像更新。

- **源码维护**：按[手工维护说明](../../../account-pool/docs/upstream-updates.md)核对固定来源、适配补丁和目标提交。
- **产品发布**：[发布工作流](../../../.github/workflows/publish-deployment-images.yml)仍校验四组件镜像。核对[统一镜像说明](../../../deploy/UNIFIED_IMAGES.md)与[更新手册](../../../deploy/UPDATE_RUNBOOK.md)，分别确认发布、部署、逐卡升级及恢复条件。
- **本地验证**：[接口下线](../../../account-pool/tests/account_pool/test_upstream_sync.py)、[构建身份](../../../account-pool/tests/test_cpa_build_identity.py)、[四组件清单](../../../account-pool/tests/test_release_manifest.py)、[发布门禁](../../../account-pool/tests/test_release_workflow.py)。

## 三项目同步基线（2026-12-18，北京时间）

本地对照提交：`2ba241362483324612cc667630cdce294cbecbc4`。下表区分**已采用的代码来源**与**仅观察到的版本**。同步前用上次观察的完整 SHA 比较增量；实际移植并通过验证后才更新采用记录。不要把版本号、最新分支或已观察提交当成已部署版本。

| 项目 | 当前项目的来源 | GitHub 最新正式发布（观察值） | 默认分支 HEAD（观察值） |
| --- | --- | --- | --- |
| LiteLLM | 本地声明 1.100.0；与官方主线的共同祖先 [`4ba8517134816b98a040300032e7e0185ccffbc7`](https://github.com/BerriAI/litellm/commit/4ba8517134816b98a040300032e7e0185ccffbc7)，另有定向移植，并非原版 v1.100.0 | v1.114.0 · [`e21b5480b762fceb9caad1ff14c109a17fc7e1e2`](https://github.com/BerriAI/litellm/commit/e21b5480b762fceb9caad1ff14c109a17fc7e1e2) | `7dc675d3b671ce9d5981be1bd87d9625cc58047d` |
| CLIProxyAPI | [VVV-345 fork 的固定提交 `b3c954b63df09156ac2ac52ad038b3dc3a20748f`](https://github.com/VVV-345/CLIProxyAPI/commit/b3c954b63df09156ac2ac52ad038b3dc3a20748f) + 本地补丁；与官方的共同祖先 [`81e1b5374f99c212f196f34956eeed964a46b8fa`](https://github.com/router-for-me/CLIProxyAPI/commit/81e1b5374f99c212f196f34956eeed964a46b8fa) | v8.1.30 · [`1d06808f80338e2c108c1beb77bc4835780ab459`](https://github.com/router-for-me/CLIProxyAPI/commit/1d06808f80338e2c108c1beb77bc4835780ab459) | `1d06808f80338e2c108c1beb77bc4835780ab459` |
| Cockpit Tools | 仅复用 v1.3.73 后一个提交 [`76fbea02ba8ab5a071205a0bfa59ef4db5cc64b4`](https://github.com/jlcodes99/cockpit-tools/commit/76fbea02ba8ab5a071205a0bfa59ef4db5cc64b4) 的部分代码，并非整个客户端 | v1.6.2 · [`d28f49ecc2b7bcc1d876129cc91e0962b2906c79`](https://github.com/jlcodes99/cockpit-tools/commit/d28f49ecc2b7bcc1d876129cc91e0962b2906c79) | `d62beb45f1e4376b00e54615595e9ec087fa0d02` |

[适配来源清单](../../../account-pool/cliproxy-adapter/sources.json)中的 `official_upstream_observed_head` 为 CPA v8.0.39（`ceb045a129d43f805e93a5e4aef3a59b108f34f7`），仅是旧观察点。构建仍看 fork 提交和配套补丁哈希。Cockpit [v1.3.76](https://github.com/jlcodes99/cockpit-tools/releases/tag/v1.3.76) 起统一使用 Rust 网关，原 Go 目录已移除；后续按协议行为对照，不直接替换来源提交。复用前核对[许可与范围](../../../account-pool/cliproxy-adapter/NOTICE.md)。
