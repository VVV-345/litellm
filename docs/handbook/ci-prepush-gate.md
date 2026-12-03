# 推送前 CI 门禁与构建规范

推送 `CLIProxyAPI分支` 会自动触发 [publish-deployment-images.yml](../../.github/workflows/publish-deployment-images.yml) 中的 `verify-quota` 门禁以及四组件镜像构建。本规范将远端门禁左移到本地，防止“只跑了局部单测就直接 push，等远端跑 10 到 20 分钟才报错”。

---

## 1. 远端高频报错复盘（为什么必须本地预检）

统计本分支历史失败构建，9 成以上都落在 `verify-quota` 阶段，常见原因集中在以下五类：

1. **Workflow 用例名陈旧**：修改或重命名测试函数后，忘记同步更新 [publish-deployment-images.yml](../../.github/workflows/publish-deployment-images.yml) 中的 `::nodeid`，导致远端 `pytest` 直接报 `ERROR: not found`（exit code 4）
2. **跨模块旧测试与契约未同步**：只跑了当下改动模块的测试，未跑 `verify-quota` 点名的联调与契约文件（如 `test_account_pool_integration.py`、`test_account_pool_native_routing.py`、`test_account_pool_gateway.py`、`test_contracts.py` 或前端 Vitest 集成用例），直到远端全量门禁才暴露断言冲突
3. **本地环境与 CI 口径不一致**：混用了 `account-pool/.venv`（缺少根目录 `openai` / `litellm` 依赖）去跑跨包测试，或者漏设 `CI=true`、`TZ=Asia/Shanghai`、`LITELLM_LOCAL_MODEL_COST_MAP=True`
4. **锁文件与兼容检查漂移**：改了 `pyproject.toml`、`package.json` 或数据库模型/默认策略字段，却未同步更新 `uv.lock`、`package-lock.json` 或 [release_compatibility.py](../../account-pool/account_pool/release_compatibility.py)
5. **前端类型与构建未自检**：改动 Dashboard 组件或类型后未跑 `tsc --noEmit` 与 Vitest，导致组件集成测试或镜像构建失败

---

## 2. 唯一事实源与一键本地门禁脚本

不再在多个命令文档之间手工复制几十行测试列表。本地统一使用 [scripts/verify_release_gate.py](../../scripts/verify_release_gate.py)，直接读取 `.github/workflows/publish-deployment-images.yml` 作为唯一清单，并内置 AST 校验、隔离环境、Windows/Linux 兼容路径和并发分桶。

### 2.1 Commit 前必跑（快速门禁，约 10 到 30 秒）

每次本地提交代码前必须先通过快速门禁（会自动校验 workflow 全部文件路径、AST `::nodeid`、全部后端 `pytest --collect-only`、`braces-security`、`release_platforms.py`、`image_ref.py`、`test_release_workflow.py`、`git diff --check` 以及本次改动的 `ruff` / 类型门禁）：

```powershell
# Windows（仓库根目录）
.local\ci-repair-20261123-236d1ad6c8\test-venv\Scripts\python.exe scripts/verify_release_gate.py --mode quick
```

```bash
# Linux / macOS（仓库根目录）
uv run --no-sync python scripts/verify_release_gate.py --mode quick
```

说明：若仅验证当前尚未提交的本地工作区改动与 `HEAD` 差异，可附带 `--base HEAD`。

### 2.2 Push 前必跑（全量发布门禁，约 8 到 12 分钟）

在用户明确授权执行 `git push` 之前，如果本地尚未对本次待推送范围跑过全量门禁，**必须先执行 `--mode full`**（按 `verify-quota` 同等隔离变量 `CI=true`、`TZ=Asia/Shanghai`、`LITELLM_LOCAL_MODEL_COST_MAP=True` 并行跑完所有 Python 用例与所有前端 Vitest 批次）：

```powershell
# Windows（仓库根目录）
.local\ci-repair-20261123-236d1ad6c8\test-venv\Scripts\python.exe scripts/verify_release_gate.py --mode full --workers 4
```

```bash
# Linux / macOS（仓库根目录）
uv run --no-sync python scripts/verify_release_gate.py --mode full --workers 4
```

也可按需单独复跑某一段：

- 仅跑全部后端门禁：`scripts/verify_release_gate.py --mode backend --workers 4`
- 仅跑全部前端门禁：`scripts/verify_release_gate.py --mode ui`（可加 `--with-tsc` 同时检查 TypeScript）

---

## 3. 按改动范围的补充必查项

| 改动内容 | 本地额外必做检查 | 常见踩坑 |
| --- | --- | --- |
| 新增、重命名或删除测试文件 / 测试函数 | 全仓搜索 `.github/workflows/` 是否引用了旧名；运行 `--mode quick` | 修改行为后，顺手搜一遍 `tests/` 是否有其他文件断言了旧报错或旧行为 |
| 修改 `pyproject.toml` 或 `account-pool/pyproject.toml` | 同步更新对应 `uv.lock`，确认根目录依赖包含 `psycopg-pool` 锁定版本 | CI 使用 `--frozen` 安装，只改 `pyproject.toml` 必然失败 |
| 修改 `ui/litellm-dashboard/` 代码 | 跑 `--mode ui --with-tsc` 和 `npm run build`；接口字段变更只对 `schema.d.ts` 做最小定向编辑 | 禁止跑全量 `npm run gen:api` 提交无关 diff；记得还原 `tsconfig.tsbuildinfo` |
| 修改 `account_pool` 持久化模型、默认值或 SQL | 核对 [release_compatibility.py](../../account-pool/account_pool/release_compatibility.py)，并跑 `account-pool/tests/test_release_policy_upgrade.py` | 启用或新增会破坏旧版反序列化的字段前须先审查双向兼容 |
| 修改 `Dockerfile` 或 `account-pool/cliproxy-adapter/` | 跑 `tests/test_litellm/test_dockerfile_non_root.py`、`account-pool/cliproxy-adapter/image_ref.py`、`account-pool/tests/test_cpa_build_identity.py` | 修改适配补丁后必须同步更新 `sources.json` 中的 `patch.sha256` |
| 修改工作流 YAML | 跑 `pytest account-pool/tests/test_release_workflow.py` 与 `--mode quick` | 保持非阻塞失败门禁、固定 SHA action 与不可变 manifest 规则 |

---

## 4. 本地门禁与远端 CI 的能力边界

为保证验收诚实，必须明确区分“本地 `--mode full` 已验证”和“只有远端 GitHub Actions 才会验证”的项目：

1. **PostgreSQL 真实库用例**：远端会拉起 `postgres:16.10` 并注入 `PROXY_CATALOG_TEST_DATABASE_URL`。本地未配置该变量时，`verify_release_gate.py` 会打印明确警告并跳过数据库持久化用例，绝不能把本地跳过汇报成“PostgreSQL 已通过”
2. **锁定安装与容器构建**：`uv sync --frozen`、`npm ci`、Go 单测 `TestCodexModelCatalog`、原生 `linux/amd64` 与 `linux/arm64` Docker Buildx 镜像构建、离线容器探针以及 GHCR manifest / Git tag 发布，仅在远端工作流执行
3. **测试结果汇报口径**：即使本地 `verify-quota` 全部通过，推送后仍应通过 GitHub Actions 确认 `verify-quota` 与 `build-and-publish` 真正绿灯后才可视为发布就绪

---

## 5. Push 后远端巡检与故障定位命令

用户授权并完成 `git push origin CLIProxyAPI分支` 后，可通过以下只读命令确认远端流水线状态：

```powershell
# 查看最近构建运行状态
gh run list --repo VVV-345/litellm --branch "CLIProxyAPI分支" --limit 5

# 若某次构建失败，直接拉取失败步骤日志
gh run view <run_id> --repo VVV-345/litellm --log-failed
```
