#!/usr/bin/env python3
"""本地预检脚本：按 publish-deployment-images.yml 统一执行推送前 CI 门禁校验，不构建或推送镜像。"""

from __future__ import annotations

import argparse
import ast
import concurrent.futures
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Final

import yaml

REPO_ROOT: Final = Path(__file__).resolve().parent.parent
WORKFLOW_REL: Final = ".github/workflows/publish-deployment-images.yml"
UI_REL: Final = "ui/litellm-dashboard"
DEFAULT_BASE: Final = "origin/CLIProxyAPI分支"
_REQUIRED_IMPORTS: Final = ("litellm", "account_pool", "pytest", "yaml", "openai")
_HEAVY_GATE_FILES: Final = frozenset({
    "tests/test_litellm/proxy/management_endpoints/test_account_pool_gateway.py",
    "tests/test_litellm/proxy/management_endpoints/test_account_pool_integration.py",
    "tests/test_litellm/proxy/management_endpoints/test_account_pool_protocols.py",
    "tests/test_litellm/proxy/management_endpoints/test_account_pool_native_routing.py",
    "tests/test_litellm/proxy/management_endpoints/test_account_pool_quota_failover.py",
})
_RUFF_OWNED_PREFIXES: Final = ("litellm/", "account-pool/account_pool/", "scripts/", "deploy/")


@dataclass(frozen=True, slots=True)
class VitestBatch:
    project: str
    files: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class WorkflowGateSpec:
    pytest_targets: tuple[str, ...]
    node_tests: tuple[str, ...]
    vitest_batches: tuple[VitestBatch, ...]
    repo_node_tests: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class CheckResult:
    name: str
    ok: bool
    detail: str
    duration_sec: float


def _as_dict(value: object, context: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ValueError(f"Expected mapping for {context}")
    return {str(k): v for k, v in value.items()}


def _as_list(value: object, context: str) -> list[object]:
    if not isinstance(value, list):
        raise ValueError(f"Expected list for {context}")
    return value


def _extract_vitest_batch(tokens: tuple[str, ...]) -> VitestBatch | None:
    if "vitest" not in tokens or "--project" not in tokens:
        return None
    proj_idx: Final = tokens.index("--project")
    if proj_idx + 1 >= len(tokens):
        raise ValueError(f"Malformed vitest command in workflow: {' '.join(tokens)}")
    project: Final = tokens[proj_idx + 1]
    files: Final = tuple(
        token for idx, token in enumerate(tokens[proj_idx + 2 :], start=proj_idx + 2)
        if not token.startswith("-")
    )
    if not files:
        raise ValueError(f"Vitest batch for project {project!r} has no test files")
    return VitestBatch(project=project, files=files)


def parse_verify_quota_workflow(workflow_path: Path) -> WorkflowGateSpec:
    """解析 publish-deployment-images.yml 中 verify-quota 阶段声明的测试门禁清单。"""
    raw: Final = yaml.load(workflow_path.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    workflow: Final = _as_dict(raw, str(workflow_path))
    jobs: Final = _as_dict(workflow.get("jobs"), "jobs")
    verify_quota: Final = _as_dict(jobs.get("verify-quota"), "jobs.verify-quota")
    steps: Final = _as_list(verify_quota.get("steps"), "jobs.verify-quota.steps")

    pytest_targets: list[str] = []
    node_tests: list[str] = []
    repo_node_tests: list[str] = []
    vitest_batches: list[VitestBatch] = []

    for step_raw in steps:
        step = _as_dict(step_raw, "verify-quota step")
        run_script = step.get("run")
        if not isinstance(run_script, str):
            continue
        is_ui_step = step.get("working-directory") == UI_REL
        joined = re.sub(r"\\\r?\n", " ", run_script)
        for raw_line in joined.splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            tokens = tuple(shlex.split(line, posix=True))
            if not tokens:
                continue
            if "pytest" in tokens:
                pytest_idx = tokens.index("pytest")
                targets = tuple(tok for tok in tokens[pytest_idx + 1 :] if not tok.startswith("-"))
                pytest_targets.extend(targets)
            elif len(tokens) >= 2 and tokens[0] == "node" and tokens[1] == "--test":
                target_list = node_tests if is_ui_step else repo_node_tests
                target_list.extend(tok for tok in tokens[2:] if not tok.startswith("-"))
            else:
                batch = _extract_vitest_batch(tokens)
                if batch is not None:
                    vitest_batches.append(batch)

    if not pytest_targets:
        raise ValueError(f"No pytest targets found in verify-quota of {workflow_path}")
    if not node_tests:
        raise ValueError(f"No node --test targets found in verify-quota of {workflow_path}")
    if not vitest_batches:
        raise ValueError(f"No vitest batches found in verify-quota of {workflow_path}")
    return WorkflowGateSpec(
        pytest_targets=tuple(pytest_targets),
        node_tests=tuple(node_tests),
        vitest_batches=tuple(vitest_batches),
        repo_node_tests=tuple(repo_node_tests),
    )


def _find_ast_node(body: list[ast.stmt], node_parts: tuple[str, ...], file_rel: str) -> str | None:
    if not node_parts:
        return None
    head: Final = node_parts[0].split("[", 1)[0]
    for stmt in body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and stmt.name == head:
            if len(node_parts) == 1:
                return None
            if not isinstance(stmt, ast.ClassDef):
                return f"Symbol {head!r} in {file_rel} is not a class for nested selector {'::'.join(node_parts)}"
            return _find_ast_node(stmt.body, node_parts[1:], file_rel)
    return f"Missing pytest node symbol {head!r} in {file_rel}"


def _validate_pytest_target(repo_root: Path, target: str) -> str | None:
    parts: Final = target.split("::")
    file_rel: Final = parts[0]
    file_path: Final = repo_root / file_rel
    if not file_path.is_file():
        return f"Missing pytest file referenced by workflow: {file_rel}"
    if len(parts) == 1:
        return None
    try:
        tree: Final = ast.parse(file_path.read_text(encoding="utf-8"), filename=str(file_path))
    except SyntaxError as error:
        return f"SyntaxError parsing {file_rel}: {error}"
    return _find_ast_node(tree.body, tuple(parts[1:]), file_rel)


def validate_workflow_selectors(repo_root: Path, spec: WorkflowGateSpec) -> tuple[str, ...]:
    """校验 workflow 引用的全部 pytest 文件、::nodeid 符号、Node 与 Vitest 用例文件是否存在。"""
    errors: list[str] = []
    for target in spec.pytest_targets:
        err = _validate_pytest_target(repo_root, target)
        if err is not None:
            errors.append(err)
    ui_root: Final = repo_root / UI_REL
    for rel_path in spec.node_tests:
        if not (ui_root / rel_path).is_file():
            errors.append(f"Missing UI node test referenced by workflow: {UI_REL}/{rel_path}")
    for rel_path in spec.repo_node_tests:
        if not (repo_root / rel_path).is_file():
            errors.append(f"Missing repo node test referenced by workflow: {rel_path}")
    for batch in spec.vitest_batches:
        for rel_path in batch.files:
            if not (ui_root / rel_path).is_file():
                errors.append(f"Missing Vitest file ({batch.project}) referenced by workflow: {UI_REL}/{rel_path}")
    return tuple(errors)


def build_backend_buckets(targets: tuple[str, ...], workers: int) -> tuple[tuple[str, ...], ...]:
    """将后端 pytest 目标拆分为均衡并发桶，独立隔离耗时较长的重型测试文件。"""
    bucket_count: Final = max(1, min(workers, len(targets)))
    heavy: Final = tuple(t for t in targets if t in _HEAVY_GATE_FILES)
    rest: Final = tuple(t for t in targets if t not in _HEAVY_GATE_FILES)
    buckets: Final[list[list[str]]] = [[] for _ in range(bucket_count)]
    for idx, target in enumerate(heavy):
        buckets[idx % bucket_count].append(target)
    offset: Final = len(heavy)
    for idx, target in enumerate(rest):
        buckets[(offset + idx) % bucket_count].append(target)
    return tuple(tuple(bucket) for bucket in buckets if bucket)


def _python_env(repo_root: Path) -> dict[str, str]:
    env: Final = dict(os.environ)
    env["CI"] = "true"
    env["LITELLM_LOCAL_MODEL_COST_MAP"] = "True"
    env["PYTHONUTF8"] = "1"
    env["PYTHONPATH"] = os.pathsep.join((str(repo_root / "account-pool"), str(repo_root)))
    return env


def _ui_env() -> dict[str, str]:
    env: Final = dict(os.environ)
    env["CI"] = "true"
    env["TZ"] = "Asia/Shanghai"
    return env


def _run_cmd(
    name: str,
    cmd: list[str],
    *,
    cwd: Path,
    env: dict[str, str] | None = None,
    capture: bool = False,
) -> CheckResult:
    started: Final = time.monotonic()
    proc: Final = subprocess.run(
        cmd,
        cwd=cwd,
        env=env,
        capture_output=capture,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    elapsed: Final = time.monotonic() - started
    if proc.returncode == 0:
        return CheckResult(name=name, ok=True, detail="passed", duration_sec=elapsed)
    tail: str = f"exit code {proc.returncode}"
    if capture:
        combined = "\n".join(part for part in (proc.stdout, proc.stderr) if part).strip().splitlines()
        if combined:
            tail = "\n".join(combined[-20:])
    return CheckResult(name=name, ok=False, detail=tail, duration_sec=elapsed)


def _check_python_deps(repo_root: Path) -> str | None:
    probe: Final = (
        "import importlib.util, sys; "
        f"missing = [m for m in {_REQUIRED_IMPORTS!r} if importlib.util.find_spec(m) is None]; "
        "sys.stdout.write(','.join(missing)); sys.exit(1 if missing else 0)"
    )
    proc: Final = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=repo_root,
        env=_python_env(repo_root),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode == 0:
        return None
    missing: Final = proc.stdout.strip() or proc.stderr.strip() or "unknown"
    return (
        f"Current Python ({sys.executable}) lacks ({missing}); "
        "use the project environment described in docs/handbook/ci-prepush-gate.md"
    )


def _changed_files(repo_root: Path, base_ref: str) -> tuple[str, ...]:
    def git_paths(*args: str) -> set[str]:
        output: Final = subprocess.check_output(["git", *args], cwd=repo_root, encoding="utf-8")
        return set(output.split("\0")) - {""}

    diff: Final = ("diff", "--name-only", "--no-renames", "-z")
    committed: Final = git_paths(*diff, f"{base_ref}..HEAD") if base_ref != "HEAD" else set()
    staged: Final = git_paths(*diff, "--cached")
    working: Final = git_paths(*diff)
    untracked: Final = {
        path for path in git_paths("ls-files", "--others", "--exclude-standard", "-z")
        if not path.startswith((".local/", ".tmp-manifest/", "%SystemDrive%/"))
    }
    return tuple(sorted(committed | staged | working | untracked))


def _git_diff_checks(repo_root: Path) -> tuple[CheckResult, CheckResult]:
    return (
        _run_cmd("git-diff-check", ["git", "diff", "--check"], cwd=repo_root, capture=True),
        _run_cmd("git-diff-cached-check", ["git", "diff", "--cached", "--check"], cwd=repo_root, capture=True),
    )


def _resolve_gate_base(repo_root: Path, requested_base: str) -> str:
    if subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", requested_base], cwd=repo_root, capture_output=True,
    ).returncode == 0:
        return requested_base
    return "HEAD"


def _run_quick_checks(
    repo_root: Path,
    spec: WorkflowGateSpec,
    *,
    base_ref: str,
    skip_static: bool,
) -> tuple[CheckResult, ...]:
    results: list[CheckResult] = []
    started: Final = time.monotonic()
    selector_errors: Final = validate_workflow_selectors(repo_root, spec)
    results.append(CheckResult(
        name="workflow-selectors",
        ok=not selector_errors,
        detail="all selectors valid" if not selector_errors else "\n".join(selector_errors),
        duration_sec=time.monotonic() - started,
    ))

    py_env: Final = _python_env(repo_root)
    results.append(_run_cmd(
        "release-platforms",
        [sys.executable, "deploy/release_platforms.py", "arm64"],
        cwd=repo_root, env=py_env, capture=True,
    ))
    results.append(_run_cmd(
        "cliproxy-pin",
        [sys.executable, "account-pool/cliproxy-adapter/image_ref.py"],
        cwd=repo_root, env=py_env, capture=True,
    ))
    results.extend(_git_diff_checks(repo_root))

    workflow_basetemp: Final = str(Path(tempfile.gettempdir()) / "pytest-release-gate-workflow")
    results.append(_run_cmd(
        "test-release-workflow",
        [sys.executable, "-m", "pytest", "-q", f"--basetemp={workflow_basetemp}",
         "account-pool/tests/test_release_workflow.py"],
        cwd=repo_root, env=py_env, capture=True,
    ))

    dep_err: Final = _check_python_deps(repo_root)
    if dep_err is not None:
        results.append(CheckResult(name="pytest-collect-only", ok=False, detail=dep_err, duration_sec=0.0))
    else:
        collect_basetemp: Final = str(Path(tempfile.gettempdir()) / "pytest-release-gate-collect")
        results.append(_run_cmd(
            "pytest-collect-only",
            [sys.executable, "-m", "pytest", "--collect-only", "-q", f"--basetemp={collect_basetemp}",
             *spec.pytest_targets],
            cwd=repo_root, env=py_env, capture=True,
        ))

    ui_root: Final = repo_root / UI_REL
    results.append(_run_cmd(
        "ui-node-security",
        ["node", "--test", *spec.node_tests],
        cwd=ui_root, env=_ui_env(), capture=True,
    ))
    if spec.repo_node_tests:
        results.append(_run_cmd(
            "browser-worker-node-tests",
            ["node", "--test", *spec.repo_node_tests],
            cwd=repo_root, capture=True,
        ))

    if not skip_static:
        effective_base: Final = _resolve_gate_base(repo_root, base_ref)
        changed: Final = _changed_files(repo_root, effective_base)
        ruff_targets: Final = tuple(
            path for path in changed
            if path.endswith(".py")
            and (repo_root / path).is_file()
            and (path.startswith(_RUFF_OWNED_PREFIXES) or path == "account-pool/tests/test_release_workflow.py")
        )
        if ruff_targets:
            results.append(_run_cmd(
                "ruff-check", ["ruff", "check", *ruff_targets], cwd=repo_root, capture=True,
            ))
        if any(path.startswith("litellm/") and path.endswith(".py") for path in changed):
            results.append(_run_cmd(
                "ruff-strict-gate",
                [sys.executable, "scripts/ruff_strict_gate.py", "--base", effective_base],
                cwd=repo_root, env=py_env, capture=True,
            ))
            results.append(_run_cmd(
                "type-discipline-gate",
                [sys.executable, "scripts/type_discipline_gate.py", "--base", effective_base],
                cwd=repo_root, env=py_env, capture=True,
            ))
    return tuple(results)


def _run_backend_checks(repo_root: Path, spec: WorkflowGateSpec, workers: int) -> tuple[CheckResult, ...]:
    dep_err: Final = _check_python_deps(repo_root)
    if dep_err is not None:
        return (CheckResult(name="backend-env", ok=False, detail=dep_err, duration_sec=0.0),)

    if not os.environ.get("PROXY_CATALOG_TEST_DATABASE_URL"):
        sys.stderr.write(
            "[warn] PROXY_CATALOG_TEST_DATABASE_URL is not set; PostgreSQL-gated tests "
            "(test_log_persistence_postgres.py, test_proxy_catalog_postgres.py) will skip locally "
            "and must NOT be reported as PostgreSQL-verified.\n"
        )

    buckets: Final = build_backend_buckets(spec.pytest_targets, workers)
    py_env: Final = _python_env(repo_root)

    def _run_bucket(index: int, targets: tuple[str, ...]) -> CheckResult:
        basetemp: Final = str(Path(tempfile.gettempdir()) / f"pytest-release-gate-b{index}")
        cmd: Final = [sys.executable, "-m", "pytest", "-q", f"--basetemp={basetemp}", *targets]
        return _run_cmd(f"backend-bucket-{index + 1} ({len(targets)} targets)", cmd, cwd=repo_root, env=py_env, capture=True)

    with concurrent.futures.ThreadPoolExecutor(max_workers=len(buckets)) as pool:
        futures: Final = [pool.submit(_run_bucket, idx, bucket) for idx, bucket in enumerate(buckets)]
        return tuple(future.result() for future in futures)


def _run_ui_checks(
    repo_root: Path,
    spec: WorkflowGateSpec,
    *,
    with_tsc: bool,
    base_ref: str,
    full_mode: bool,
) -> tuple[CheckResult, ...]:
    ui_root: Final = repo_root / UI_REL
    if not (ui_root / "node_modules").is_dir():
        return (CheckResult(
            name="ui-deps", ok=False, detail=f"Missing {UI_REL}/node_modules; run npm ci in {UI_REL}", duration_sec=0.0,
        ),)

    env: Final = _ui_env()
    results: list[CheckResult] = [
        _run_cmd("ui-node-security", ["node", "--test", *spec.node_tests], cwd=ui_root, env=env, capture=True),
    ]
    for idx, batch in enumerate(spec.vitest_batches, start=1):
        results.append(_run_cmd(
            f"ui-vitest-{idx}-{batch.project}",
            ["node", "node_modules/vitest/vitest.mjs", "run", "--pool=forks", "--project", batch.project, *batch.files],
            cwd=ui_root, env=env, capture=True,
        ))

    effective_base: Final = _resolve_gate_base(repo_root, base_ref)
    ui_changed: Final = any(path.startswith(f"{UI_REL}/") for path in _changed_files(repo_root, effective_base))
    if with_tsc or (full_mode and ui_changed):
        tsbuildinfo_rel: Final = f"{UI_REL}/tsconfig.tsbuildinfo"
        was_dirty: Final = bool(subprocess.run(
            ["git", "status", "--porcelain", tsbuildinfo_rel], cwd=repo_root, capture_output=True, text=True,
        ).stdout.strip())
        results.append(_run_cmd(
            "ui-tsc",
            ["node", "node_modules/typescript/bin/tsc", "--noEmit"],
            cwd=ui_root, env=env, capture=True,
        ))
        if not was_dirty:
            subprocess.run(["git", "checkout", "--", tsbuildinfo_rel], cwd=repo_root, capture_output=True)
    return tuple(results)


def _print_summary(results: tuple[CheckResult, ...]) -> int:
    sys.stdout.write("\n=== Release Gate Summary ===\n")
    failed = 0
    for item in results:
        status = "PASS" if item.ok else "FAIL"
        sys.stdout.write(f"[{status}] {item.name} ({item.duration_sec:.1f}s)\n")
        if not item.ok:
            failed += 1
            for line in item.detail.splitlines():
                sys.stdout.write(f"    {line}\n")
    return 1 if failed else 0


def main(argv: list[str] | None = None) -> int:
    parser: Final = argparse.ArgumentParser(description="Run local CI-parity checks from publish-deployment-images.yml.")
    parser.add_argument("--mode", choices=("quick", "backend", "ui", "full"), default="quick")
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--base", default=DEFAULT_BASE)
    parser.add_argument("--with-tsc", action="store_true")
    parser.add_argument("--skip-static", action="store_true")
    args: Final = parser.parse_args(argv)

    spec: Final = parse_verify_quota_workflow(REPO_ROOT / WORKFLOW_REL)
    all_results: list[CheckResult] = []

    if args.mode in ("quick", "full"):
        quick_results = _run_quick_checks(REPO_ROOT, spec, base_ref=args.base, skip_static=args.skip_static)
        all_results.extend(quick_results)
        if args.mode == "full" and any(not item.ok for item in quick_results):
            sys.stderr.write("[abort] Quick gate failed; skipping full backend/UI run until quick checks pass.\n")
            return _print_summary(tuple(all_results))

    if args.mode in ("backend", "full"):
        all_results.extend(_run_backend_checks(REPO_ROOT, spec, max(1, args.workers)))

    if args.mode in ("ui", "full"):
        all_results.extend(_run_ui_checks(
            REPO_ROOT, spec, with_tsc=args.with_tsc, base_ref=args.base, full_mode=(args.mode == "full"),
        ))

    return _print_summary(tuple(all_results))


if __name__ == "__main__":
    raise SystemExit(main())
