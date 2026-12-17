# 业务镜像发布工作流

[publish-deployment-images.yml](publish-deployment-images.yml) 负责业务镜像构建及发布，独立于源码维护和服务器部署。更改工作流需检查权限、执行 ref、不可变产物、失败结论和固定 SHA 的 action。

先读[项目约定](../../docs/handbook/harness-guide.md)和[统一更新手册](../../deploy/UPDATE_RUNBOOK.md)。在仓库根目录用项目 Python 环境验证发布门禁：

```bash
python -m pytest --noconftest account-pool/tests/test_release_workflow.py -q
```
