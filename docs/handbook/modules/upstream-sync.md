# CLIProxyAPI 与 LiteLLM 源码维护

「上游更新」已从号池下线。旧链接 `/ui/account-pool?tab=upstream-sync` 显示仪表盘。管理端不再检查上游版本或调度分析、审阅和晋升任务。下线不删除历史报告，也不关闭版本管理的镜像更新。

- **源码维护**：按[手工维护说明](../../../account-pool/docs/upstream-updates.md)核对固定来源、适配补丁和目标提交。
- **产品发布**：[发布工作流](../../../.github/workflows/publish-deployment-images.yml)仍校验四组件镜像。核对[统一镜像说明](../../../deploy/UNIFIED_IMAGES.md)与[更新手册](../../../deploy/UPDATE_RUNBOOK.md)，分别确认发布、部署、逐卡升级及恢复条件。
- **本地验证**：[接口下线](../../../account-pool/tests/account_pool/test_upstream_sync.py)、[构建身份](../../../account-pool/tests/test_cpa_build_identity.py)、[四组件清单](../../../account-pool/tests/test_release_manifest.py)、[发布门禁](../../../account-pool/tests/test_release_workflow.py)。
