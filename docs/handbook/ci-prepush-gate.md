# 提交与推送门禁

[项目工作约定](harness-guide.md)规定何时允许提交、推送和部署。本页只维护检查方法。[本地门禁脚本](../../scripts/verify_release_gate.py)直接读取[镜像发布工作流](../../.github/workflows/publish-deployment-images.yml)中 `verify-quota` 的测试清单。推送 `CLIProxyAPI分支` 会触发发布流程，本地门禁不会推送或构建镜像。

## 准备环境

以下命令从仓库根目录执行。使用已安装 LiteLLM、Manager 所需依赖和测试工具的 Python 3.12 环境，确认 `git`、`ruff`、`node` 在 PATH，Dashboard 依赖与锁文件一致。仅有 `account-pool/.venv` 不足以验证跨包调用。准备新环境时对照工作流中的依赖组、Prisma 生成和 Node 版本，不把某次临时修复目录当作固定路径。

```powershell
# Windows PowerShell，已有项目虚拟环境
. .\.venv\Scripts\Activate.ps1
$env:PYTHONPATH = 'account-pool;.'
$env:LITELLM_LOCAL_MODEL_COST_MAP = 'True'
python -c "import sys; print(sys.executable)"
```

```bash
# Linux / macOS，已有项目虚拟环境
. .venv/bin/activate
export PYTHONPATH="account-pool:."
export LITELLM_LOCAL_MODEL_COST_MAP=True
python -c "import sys; print(sys.executable)"
```

PowerShell 若不允许激活脚本，直接调用对应环境的 `python.exe` 并将其 `Scripts` 目录加入当前进程的 PATH。路径有括号时加引号。需要手动指定 pytest 临时目录时用系统临时目录下本轮独占的空目录，避免覆盖已有文件。

## 提交前：quick

先跑针对性测试，再核对本任务改动并按路径暂存。已有无关暂存内容时先隔离或确认，不要代为清空。检查暂存内容后运行：

```sh
git status -sb
git diff --cached --stat
git diff --cached
python scripts/verify_release_gate.py --mode quick
```

- quick 校验工作流文件和测试选择器、平台与镜像引用、工作区及暂存区的空白错误、发布工作流测试、后端用例收集和 Dashboard 的 Node 检查。收集成功不等于全部用例通过。
- 变更列表合并基准到 HEAD 的提交、暂存、未暂存和未跟踪文件，排除指定本地产物。默认基准为 `origin/CLIProxyAPI分支`；显式 `--base HEAD` 只看未提交部分。默认引用不可用时脚本回退到 HEAD，推送前必须另行确认实际基准，不能把空范围算作全量验证。
- `ruff check` 只检查脚本负责范围内仍存在的 Python 文件。`litellm/` 的 Python 改动还触发严格 Ruff 和类型纪律门禁。静态分析读取磁盘内容；若同一文件只暂存一部分，先核对两份差异，不能把工作区通过当成暂存快照已独立通过。
- 失败时保留命令、失败项和退出码，修复后重跑。不要用跳过检查的参数代替通过。可选的 [Git 钩子](../../scripts/install_git_hooks.sh)只检查提交信息和分支名，不代替门禁。验证后内容有变，重新审阅并验证。

## 明确获准推送后：full

核对目标分支、待推送范围和当前提交。默认跟踪引用不适用时，用 `--base <实际基准>` 指向已确认的对比提交。不要带着会改变验证结果的未提交内容验收已提交版本。

```sh
python scripts/verify_release_gate.py --mode full --workers 4
```

full 先运行 quick，成功后运行发布清单中的后端测试和前端 Vitest 批次；检测到 Dashboard 改动时加跑 TypeScript。`--mode backend` 和 `--mode ui --with-tsc` 适合定位问题，不能替代 full。前端生产构建是单独检查。

## 按改动补充验证

| 改动 | 必查项 |
| --- | --- |
| 工作流、测试路径或函数名 | 搜索 `.github/workflows/` 中的路径和 `::nodeid`，运行 `python -m pytest -q account-pool/tests/test_release_workflow.py` |
| Git 钩子 | 运行 `python -m pytest -q tests/test_litellm/test_git_hooks.py`。Windows 测试优先使用 Git for Windows 附带的 Bash。没有 Bash 而跳过不算通过 |
| 依赖清单 | 同步对应的 `uv.lock` 或 `package-lock.json`，对照 CI 锁定安装，核对根环境的 `psycopg-pool` |
| Dashboard 代码 | 在根目录运行 `python scripts/verify_release_gate.py --mode ui --with-tsc`，再在前端目录跑受影响的 Vitest 文件和 `npm run build`。遵守[前端约束](../../ui/litellm-dashboard/CLAUDE.md)，保留既有 `tsconfig.tsbuildinfo` 和构建产物 |
| 持久化模型、默认值或 SQL | 核对[双向兼容](../../account-pool/account_pool/release_compatibility.py)，运行 `python -m pytest -q account-pool/tests/test_release_policy_upgrade.py` |
| Dockerfile、CPA 适配器 | 检查 `account-pool/cliproxy-adapter/image_ref.py`，运行 `python -m pytest -q tests/test_litellm/test_dockerfile_non_root.py account-pool/tests/test_cpa_build_identity.py`。适配补丁变更同步 `sources.json` 中的 `patch.sha256` |

## OpenAPI

Dashboard 使用的后端路由或响应模型变化时，以上游 [API 类型同步工作流](../../.github/workflows/check-ui-api-types.yml)为生成依据。该工作流面向指定目标分支的 PR，不要假定当前分支的推送会替你检查。

1. 先检查 `litellm/proxy/_lazy_openapi_snapshot.json` 和 `ui/litellm-dashboard/src/lib/http/schema.d.ts` 有无既有改动。有则先保护现场，不直接覆盖。对齐工作流的依赖组、Prisma 客户端和前端锁文件。
2. 在仓库根目录运行 `python -m litellm.proxy._lazy_openapi_snapshot`。进入 `ui/litellm-dashboard`，让 `LITELLM_PYTHON` 指向同一环境的解释器（已激活时可设为 `python`），运行 `npm run gen:api`。
3. 检查两份差异。出现无关路由删除或大范围漂移就停止提交，核对企业版依赖和生成环境后重试。不要手改生成文件或挑选片段掩盖不同步。复跑生成应无新增差异，只提交与契约变更一致的产物。

## 验收边界

未配置隔离的 `PROXY_CATALOG_TEST_DATABASE_URL` 时，本地数据库用例可能跳过；如实记录，不能写成 PostgreSQL 已通过。本地 full 不证明锁定安装、Go 测试、跨平台镜像构建、容器探针、manifest 或标签发布成功。

获准推送后检查对应提交的远端工作流。可用 `gh run list --branch "CLIProxyAPI分支" --limit 5` 找到记录，用 `gh run view <run_id> --log-failed` 查看失败步骤。区分检查、构建、发布和实际部署结果。
