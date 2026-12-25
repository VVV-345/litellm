"""本文件验证发布流水线将正式镜像和 Git tag 限定在构建成功之后。"""

import shlex
import subprocess
from pathlib import Path
from typing import Final, cast

import yaml
from pydantic import JsonValue, TypeAdapter

JSON_MAP: Final = TypeAdapter(dict[str, JsonValue])
STRING_MAP: Final = TypeAdapter(dict[str, str])
STRING_LIST: Final = TypeAdapter(list[str])
STEP_LIST: Final = TypeAdapter(list[dict[str, JsonValue]])


def test_release_tags_wait_for_all_image_builds() -> None:
    workflow_path: Final = (
        Path(__file__).resolve().parents[2] / ".github" / "workflows" / "publish-deployment-images.yml"
    )
    raw_workflow: Final = cast(object, yaml.load(workflow_path.read_text(encoding="utf-8"), Loader=yaml.BaseLoader))
    workflow: Final = JSON_MAP.validate_python(raw_workflow)
    jobs: Final = JSON_MAP.validate_python(workflow["jobs"])
    verify_job: Final = JSON_MAP.validate_python(jobs["verify-quota"])
    build_job: Final = JSON_MAP.validate_python(jobs["build-and-publish"])
    build_steps: Final = STEP_LIST.validate_python(build_job["steps"])
    build_step: Final = next(step for step in build_steps if step.get("id") == "build")
    build_with: Final = JSON_MAP.validate_python(build_step["with"])
    build_outputs: Final = TypeAdapter(str).validate_python(build_with["outputs"])
    assert "verify-quota" in STRING_LIST.validate_python(build_job["needs"])
    assert "push-by-digest=true" in build_outputs
    assert "push=true" in build_outputs
    assert "tags" not in build_with
    assert any(
        "actions/upload-artifact@" in TypeAdapter(str).validate_python(step.get("uses", "")) for step in build_steps
    )
    assert "candidate-" not in workflow_path.read_text(encoding="utf-8")

    manifest_job: Final = JSON_MAP.validate_python(jobs["publish-manifest"])
    manifest_steps: Final = STEP_LIST.validate_python(manifest_job["steps"])
    assert "build-and-publish" in STRING_LIST.validate_python(manifest_job["needs"])
    assert any(
        "actions/download-artifact@" in TypeAdapter(str).validate_python(step.get("uses", ""))
        for step in manifest_steps
    )
    manifest_env: Final = tuple(
        value for step in manifest_steps for value in STRING_MAP.validate_python(step.get("env", {})).values()
    )
    assert any("outputs.deploy_tag" in value for value in manifest_env)
    manifest_commands: Final = tuple(
        TypeAdapter(str).validate_python(step["run"]) for step in manifest_steps if "run" in step
    )
    assert any("docker buildx imagetools create" in command and "sha256:" in command for command in manifest_commands)

    tag_job: Final = JSON_MAP.validate_python(jobs["create-git-tag"])
    assert {"version", "publish-manifest", "publish-version-alias", "summary"}.issubset(
        STRING_LIST.validate_python(tag_job["needs"])
    )
    permissions: Final = STRING_MAP.validate_python(tag_job["permissions"])
    assert permissions["contents"] == "write"
    tag_steps: Final = STEP_LIST.validate_python(tag_job["steps"])
    tag_env: Final = tuple(
        value for step in tag_steps for value in STRING_MAP.validate_python(step.get("env", {})).values()
    )
    assert any("outputs.versioned_tag" in value for value in tag_env)
    assert any("outputs.revision" in value for value in tag_env)

    verify_steps: Final = STEP_LIST.validate_python(verify_job["steps"])
    pytest_commands: Final = tuple(
        TypeAdapter(str).validate_python(step["run"]) for step in verify_steps if "run" in step
    )
    assert any("test_release_workflow.py" in command for command in pytest_commands)
    assert any("test_release_runtime.py" in command for command in pytest_commands)
    assert any("test_release_database.py" in command for command in pytest_commands)
    assert any("test_proxy_catalog_schema.py" in command for command in pytest_commands)
    assert any("test_isp_profiles.py" in command for command in pytest_commands)
    assert any("test_proxy_gateways.py" in command for command in pytest_commands)
    assert any("test_proxy_configuration.py" in command for command in pytest_commands)
    assert any("account_pool/test_upstream_sync.py" in command for command in pytest_commands)
    assert any(
        "test_account_pool_endpoints.py::test_retired_upstream_routes_are_not_exposed" in command
        for command in pytest_commands
    )
    assert any("AccountPoolSettingsOverview.test.tsx" in command for command in pytest_commands)
    assert any("AccountPoolOnboardingPanel.integration.test.tsx" in command for command in pytest_commands)
    assert any("ProxyManagerPanel.integration.test.tsx" in command for command in pytest_commands)
    assert any("AccountPoolManagementApi.test.ts" in command for command in pytest_commands)
    for target in (
        "test_account_pool_stream.py", "test_account_pool_gateway.py", "test_account_pool_conversation.py",
        "test_account_pool_full_logs.py", "test_release_policy_upgrade.py", "test_cliproxy_runtime_image.py",
        "logConversation.test.ts", "conversationExport.test.ts", "FullLogsPanel.integration.test.tsx",
        "view_logs/OperationLogsPanel.test.tsx", "view_logs/index.test.tsx", "AccountPoolAutomationPanel.integration.test.tsx",
        "onboarding/test_onboarding_service.py", "account_pool/test_quota.py", "test_openai_compatible.py",
        "account_pool/test_email_rebinding.py",
        "RequestDiagnostics.integration.test.tsx", "AccountPoolAuthorizationPanel.integration.test.tsx",
    ):
        assert any(target in command for command in pytest_commands), target

    summary_job: Final = JSON_MAP.validate_python(jobs["summary"])
    assert "publish-version-alias" in STRING_LIST.validate_python(summary_job["needs"])


def test_success_marker_waits_for_all_version_aliases() -> None:
    path: Final = Path(__file__).resolve().parents[2] / ".github/workflows/publish-deployment-images.yml"
    workflow: Final = JSON_MAP.validate_python(yaml.load(path.read_text(encoding="utf-8"), Loader=yaml.BaseLoader))
    jobs: Final = JSON_MAP.validate_python(workflow["jobs"])
    alias: Final = JSON_MAP.validate_python(jobs["publish-version-alias"])
    assert {"version", "release-manifest"}.issubset(STRING_LIST.validate_python(alias["needs"]))
    concurrency: Final = JSON_MAP.validate_python(workflow["concurrency"])
    assert concurrency["group"] == "publish-deployment-images"
    assert concurrency["cancel-in-progress"] == "false"


def test_formal_release_keeps_a_durable_non_overwritten_manifest_asset() -> None:
    path: Final = Path(__file__).resolve().parents[2] / ".github/workflows/publish-deployment-images.yml"
    workflow: Final = JSON_MAP.validate_python(yaml.load(path.read_text(encoding="utf-8"), Loader=yaml.BaseLoader))
    jobs: Final = JSON_MAP.validate_python(workflow["jobs"])
    final: Final = JSON_MAP.validate_python(jobs["create-git-tag"])
    steps: Final = STEP_LIST.validate_python(final["steps"])
    script: Final = next(STRING_MAP.validate_python(step["with"])["script"] for step in steps if "github-script@" in str(step.get("uses")))
    assert "github.rest.repos.uploadReleaseAsset" in script
    assert "Buffer.from(existing.data).equals(manifest)" in script
    assert "release-manifest.json" in script
    assert "deleteReleaseAsset" not in script
    assert "updateRef" not in script
    assert "listReleases" in script
    assert "item.draft && item.tag_name === tag" in script


def test_release_version_uses_declared_series_when_no_prior_tags(tmp_path: Path) -> None:
    import subprocess
    import sys

    version_file: Final = tmp_path / "VERSION"
    version_file.write_text("v2.2\n", encoding="utf-8")
    tags_file: Final = tmp_path / "tags.txt"
    tags_file.write_text("", encoding="utf-8")
    script: Final = Path(__file__).resolve().parents[2] / "deploy/release_version.py"
    result: Final = subprocess.run(
        [sys.executable, str(script), str(version_file), "a" * 40, "--tags-file", str(tags_file)],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "release_version=v2.2\n" in result.stdout
    assert "versioned_tag=v2.2-" + "a" * 10 in result.stdout


def test_unified_package_builds_and_probes_all_four_components_on_selected_platforms() -> None:
    path: Final = Path(__file__).resolve().parents[2] / ".github/workflows/publish-deployment-images.yml"
    workflow: Final = JSON_MAP.validate_python(yaml.load(path.read_text(encoding="utf-8"), Loader=yaml.BaseLoader))
    jobs: Final = JSON_MAP.validate_python(workflow["jobs"])
    build: Final = JSON_MAP.validate_python(jobs["build-and-publish"])
    strategy: Final = JSON_MAP.validate_python(build["strategy"])
    matrix: Final = JSON_MAP.validate_python(strategy["matrix"])
    entries: Final = STEP_LIST.validate_python(matrix["include"])
    assert matrix["arch"] == "${{ fromJSON(needs.version.outputs.architectures) }}"
    assert set(STRING_LIST.validate_python(matrix["image"])) == {
        "litellm", "manager", "browser-worker", "cliproxyapi"
    }
    assert all("arch" not in entry for entry in entries)
    assert build["runs-on"] == "${{ matrix.arch == 'arm64' && 'ubuntu-24.04-arm' || 'ubuntu-latest' }}"
    assert {entry["image"] for entry in entries if "image" in entry} == set(matrix["image"])
    steps: Final = STEP_LIST.validate_python(build["steps"])
    image_build: Final = next(step for step in steps if step.get("id") == "build")
    options: Final = STRING_MAP.validate_python(image_build["with"])
    assert options["platforms"] == "linux/${{ matrix.arch }}"
    assert "${{ env.IMAGE_REPOSITORY }}" in options["outputs"]
    assert STRING_MAP.validate_python(workflow["env"])["IMAGE_REPOSITORY"] == "ghcr.io/vvv-345/litellm-cliproxyapi"
    assert "ai.zlia.component=${{ matrix.image }}" in options["labels"]
    assert "org.opencontainers.image.revision=${{ steps.identity.outputs.revision }}" in options["labels"]
    probe: Final = next(step for step in steps if step.get("id") == "probe")
    commands: Final = TypeAdapter(str).validate_python(probe["run"])
    assert "probe_managed_identity.py --image" in commands
    assert "${DIGEST}" in commands
    assert steps.index(probe) < next(index for index, step in enumerate(steps) if step.get("name") == "Record the built image digest")
    assert "clean-package-versions" not in jobs
    release: Final = JSON_MAP.validate_python(jobs["release-manifest"])
    assert "publish-manifest" in STRING_LIST.validate_python(release["needs"])


def test_manager_expected_companion_pins_come_from_selected_product_source_metadata():
    path = Path(__file__).resolve().parents[2] / ".github/workflows/publish-deployment-images.yml"
    workflow = yaml.load(path.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    step = next(item for item in workflow["jobs"]["build-and-publish"]["steps"] if item.get("id") == "build")
    labels = step["with"]["labels"]
    assert "ai.zlia.cliproxy-source-revision=${{ needs.version.outputs.cliproxy_commit }}" in labels
    assert "ai.zlia.cliproxy-patch-sha256=${{ needs.version.outputs.patch_sha256 }}" in labels


def test_sha_manifest_uses_selected_architectures_and_preserves_immutable_tags() -> None:
    path: Final = Path(__file__).resolve().parents[2] / ".github/workflows/publish-deployment-images.yml"
    workflow: Final = JSON_MAP.validate_python(yaml.load(path.read_text(encoding="utf-8"), Loader=yaml.BaseLoader))
    jobs: Final = JSON_MAP.validate_python(workflow["jobs"])
    manifest: Final = JSON_MAP.validate_python(jobs["publish-manifest"])
    steps: Final = STEP_LIST.validate_python(manifest["steps"])
    commands: Final = "\n".join(TypeAdapter(str).validate_python(step["run"]) for step in steps if "run" in step)
    assert '${IMAGE}-${arch}.json' in commands
    assert 'jq -r ".[]" <<< "$ARCHITECTURES"' in commands
    assert '.platforms == $platforms' in commands
    assert 'create --dry-run "${sources[@]}"' in commands
    assert 'create --tag "$ref" "${sources[@]}"' in commands
    assert "diff <(jq -S '.manifests | sort_by(.digest)' /tmp/proposed.json)" in commands
    assert '/tmp/existing.json)' in commands
    assert '/tmp/published.json)' in commands


def test_workflow_exposes_architecture_selection_and_passes_it_to_all_gates() -> None:
    path = Path(__file__).resolve().parents[2] / ".github/workflows/publish-deployment-images.yml"
    workflow = yaml.load(path.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    assert workflow["on"]["workflow_dispatch"]["inputs"]["architectures"]["options"] == [
        "arm64", "amd64", "amd64,arm64"
    ]
    assert workflow["on"]["workflow_call"]["inputs"]["architectures"]["type"] == "string"
    jobs = workflow["jobs"]
    step = next(step for step in jobs["version"]["steps"] if step.get("id") == "platforms")
    assert "inputs.architectures" in step["env"]["ARCHITECTURES"]
    assert "vars.DEPLOY_ARCHITECTURES" in step["env"]["ARCHITECTURES"]
    assert "'arm64'" in step["env"]["ARCHITECTURES"]
    assert 'python deploy/release_platforms.py "$ARCHITECTURES"' in step["run"]
    for job in ("publish-manifest", "release-manifest"):
        step = next(step for step in jobs[job]["steps"] if "ARCHITECTURES" in step.get("env", {}))
        assert step["env"]["ARCHITECTURES"] == "${{ needs.version.outputs.architectures }}"
    release = next(step for step in jobs["release-manifest"]["steps"] if "run" in step)
    assert '--architectures "$architectures"' in release["run"]
    wrapper = yaml.load((path.parent / "publish-cliproxy-adapted-image.yml").read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    assert wrapper["jobs"]["publish"]["with"]["architectures"] == "${{ inputs.architectures }}"


def test_independent_cpa_is_opt_in_and_reused_digest_is_reprobed_before_publication():
    path = Path(__file__).resolve().parents[2] / ".github/workflows/publish-deployment-images.yml"
    jobs = yaml.load(path.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)["jobs"]
    identity = next(step for step in jobs["version"]["steps"] if step.get("id") == "cpa")
    assert identity["env"]["INDEPENDENT"] == "${{ vars.CPA_COMPONENT_REUSE == 'true' }}"
    assert "--builder" in identity["run"] and "--runtime" in identity["run"]
    steps = jobs["build-and-publish"]["steps"]
    build = next(step for step in steps if step.get("id") == "build")
    assert build["if"] == "steps.reuse.outputs.digest == ''"
    probe = next(step for step in steps if step.get("id") == "probe")
    assert "if" not in probe
    assert probe["env"]["DIGEST"] == "${{ steps.reuse.outputs.digest || steps.build.outputs.digest }}"
    assert 'ai.zlia.build-key' in probe["run"]
    receipt = next(step for step in steps if step.get("name") == "Record the built image digest")
    assert steps.index(receipt) > steps.index(probe)
    assert 'test "$existing" = "$DIGEST"' in receipt["run"]


def test_browser_worker_probe_runs_the_installed_browser_offline() -> None:
    path: Final = Path(__file__).resolve().parents[2] / ".github/workflows/publish-deployment-images.yml"
    workflow: Final = JSON_MAP.validate_python(yaml.load(path.read_text(encoding="utf-8"), Loader=yaml.BaseLoader))
    jobs: Final = JSON_MAP.validate_python(workflow["jobs"])
    build: Final = JSON_MAP.validate_python(jobs["build-and-publish"])
    steps: Final = STEP_LIST.validate_python(build["steps"])
    probe: Final = next(step for step in steps if step.get("id") == "probe")
    commands: Final = TypeAdapter(str).validate_python(probe["run"])
    assert 'browser-worker) docker run --rm --network none "$ref" self-check ;;' in commands
    assert "chromium.launch" not in commands


def test_model_catalog_and_authorization_regressions_gate_image_publication() -> None:
    root: Final = Path(__file__).resolve().parents[2]
    workflow: Final = JSON_MAP.validate_python(yaml.load(
        (root / ".github/workflows/publish-deployment-images.yml").read_text(encoding="utf-8"), Loader=yaml.BaseLoader,
    ))
    jobs: Final = JSON_MAP.validate_python(workflow["jobs"])
    verify: Final = JSON_MAP.validate_python(jobs["verify-quota"])
    commands: Final = "\n".join(
        TypeAdapter(str).validate_python(step.get("run", "")) for step in STEP_LIST.validate_python(verify["steps"])
    )
    for test in (
        "account-pool/tests/account_pool/test_contracts.py",
        "account-pool/tests/account_pool/test_oauth_automation.py",
        "account-pool/tests/account_pool/test_cliproxy_supplier_client.py",
        "RuntimeConfigDialog.integration.test.tsx",
        "RuntimePolicyDialog.integration.test.tsx",
        "account-pool/page.integration.test.tsx",
        "src/app/(dashboard)/layout.test.tsx",
        "AccountPoolApi.test.ts",
        "AccountPoolFormatters.test.ts",
    ):
        assert test in commands
    for path in shlex.split(commands):
        if path.startswith(("account-pool/tests/", "src/")) and path.endswith((".py", ".ts", ".tsx")):
            base: Final = root / "ui/litellm-dashboard" if path.startswith("src/") else root
            assert (base / path).is_file(), path
    dockerfile: Final = (root / "account-pool/cliproxy-adapter/Dockerfile").read_text(encoding="utf-8")
    assert "go test -mod=readonly ./internal/api/handlers/management -run '^TestCodexModelCatalog' -count=1" in dockerfile
    assert dockerfile.index("go test") < dockerfile.index("go build")


def test_gateway_release_uses_root_locked_pool_dependency_and_completion_regressions() -> None:
    import tomllib

    root = Path.cwd()
    project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    lock = tomllib.loads((root / "uv.lock").read_text(encoding="utf-8"))
    requirements = tuple(item for item in project["dependency-groups"]["dev"]
        if isinstance(item, str) and item.startswith("psycopg-pool=="))
    assert len(requirements) == 1, "root frozen CI dependencies must install the Manager connection pool"
    pinned = requirements[0].split("==", 1)[1]
    pools = tuple(package for package in lock["package"] if package["name"] == "psycopg-pool")
    assert len(pools) == 1 and pools[0]["version"] == pinned
    workflow = (root / ".github/workflows/publish-deployment-images.yml").read_text(encoding="utf-8")
    assert "--frozen --group ci --group proxy-dev --extra proxy" in workflow
    assert "test_account_pool_finish_latency.py" in workflow and "test_account_pool_protocols.py" in workflow


def test_verify_quota_workflow_selectors_and_local_gate_script_stay_in_sync() -> None:
    import importlib.util

    root: Final = Path(__file__).resolve().parents[2]
    script_path: Final = root / "scripts" / "verify_release_gate.py"
    spec_loader: Final = importlib.util.spec_from_file_location("verify_release_gate", script_path)
    assert spec_loader is not None and spec_loader.loader is not None
    gate: Final = importlib.util.module_from_spec(spec_loader)
    import sys

    sys.modules[spec_loader.name] = gate
    spec_loader.loader.exec_module(gate)

    parsed: Final = gate.parse_verify_quota_workflow(root / ".github" / "workflows" / "publish-deployment-images.yml")
    assert any(target.startswith("tests/test_litellm/") for target in parsed.pytest_targets)
    assert any(target.startswith("account-pool/tests/") for target in parsed.pytest_targets)
    assert any(
        "test_glm_messages_translates_thinking_to_chat_thinking_and_effort" in target
        for target in parsed.pytest_targets
    )
    assert any(
        "test_glm_explicit_native_messages_keeps_original_thinking" in target
        for target in parsed.pytest_targets
    )
    assert any("test_account_pool_automation.py" in target for target in parsed.pytest_targets)
    assert any("test_tracked_projects.py" in target for target in parsed.pytest_targets)
    assert "account-pool/browser-worker/automation/login_script.test.mjs" in parsed.repo_node_tests
    assert len(parsed.repo_node_tests) == 5
    assert gate.validate_workflow_selectors(root, parsed) == ()

    bogus: Final = gate.WorkflowGateSpec(
        pytest_targets=(
            "tests/test_litellm/proxy/management_endpoints/test_account_pool_protocols.py::nonexistent_symbol",
            "tests/test_litellm/nonexistent_gate_file.py",
        ),
        node_tests=("scripts/missing-security.test.mjs",),
        vitest_batches=(gate.VitestBatch(project="unit", files=("src/nonexistent_ui_gate.test.ts",)),),
    )
    errors: Final = gate.validate_workflow_selectors(root, bogus)
    assert len(errors) == 4
    assert any("nonexistent_symbol" in err for err in errors)
    assert any("nonexistent_gate_file.py" in err for err in errors)
    assert any("missing-security.test.mjs" in err for err in errors)
    assert any("nonexistent_ui_gate.test.ts" in err for err in errors)


def test_local_gate_detects_staged_changes(tmp_path: Path) -> None:
    from scripts import verify_release_gate as gate

    def git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)

    git("init", "-q", "--template=")
    git(
        "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
        "-c", "commit.gpgsign=false", "commit", "--allow-empty", "-qm", "fixture",
    )
    path: Final = tmp_path / "litellm" / "fixture.py"
    path.parent.mkdir()
    path.write_bytes(b"value = 1  \n")
    assert gate._changed_files(tmp_path, "HEAD") == ("litellm/fixture.py",)
    git("add", "--", "litellm/fixture.py")
    assert gate._changed_files(tmp_path, "HEAD") == ("litellm/fixture.py",)
    working, staged = gate._git_diff_checks(tmp_path)
    assert working.ok and not staged.ok
    assert "fixture.py" in staged.detail

    path.write_bytes(b"value = 2\n")
    git("add", "--", "litellm/fixture.py")
    assert all(check.ok for check in gate._git_diff_checks(tmp_path))
    ui: Final = tmp_path / "ui" / "litellm-dashboard" / "示例.ts"
    ui.parent.mkdir(parents=True)
    ui.touch()
    git("add", "--", "ui")
    assert gate._changed_files(tmp_path, "HEAD") == ("litellm/fixture.py", "ui/litellm-dashboard/示例.ts")
