"""本文件验证 Docker 命令边界及 Compose 插值，应用归档不能触发拉取或构建。"""

from __future__ import annotations

import io
import json
import tarfile
from dataclasses import replace
from pathlib import Path
from typing import Final

import pytest
import yaml
from account_pool.release_compatibility import (
    additive_manager_schema_upgrade,
    digest_sources,
    forward_compatible_manager_upgrade,
)
from account_pool.release_models import ReleasePair
from account_pool.release_runtime import (
    ContainerInspection,
    DockerReleaseRuntime,
    ReleaseSettings,
    image_pair,
    snapshot_container,
)


def test_release_worker_uses_separate_exec_proxy_without_widening_manager_access() -> None:
    compose = yaml.safe_load((Path(__file__).parents[2] / "deploy/docker-compose.yml").read_text(encoding="utf-8"))
    services = compose["services"]
    proxy = services["release-docker-socket-proxy"]
    worker = services["release-worker"]
    assert proxy["environment"]["EXEC"] == "1"
    assert services["docker-socket-proxy"]["environment"]["EXEC"] == "0"
    assert proxy["networks"] == ["release-socket"]
    assert compose["networks"]["release-socket"]["internal"] is True
    assert not proxy.get("ports")
    assert proxy["image"] == services["docker-socket-proxy"]["image"]
    assert worker["environment"]["ACCOUNT_POOL_RELEASE_DOCKER_HOST"] == "tcp://release-docker-socket-proxy:2375"
    assert "release-socket" in worker["networks"] and "account-pool-socket" not in worker["networks"]
    assert "release-socket" not in services["account-pool"]["networks"]
    assert "release-socket" not in services["litellm"]["networks"]


@pytest.mark.parametrize(
    "path", ("account-pool/.env.example", "account-pool/docker-compose.manager.yml", "deploy/docker-compose.yml")
)
def test_deployment_does_not_request_retired_upstream_settings(path: str) -> None:
    template: Final = (Path(__file__).parents[2] / path).read_text(encoding="utf-8")
    assert "ACCOUNT_POOL_MANAGER_TOKEN" in template
    assert "UPSTREAM_SYNC_" not in template


def test_deploy_compose_grants_litellm_host_gateway_for_clash_proxies() -> None:
    compose = yaml.safe_load((Path(__file__).parents[2] / "deploy/docker-compose.yml").read_text(encoding="utf-8"))
    services = compose["services"]
    assert "host.docker.internal:host-gateway" in services["litellm"].get("extra_hosts", [])
    assert "host.docker.internal:host-gateway" in services["account-pool"].get("extra_hosts", [])


def test_release_settings_accepts_private_release_proxy_but_manager_does_not(tmp_path: Path) -> None:
    from account_pool.config import Settings

    endpoint = "tcp://release-docker-socket-proxy:2375"
    settings = ReleaseSettings.model_validate(
        {"token": "t" * 32, "root": tmp_path, "deployment": tmp_path.parent / "deploy", "docker_host": endpoint}
    )
    assert settings.docker_host == endpoint
    with pytest.raises(ValueError):
        Settings.validate_docker_host(endpoint)


def test_runtime_rollout_schema_upgrade_is_exact_and_cannot_be_reversed() -> None:
    root = Path(__file__).resolve().parents[1] / "account_pool"
    baseline = tuple((str(path.relative_to(root)), path.read_bytes()) for path in root.rglob("*.py")
                     if path.name != "runtime_rollout_repository.py") + (("schema.prisma", b"unchanged"),)
    source = (root / "runtime_rollout_repository.py").read_bytes()
    target = (*baseline, ("runtime_rollout_repository.py", source))
    assert additive_manager_schema_upgrade(baseline, target)
    assert not additive_manager_schema_upgrade(target, baseline)
    assert not additive_manager_schema_upgrade(baseline, (*baseline, (
        "runtime_rollout_repository.py", source.replace(b"phase text NOT NULL", b"phase integer NOT NULL"),
    )))
    assert not additive_manager_schema_upgrade(baseline, (*target, ("bad.py", b'SQL="DROP TABLE old"')))


def schema_contract(source: str, name: str = "account_pool/settings.py") -> bytes:
    data: Final = source.encode()
    output: Final = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w") as archive:
        member: Final = tarfile.TarInfo(name)
        member.size = len(data)
        archive.addfile(member, io.BytesIO(data))
    with tarfile.open(fileobj=io.BytesIO(output.getvalue())) as archive:
        return DockerReleaseRuntime._schema_member(archive, archive.getmembers()[0])


@pytest.mark.parametrize(
    "changed",
    (
        'SQL = "CREATE TABLE account_pool_settings (state text);"\n'
        "class Settings(BaseModel):\n    full_log_skip_failed: bool = False\n",
        'SQL = "CREATE TABLE account_pool_settings (state text);"\n'
        'class Settings(BaseModel):\n    state: Literal["pending", "standard"] = "pending"\n',
    ),
)
def test_persisted_json_contract_changes_block_image_only_rollback(changed: str) -> None:
    old: Final = (
        'SQL = "CREATE TABLE account_pool_settings (state text);"\n'
        'class Settings(BaseModel):\n    state: Literal["pending"] = "pending"\n'
    )
    assert schema_contract(old) != schema_contract(changed)


def test_non_persistent_api_contract_changes_do_not_block_image_only_rollback() -> None:
    old: Final = (
        'Target = Literal["cliproxyapi"]\nclass ImageView(BaseModel):\n    target: Target = "cliproxyapi"\n'
    )
    changed: Final = (
        'Target = Literal["cliproxyapi", "litellm"]\n'
        "class ImageView(BaseModel):\n"
        '    target: Target = "cliproxyapi"\n'
        '    latest_tag: str = ""\n'
    )
    assert schema_contract(old, "account_pool/management_api.py") == schema_contract(
        changed, "account_pool/management_api.py"
    )


def test_contract_fingerprint_ignores_method_bodies_and_formatting() -> None:
    old: Final = (
        'SQL = "CREATE TABLE account_pool_settings (enabled boolean);"\n'
        "class Settings(BaseModel):\n    enabled: bool = True\n    def ready(self): return True\n"
    )
    changed: Final = (
        'SQL = "CREATE TABLE account_pool_settings (enabled boolean);"\n'
        "class Settings(BaseModel):\n    enabled: bool=True\n    def ready(self): return False\n"
    )
    assert schema_contract(old) == schema_contract(changed)


def test_contract_fingerprint_ignores_file_moves_but_preserves_fields_and_aliases() -> None:
    source = (
        'SQL = "CREATE TABLE account_pool_settings (mode text);"\n'
        'class Settings(BaseModel):\n    mode: Literal["a"] = "a"\nKind = Literal["a"]\n'
    )
    assert schema_contract(source) == schema_contract(source, "account_pool/providers/contracts.py")
    assert schema_contract(source) != schema_contract(source.replace('Literal["a"]', 'Literal["b"]'))


def test_docker_dangling_images_summary_and_prune_never_use_volumes_or_all(tmp_path: Path) -> None:
    calls: list[tuple[str, ...]] = []
    dangling_project_unused: Final = "sha256:" + "1" * 64
    dangling_project_used: Final = "sha256:" + "2" * 64
    dangling_foreign_unused: Final = "sha256:" + "3" * 64
    state = {"removed": False}

    project_unused_doc: Final = {
        "Id": dangling_project_unused,
        "Size": 4096,
        "RepoTags": ["<none>:<none>"],
        "RepoDigests": ["ghcr.io/vvv-345/litellm-cliproxyapi@sha256:" + "a" * 64],
        "Config": {"Labels": {"ai.zlia.component": "litellm"}},
    }
    foreign_unused_doc: Final = {
        "Id": dangling_foreign_unused,
        "Size": 9999,
        "RepoTags": ["<none>:<none>"],
        "RepoDigests": ["other-org/app@sha256:" + "b" * 64],
        "Config": {"Labels": {"org.opencontainers.image.title": "other-app"}},
    }

    def fake_command(*args: str, timeout: int = 120) -> bytes:
        calls.append(args)
        if args == ("image", "ls", "--filter", "dangling=true", "--quiet", "--no-trunc"):
            if state["removed"]:
                return f"{dangling_project_used}\n{dangling_foreign_unused}\n".encode()
            return f"{dangling_project_unused}\n{dangling_project_used}\n{dangling_foreign_unused}\n{dangling_project_unused}\n".encode()
        if args == ("ps", "-aq"):
            return b"abcdef123456\n"
        if args == ("inspect", "abcdef123456"):
            return json.dumps([{"Image": dangling_project_used, "Name": "/busy", "Config": {}}]).encode()
        if args == ("image", "inspect", dangling_project_unused, dangling_foreign_unused):
            return json.dumps([project_unused_doc, foreign_unused_doc]).encode()
        if args == ("image", "inspect", dangling_project_unused):
            return json.dumps([project_unused_doc]).encode()
        if args == ("image", "rm", dangling_project_unused):
            state["removed"] = True
            return b"Untagged\nDeleted\n"
        raise AssertionError(f"unexpected docker command: {args}")

    settings: Final = ReleaseSettings.model_validate(
        {
            "token": "t" * 32,
            "root": tmp_path / "backups",
            "deployment": tmp_path / "deploy",
            "docker_host": "tcp://release-docker-socket-proxy:2375",
        }
    )
    runtime: Final = DockerReleaseRuntime(settings, command=fake_command)
    assert runtime.dangling_images_summary() == (1, 4096)
    assert runtime.prune_dangling_images() == (1, 4096)
    assert ("image", "rm", dangling_project_unused) in calls
    for args in calls:
        assert "prune" not in args
        assert "-a" not in args
        assert "--all" not in args
        assert "--volumes" not in args
        assert dangling_foreign_unused not in args or args[0:2] == ("image", "inspect")
    assert ("image", "rm", dangling_foreign_unused) not in calls
    assert ("image", "rm", dangling_project_used) not in calls


def test_forward_compatible_policy_upgrade_requires_omitting_default_optional_field() -> None:
    old: Final = b"""\
SQL = "CREATE TABLE account_pool_policies (policy jsonb NOT NULL);"
class TransportPolicy(BaseModel):
    request_timeout_seconds: int = 120
"""
    target: Final = b"""\
SQL = "CREATE TABLE account_pool_policies (policy jsonb NOT NULL);"
class TransportPolicy(BaseModel):
    read_timeout_seconds: int | None = Field(default=None, ge=1, le=3600)
    request_timeout_seconds: int = 120

def persisted_policy(policy):
    return policy.model_dump(mode="json", exclude_none=True)
"""
    assert forward_compatible_manager_upgrade(
        (("policies.py", old), ("schema.prisma", b"model A { id String @id }")),
        (("policies.py", target), ("schema.prisma", b"model A { id String @id }")),
    )


def test_forward_compatible_policy_upgrade_rejects_persisted_default_field() -> None:
    old: Final = b"""\
SQL = "CREATE TABLE account_pool_policies (policy jsonb NOT NULL);"
class TransportPolicy(BaseModel):
    request_timeout_seconds: int = 120
"""
    target: Final = b"""\
SQL = "CREATE TABLE account_pool_policies (policy jsonb NOT NULL);"
class TransportPolicy(BaseModel):
    read_timeout_seconds: int | None = Field(default=None, ge=1, le=3600)
    request_timeout_seconds: int = 120

def persisted_policy(policy):
    return policy.model_dump(mode="json")
"""
    assert not forward_compatible_manager_upgrade(
        (("policies.py", old), ("schema.prisma", b"model A { id String @id }")),
        (("policies.py", target), ("schema.prisma", b"model A { id String @id }")),
    )


def test_forward_compatible_policy_upgrade_rejects_additional_manager_schema_changes() -> None:
    old: Final = b"""\
SQL = "CREATE TABLE account_pool_policies (policy jsonb NOT NULL);"
class TransportPolicy(BaseModel):
    request_timeout_seconds: int = 120
"""
    target: Final = b"""\
SQL = "CREATE TABLE account_pool_policies (policy jsonb NOT NULL);"
class TransportPolicy(BaseModel):
    read_timeout_seconds: int | None = Field(default=None, ge=1, le=3600)
    request_timeout_seconds: int = 120

def persisted_policy(policy):
    return policy.model_dump(mode="json", exclude_none=True)
"""
    extra_schema: Final = b'SQL = "ALTER TABLE account_pool_policies ADD COLUMN extra text"\n'
    assert not forward_compatible_manager_upgrade(
        (("account_pool/policies.py", old), ("schema.prisma", b"model A { id String @id }")),
        (
            ("account_pool/policies.py", target),
            ("account_pool/migrations.py", extra_schema),
            ("schema.prisma", b"model A { id String @id }"),
        ),
    )


def test_forward_compatible_policy_upgrade_rejects_prisma_schema_changes() -> None:
    old: Final = b"""\
SQL = "CREATE TABLE account_pool_policies (policy jsonb NOT NULL);"
class TransportPolicy(BaseModel):
    request_timeout_seconds: int = 120
"""
    target: Final = b"""\
SQL = "CREATE TABLE account_pool_policies (policy jsonb NOT NULL);"
class TransportPolicy(BaseModel):
    read_timeout_seconds: int | None = Field(default=None, ge=1, le=3600)
    request_timeout_seconds: int = 120

def persisted_policy(policy):
    return policy.model_dump(mode="json", exclude_none=True)
"""
    assert not forward_compatible_manager_upgrade(
        (("account_pool/policies.py", old), ("schema.prisma", b"model A { id String @id }")),
        (("account_pool/policies.py", target), ("schema.prisma", b"model A { id String @id\n value String }")),
    )


def test_forward_compatible_policy_upgrade_requires_schema_evidence_for_both_versions() -> None:
    old: Final = b"""\
class TransportPolicy(BaseModel):
    request_timeout_seconds: int = 120
"""
    target: Final = b"""\
class TransportPolicy(BaseModel):
    read_timeout_seconds: int | None = Field(default=None, ge=1, le=3600)
    request_timeout_seconds: int = 120

def persisted_policy(policy):
    return policy.model_dump(mode="json", exclude_none=True)
"""
    schema: Final = b"model A { id String @id }"
    assert not forward_compatible_manager_upgrade(
        (("policies.py", old), ("schema.prisma", schema)), (("policies.py", target),)
    )
    assert not forward_compatible_manager_upgrade(
        (("policies.py", old),), (("policies.py", target), ("schema.prisma", schema))
    )


def test_credential_contract_follows_moved_encryption_definitions_and_detects_changes() -> None:
    from account_pool.release_compatibility import credential_contract

    encryption = b'class SecretPurpose(Enum):\n    STATE = "state"\nclass EnvironmentSecretDeriver:\n    def derive(self): return "v1"\nclass StateCipher:\n    def seal(self, text): return text\n'
    stores = {"repository.py": b"storage-v1", "management_repository.py": b"keys-v1"}
    proxy = {"virtual_key_secret.py": b"key-v1", "encrypt_decrypt_utils.py": b"cipher-v1"}
    before = credential_contract({**stores, "secrets.py": encryption}, proxy)
    after = credential_contract(
        {**stores, "shared/secrets.py": encryption, "secrets.py": b"from shared.secrets import StateCipher"}, proxy
    )
    assert before and before == after
    assert before != credential_contract({**stores, "secrets.py": encryption.replace(b"v1", b"v2")}, proxy)
    assert credential_contract(stores, proxy) == ""


class Commands:
    def __init__(self) -> None:
        self.calls: tuple[tuple[str, ...], ...] = ()

    def __call__(self, *args: str, timeout: int = 120) -> bytes:
        self.calls += (args,)
        if args[0] == "cp":
            data = io.BytesIO()
            source = b"async def lifespan(app):\n yield\n"
            with tarfile.open(fileobj=data, mode="w") as archive:
                member = tarfile.TarInfo("app.py")
                member.size = len(source)
                archive.addfile(member, io.BytesIO(source))
            return data.getvalue()
        if args[0] == "ps":
            return b"a" * 12 if args[-1].endswith("=litellm") else b"b" * 12
        if args[0] == "inspect":
            return json.dumps([{"Image": "sha256:" + char * 64, "Config": {}} for char in ("a", "b")]).encode()
        if args[:2] == ("image", "inspect"):
            return json.dumps(
                [{"Id": args[2], "Size": 100, "Config": {"Labels": {"org.opencontainers.image.revision": "c" * 40}}}]
            ).encode()
        return b""


def test_apply_never_pulls_builds_or_replaces_worker_and_preserves_dollar_values(tmp_path: Path) -> None:
    command: Final = Commands()
    runtime: Final = DockerReleaseRuntime(
        ReleaseSettings.model_validate({"token": "t" * 32, "root": tmp_path, "deployment": tmp_path.parent / "deploy"}),
        command,
    )
    target: Final = runtime.current()
    runtime.apply(target, b'{"services":{"litellm":{"environment":{"PASSWORD":"one$two"}},"account-pool":{}}}')
    compose: Final = next(call for call in command.calls if call[0] == "compose")
    assert "--no-build" in compose and "--no-deps" in compose
    assert compose[compose.index("--pull") + 1] == "never"
    assert compose[-2:] == ("litellm", "account-pool")
    assert not any(call[:2] in (("image", "pull"), ("image", "build")) for call in command.calls)
    assert "one$$two" in (tmp_path / "switch-compose.json").read_text()
    assert "one$two" in (tmp_path / "active-compose.json").read_text()
    assert ReleasePair.model_validate_json((tmp_path / "active-pair.json").read_bytes()) == target


def test_pair_identity_uses_images_and_not_discovery_order(tmp_path: Path) -> None:
    runtime: Final = DockerReleaseRuntime(
        ReleaseSettings.model_validate({"token": "t" * 32, "root": tmp_path, "deployment": tmp_path.parent / "deploy"}),
        Commands(),
    )
    current: Final = runtime.current()
    assert image_pair((current.images[1], current.images[0])).id == current.id


@pytest.mark.parametrize("used,foreign", ((False, False), (True, False), (False, True)))
def test_image_cleanup_checks_all_containers_and_tags_without_force(tmp_path, used, foreign):
    from account_pool.release_store import ReleaseError

    calls = []
    repositories = {"a": "ghcr.io/vvv-345/litellm", "b": "ghcr.io/vvv-345/account-pool-manager"}

    def command(*args, timeout=120):
        calls.append(args)
        if args == ("ps", "-aq"):
            return b"container"
        if args[0] == "inspect":
            return json.dumps(
                [{"Name": "/stopped-worker", "Image": "sha256:" + ("a" if used else "d") * 64, "Config": {}}]
            ).encode()
        if args[:2] == ("image", "inspect"):
            char = args[2][-1]
            return json.dumps(
                [
                    {
                        "Id": args[2],
                        "Size": 100,
                        "RepoTags": [
                            repositories[char] + ":v1.2",
                            *(["unrelated/app:keep"] if foreign and char == "b" else []),
                        ],
                        "Config": {"Labels": {"org.opencontainers.image.revision": "c" * 40}},
                    }
                ]
            ).encode()
        if args[:2] == ("image", "rm"):
            return b"Deleted"
        if args == ("image", "ls", "--quiet", "--no-trunc"):
            return b""
        raise AssertionError(args)

    runtime = DockerReleaseRuntime(
        ReleaseSettings(token="t" * 32, root=tmp_path, deployment=tmp_path.parent / "deploy"), command
    )
    target = image_pair(
        (
            runtime.inspect_image("sha256:" + "a" * 64, "litellm"),
            runtime.inspect_image("sha256:" + "b" * 64, "account-pool"),
        )
    )
    if used or foreign:
        with pytest.raises(ReleaseError):
            runtime.remove_images(target)
        assert not any(call[:2] == ("image", "rm") for call in calls)
    else:
        runtime.remove_images(target)
        assert [call for call in calls if call[:2] == ("image", "rm")] == [
            ("image", "rm", "ghcr.io/vvv-345/litellm:v1.2"),
            ("image", "rm", "ghcr.io/vvv-345/account-pool-manager:v1.2"),
        ]
    assert not any("--force" in call or "prune" in call for call in calls)


def test_image_discovery_accepts_version_aliases_and_backup_only_images(tmp_path):
    calls = []

    def command(*args, timeout=120):
        calls.append(args)
        if args[:2] == ("image", "ls"):
            if args[2] == "ghcr.io/vvv-345/litellm":
                return b"sha256:" + b"a" * 64 + b"\nsha256:" + b"a" * 64
            if args[2] == "litellm-backup/account-pool":
                return b"sha256:" + b"b" * 64
            return b""
        if args[:2] == ("image", "inspect"):
            return json.dumps(
                [{"Id": args[2], "Size": 100, "Config": {"Labels": {"org.opencontainers.image.revision": "c" * 40}}}]
            ).encode()
        raise AssertionError(args)

    runtime = DockerReleaseRuntime(
        ReleaseSettings(token="t" * 32, root=tmp_path, deployment=tmp_path.parent / "deploy"), command
    )
    pairs = runtime.discover()
    assert len(pairs) == 1
    assert pairs[0].commit == "c" * 40
    assert {image.image_id for image in pairs[0].images} == {"sha256:" + "a" * 64, "sha256:" + "b" * 64}
    assert not any(call[1] in ("pull", "build", "rm") for call in calls)


def test_pinned_candidate_pull_checks_image_identity_before_deploy(tmp_path: Path) -> None:
    from account_pool.release_models import ReleaseCandidate, RemoteReleaseImage
    from account_pool.release_store import ReleaseError

    calls = []

    def command(*args, timeout=120):
        calls.append(args)
        if args[:2] == ("image", "pull") and args[2].startswith("ghcr.io/vvv-345/litellm-cliproxyapi@"):
            raise ReleaseError("manifest unknown")
        if args[:2] == ("image", "inspect"):
            return json.dumps(
                [
                    {
                        "Id": "sha256:" + "f" * 64,
                        "Size": 100,
                        "Config": {"Labels": {"org.opencontainers.image.revision": "a" * 40}},
                    }
                ]
            ).encode()
        return b""

    runtime = DockerReleaseRuntime(
        ReleaseSettings.model_validate({"token": "t" * 32, "root": tmp_path, "deployment": tmp_path.parent / "deploy"}),
        command,
    )
    selected = ReleaseCandidate(
        commit="a" * 40,
        images=tuple(
            RemoteReleaseImage(
                service=service,
                digest="sha256:" + str(index + 1) * 64,
                image_id="sha256:" + str(index + 3) * 64,
            )
            for index, service in enumerate(("litellm", "account-pool"))
        ),
    )
    with pytest.raises(ReleaseError, match="镜像身份"):
        runtime.pull_candidate(selected)
    assert calls[1] == ("image", "pull", "ghcr.io/vvv-345/litellm@sha256:" + "1" * 64)
    assert not any(call[0] == "compose" for call in calls)


def test_apply_checks_application_readiness_not_only_container_liveness(tmp_path: Path) -> None:
    command = Commands()
    runtime = DockerReleaseRuntime(
        ReleaseSettings.model_validate({"token": "t" * 32, "root": tmp_path, "deployment": tmp_path.parent / "deploy"}),
        command,
    )
    runtime.apply(runtime.current(), b'{"services":{"litellm":{},"account-pool":{}}}')
    scripts = [call[-1] for call in command.calls if call[0] == "exec"]
    assert any("/health/readiness" in script for script in scripts)
    assert any("/api/environments" in script for script in scripts)


@pytest.mark.parametrize("store", ("classic", "containerd"))
@pytest.mark.parametrize("matching_commit", (True, False))
def test_pinned_pull_accepts_both_docker_image_stores_without_relaxing_revision(tmp_path, store, matching_commit):
    from account_pool.release_models import ReleaseCandidate, RemoteReleaseImage
    from account_pool.release_store import ReleaseError

    selected = ReleaseCandidate(
        commit="a" * 40,
        images=tuple(
            RemoteReleaseImage(
                service=service, digest="sha256:" + str(index + 1) * 64, image_id="sha256:" + str(index + 3) * 64
            )
            for index, service in enumerate(("litellm", "account-pool"))
        ),
    )

    def command(*args, timeout=120):
        if args[:2] == ("image", "pull") and args[2].startswith("ghcr.io/vvv-345/litellm-cliproxyapi@"):
            raise ReleaseError("manifest unknown")
        if args[:2] != ("image", "inspect"):
            return b""
        image = next(image for image in selected.images if args[2].endswith(image.digest))
        return json.dumps(
            [
                {
                    "Id": image.image_id if store == "classic" else image.digest,
                    "Size": 100,
                    "Config": {
                        "Labels": {
                            "org.opencontainers.image.revision": selected.commit if matching_commit else "b" * 40
                        }
                    },
                }
            ]
        ).encode()

    runtime = DockerReleaseRuntime(
        ReleaseSettings.model_validate({"token": "t" * 32, "root": tmp_path, "deployment": tmp_path.parent / "deploy"}),
        command,
    )
    if not matching_commit:
        with pytest.raises(ReleaseError, match="镜像身份"):
            runtime.pull_candidate(selected)
        return
    actual = runtime.pull_candidate(selected)
    assert actual.commit == selected.commit
    assert tuple(image.image_id for image in actual.images) == tuple(
        image.image_id if store == "classic" else image.digest for image in selected.images
    )


def test_first_backup_captures_actual_mounts_ports_and_environment() -> None:
    container: Final = ContainerInspection.model_validate(
        {
            "Image": "sha256:" + "a" * 64,
            "Config": {"Env": ["KEY=literal$value"], "Cmd": ["start"], "User": "65532:65532"},
            "Mounts": [
                {
                    "Type": "volume",
                    "Name": "existing_data",
                    "Source": "/var/lib/docker/volumes/existing_data",
                    "Destination": "/data",
                    "RW": True,
                },
                {"Type": "bind", "Source": "/opt/original", "Destination": "/config", "RW": False},
            ],
            "HostConfig": {
                "ReadonlyRootfs": True,
                "PortBindings": {"4000/tcp": [{"HostIp": "127.0.0.1", "HostPort": "4001"}]},
            },
        }
    )
    config: Final = snapshot_container(
        {"volumes": ["new_empty_data:/data"], "environment": {"KEY": "changed"}}, container
    )
    assert config["environment"] == {"KEY": "literal$value"}
    assert config["read_only"] is True
    assert config["volumes"] == [
        {"type": "volume", "source": "existing_data", "target": "/data", "read_only": False},
        {"type": "bind", "source": "/opt/original", "target": "/config", "read_only": True},
    ]
    assert config["ports"] == [{"target": 4000, "protocol": "tcp", "host_ip": "127.0.0.1", "published": "4001"}]


class InspectionCommands:
    def __init__(self) -> None:
        self.calls: tuple[tuple[str, ...], ...] = ()

    def __call__(self, *args: str, timeout: int = 120) -> bytes:
        self.calls += (args,)
        if args[0] != "cp":
            return b""
        source: Final = args[1].partition(":")[2]
        files: Final = {
            "/app/account_pool": {
                "account_pool/repository.py": b'SQL = "CREATE TABLE old_table (id uuid)"\n',
                "account_pool/extra.sql": b"SELECT 1;\n",
                "account_pool/release_runtime.py": b"worker-source",
            },
            "/app/schema.prisma": {"schema.prisma": b"model A {\r\n id String @id\r\n}\r\n"},
            "/app/.venv/pyvenv.cfg": {"pyvenv.cfg": b"version_info = 3.13.15\n"},
            "/app/.venv/lib/python3.13/site-packages/litellm/proxy/management_endpoints": {
                "account_pool_full_logs.py": b"class FullLogStore: pass",
                "account_pool_full_log_api.py": b"def create_full_log_router(): pass",
            },
            "/app/.venv/lib/python3.13/site-packages/litellm_proxy_extras/migrations": {
                "migrations/001/migration.sql": b"CREATE TABLE example(id INTEGER);",
            },
        }.get(source, {Path(source).name: b"source"})
        output: Final = io.BytesIO()
        with tarfile.open(fileobj=output, mode="w") as archive:
            for name, body in files.items():
                member: Final = tarfile.TarInfo(name)
                member.size = len(body)
                archive.addfile(member, io.BytesIO(body))
        return output.getvalue()


def test_static_inspection_reads_installed_sources_without_starting_target(tmp_path: Path) -> None:
    command: Final = InspectionCommands()
    runtime: Final = DockerReleaseRuntime(
        ReleaseSettings.model_validate({"token": "t" * 32, "root": tmp_path, "deployment": tmp_path.parent / "deploy"}),
        command,
    )
    image_runtime: Final = DockerReleaseRuntime(runtime.settings, Commands())
    image: Final = next(item for item in image_runtime.current().images if item.service == "litellm")
    sources: Final = runtime._inspection_sources(image)
    assert b"create_full_log_router" in sources["account_pool_full_log_api.py"]
    assert sources["migration-history"]
    assert "encrypt_decrypt_utils.py" in sources
    assert command.calls[0][:6] == ("create", "--name", command.calls[0][2], "--network", "none", "--entrypoint")
    assert command.calls[-1] == ("rm", "-v", command.calls[0][2])
    assert not any(call[0] in ("start", "run", "exec") for call in command.calls)
    assert digest_sources({"migration-history": b""}, ("migration-history",)) == ""


OAUTH_BROWSER_DDL: Final = (
    "CREATE TABLE IF NOT EXISTS account_pool_oauth_browser_sessions ( id uuid PRIMARY KEY, "
    "environment_id uuid NOT NULL REFERENCES account_pool_environments(id) ON DELETE CASCADE, "
    "status text NOT NULL, expires_at timestamptz NOT NULL, payload jsonb NOT NULL )",
    "CREATE INDEX IF NOT EXISTS account_pool_oauth_browser_sessions_environment_idx "
    "ON account_pool_oauth_browser_sessions (environment_id)",
    "CREATE UNIQUE INDEX IF NOT EXISTS account_pool_oauth_browser_sessions_active_environment_idx "
    "ON account_pool_oauth_browser_sessions (environment_id) WHERE status IN ('starting', 'active')",
    "CREATE UNIQUE INDEX IF NOT EXISTS account_pool_oauth_browser_sessions_active_callback_environment_idx "
    "ON account_pool_oauth_browser_sessions (environment_id) WHERE status IN ('starting', 'active', 'callback_pending')",
)
OLD_POOL_SOURCE: Final = (
    'SQL = "CREATE TABLE account_pool_settings (mode text);"\n'
    'class Settings(BaseModel):\n    mode: Literal["a"] = "a"\nKind = Literal["a"]\n'
)


def test_oauth_browser_schema_upgrade_accepts_only_the_audited_forward_delta() -> None:
    from account_pool.release_compatibility import OAuthBrowserSchemaEvidence, oauth_browser_schema_upgrade

    before: Final = OAuthBrowserSchemaEvidence(
        prisma=b"model A {\n id String @id\n}\n",
        pool=schema_contract(OLD_POOL_SOURCE),
        sources="27e3e2ca5cdee2bbecba5c0f5accf77dafb9daf100e811244fd834610732fba5",
        startup="unchanged-startup-and-migrations",
    )
    after: Final = replace(
        before,
        pool=schema_contract(
            OLD_POOL_SOURCE + "\n".join(f"SQL_{index} = {ddl!r}" for index, ddl in enumerate(OAUTH_BROWSER_DDL))
        ),
        sources="aeb2c6886210594cb6652dc6541127d3468092989786aaf89518b4588a3bc953",
    )
    assert oauth_browser_schema_upgrade(before, after)
    assert not oauth_browser_schema_upgrade(after, before)
    assert not oauth_browser_schema_upgrade(before, before)
    assert not oauth_browser_schema_upgrade(after, after)
    assert not oauth_browser_schema_upgrade(replace(before, pool=b""), after)
    assert not oauth_browser_schema_upgrade(replace(before, startup=""), replace(after, startup=""))
    assert oauth_browser_schema_upgrade(before, replace(after, prisma=after.prisma.replace(b"\n", b"\r\n")))


@pytest.mark.parametrize(
    "changed_source, additions",
    (
        *(
            (OLD_POOL_SOURCE, tuple(ddl for index, ddl in enumerate(OAUTH_BROWSER_DDL) if index != missing))
            for missing in range(4)
        ),
        (OLD_POOL_SOURCE.replace("mode text", "mode integer"), OAUTH_BROWSER_DDL),
        (OLD_POOL_SOURCE.replace('Literal["a"]', 'Literal["b"]'), OAUTH_BROWSER_DDL),
        (OLD_POOL_SOURCE + 'EXTRA = "CREATE TABLE unrelated (id uuid)"\n', OAUTH_BROWSER_DDL),
        (OLD_POOL_SOURCE + 'EXTRA = "ALTER TABLE account_pool_settings ADD COLUMN extra text"\n', OAUTH_BROWSER_DDL),
        (OLD_POOL_SOURCE, (*OAUTH_BROWSER_DDL, OAUTH_BROWSER_DDL[0])),
        (OLD_POOL_SOURCE, (OAUTH_BROWSER_DDL[0].replace("status text", "status integer"), *OAUTH_BROWSER_DDL[1:])),
        ("", OAUTH_BROWSER_DDL),
    ),
    ids=(
        "missing-table",
        "missing-index-1",
        "missing-index-2",
        "missing-index-3",
        "old-column",
        "persisted-model",
        "extra-table",
        "extra-alter",
        "duplicate",
        "new-column",
        "removed-old-contract",
    ),
)
def test_oauth_browser_schema_upgrade_rejects_incomplete_or_additional_contract_changes(
    changed_source: str, additions: tuple[str, ...]
) -> None:
    from account_pool.release_compatibility import OAuthBrowserSchemaEvidence, oauth_browser_schema_upgrade

    before: Final = OAuthBrowserSchemaEvidence(
        prisma=b"schema",
        pool=schema_contract(OLD_POOL_SOURCE),
        sources="27e3e2ca5cdee2bbecba5c0f5accf77dafb9daf100e811244fd834610732fba5",
        startup="startup",
    )
    after: Final = replace(
        before,
        pool=schema_contract(
            changed_source + "\n".join(f"SQL_{index} = {ddl!r}" for index, ddl in enumerate(additions))
        ),
        sources="aeb2c6886210594cb6652dc6541127d3468092989786aaf89518b4588a3bc953",
    )
    assert not oauth_browser_schema_upgrade(before, after)


@pytest.mark.parametrize("changed", ("prisma", "startup", "sources", "old_sources"))
def test_oauth_browser_schema_upgrade_rejects_unaudited_sources_and_prisma_field_moves(changed: str) -> None:
    from account_pool.release_compatibility import OAuthBrowserSchemaEvidence, oauth_browser_schema_upgrade

    before: Final = OAuthBrowserSchemaEvidence(
        prisma=b"model A {\n id String @id\n value String\n}\nmodel B {\n id String @id\n}\n",
        pool=schema_contract(OLD_POOL_SOURCE),
        sources="unknown"
        if changed == "old_sources"
        else "27e3e2ca5cdee2bbecba5c0f5accf77dafb9daf100e811244fd834610732fba5",
        startup="startup",
    )
    after: Final = replace(
        before,
        prisma=b"model A {\n id String @id\n}\nmodel B {\n id String @id\n value String\n}\n"
        if changed == "prisma"
        else before.prisma,
        pool=schema_contract(
            OLD_POOL_SOURCE + "\n".join(f"SQL_{index} = {ddl!r}" for index, ddl in enumerate(OAUTH_BROWSER_DDL))
        ),
        sources="unknown"
        if changed == "sources"
        else "aeb2c6886210594cb6652dc6541127d3468092989786aaf89518b4588a3bc953",
        startup="changed-startup-or-migration" if changed == "startup" else before.startup,
    )
    assert not oauth_browser_schema_upgrade(before, after)


@pytest.mark.parametrize(
    "change",
    (
        b'\nSQL = "DROP TABLE account_pool_settings"',
        b'\nSQL = "TRUNCATE account_pool_settings"',
        b'\nSQL = "DR" + "OP TABLE account_pool_settings"',
        b"\nclass PersistedModel(BaseModel):\n    new_field: str",
    ),
)
def test_audited_manager_source_digest_detects_code_outside_schema_extraction(change: bytes) -> None:
    from account_pool.release_compatibility import manager_source_digest

    before: Final = (
        ("account_pool/repository.py", OLD_POOL_SOURCE.encode()),
        ("account_pool/app.py", b"initialize()\n"),
    )
    assert manager_source_digest(before) != manager_source_digest(((before[0][0], before[0][1] + change), before[1]))
    assert manager_source_digest(before) != manager_source_digest(
        (before[0], ("account_pool/app.py", b"other_init()\n"))
    )
    assert manager_source_digest(before) != manager_source_digest(
        (before[0], ("account_pool/moved/app.py", before[1][1]))
    )
    assert manager_source_digest(before) != manager_source_digest((*before, ("account_pool/new.sql", b"DROP TABLE x")))


def test_audited_manager_source_digest_normalizes_line_endings_and_ignores_only_worker_and_bytecode() -> None:
    from account_pool.release_compatibility import manager_source_digest

    before: Final = (("account_pool/app.py", b"initialize()\n"), ("account_pool/repository.py", b"schema\n"))
    assert manager_source_digest(before) == manager_source_digest(
        (
            ("account_pool/repository.py", b"schema\r\n"),
            ("account_pool/app.py", b"initialize()\r\n"),
            ("account_pool/release_runtime.py", b"worker-change"),
            ("account_pool/__pycache__/app.cpython-313.pyc", b"compiled"),
        )
    )
    assert manager_source_digest(before) != manager_source_digest(
        (*before, ("account_pool/application/release_new.py", b"new"))
    )


def test_oauth_browser_upgrade_runtime_reads_raw_prisma_and_complete_manager_sources(tmp_path: Path) -> None:
    from account_pool.release_compatibility import manager_source_digest

    command: Final = InspectionCommands()
    runtime: Final = DockerReleaseRuntime(
        ReleaseSettings.model_validate({"token": "t" * 32, "root": tmp_path, "deployment": tmp_path.parent / "deploy"}),
        command,
    )
    pair: Final = DockerReleaseRuntime(runtime.settings, Commands()).current()
    pool: Final = next(image for image in pair.images if image.service == "account-pool")
    sources: Final = runtime._upgrade_sources(pool)
    assert sources == (
        ("account_pool/repository.py", b'SQL = "CREATE TABLE old_table (id uuid)"\n'),
        ("account_pool/extra.sql", b"SELECT 1;\n"),
        ("account_pool/release_runtime.py", b"worker-source"),
    )
    evidence: Final = runtime._oauth_browser_schema_evidence(pair)
    assert evidence.prisma == b"model A {\r\n id String @id\r\n}\r\n"
    assert evidence.pool == b"CREATE TABLE old_table (id uuid)"
    assert evidence.sources == manager_source_digest(sources)
    assert evidence.startup
    assert not runtime.is_oauth_browser_schema_upgrade(pair, pair)
    assert not any(call[0] in ("start", "run", "exec") for call in command.calls)
    assert all("--network" in call and "none" in call for call in command.calls if call[0] == "create")


def lease_and_spend_index_sources() -> tuple[tuple[tuple[str, bytes], ...], tuple[tuple[str, bytes], ...]]:
    from account_pool.gateway_repository import _SCHEMA as leases
    from account_pool.management_repository import _SCHEMA as logs

    schema = (*leases, *logs)
    indexes = tuple(statement for statement in schema if any(
        name in statement for name in ("account_pool_leases_expires_idx", "account_pool_log_spend_env_idx")
    ))
    assert len(indexes) == 2
    baseline = (("schema.prisma", b"model A { id String @id }"), (
        "schema.py", f"SQL = {tuple(statement for statement in schema if statement not in indexes)!r}".encode(),
    ))
    return baseline, (*baseline, ("indexes.py", f"SQL = {indexes!r}".encode()))


def test_lease_and_spend_index_upgrade_accepts_only_reviewed_indexes() -> None:
    baseline, target = lease_and_spend_index_sources()
    assert additive_manager_schema_upgrade(baseline, target)
    assert not additive_manager_schema_upgrade(target, baseline)
    assert not additive_manager_schema_upgrade(baseline, (*target, ("bad.py", b'SQL="DROP TABLE old"')))
    assert not additive_manager_schema_upgrade(baseline, (*target, (
        "extra.py", b'SQL="CREATE INDEX IF NOT EXISTS account_pool_unreviewed ON account_pool_leases (account_id)"',
    )))
    assert not additive_manager_schema_upgrade(baseline, (target[0], target[-1]))
    assert not additive_manager_schema_upgrade(baseline, (("schema.prisma", b"changed"), *target[1:]))


@pytest.mark.parametrize("original,replacement", (
    ("(expires_at)", "(account_id)"),
    ("payload->>'environment_id'", "payload->>'card_id'"),
    ("'model_request'", "'quota'"),
    ("IS NOT NULL", "IS NULL"),
    ("CREATE INDEX", "CREATE UNIQUE INDEX"),
    ("ON account_pool_error_log", "ON account_pool_card_keys"),
    ("account_pool_leases_expires_idx", "account_pool_other_idx"),
))
def test_lease_and_spend_index_upgrade_rejects_unreviewed_changes(original: str, replacement: str) -> None:
    baseline, target = lease_and_spend_index_sources()
    name, source = target[-1]
    assert original.encode() in source
    assert not additive_manager_schema_upgrade(baseline, (*baseline, (
        name, source.replace(original.encode(), replacement.encode()),
    )))


def test_email_rebinding_upgrade_accepts_only_the_exact_additive_table() -> None:
    root = Path(__file__).resolve().parents[1] / "account_pool"
    repository = root / "email_rebinding" / "repository.py"
    baseline = tuple(
        (path.relative_to(root).as_posix(), path.read_bytes())
        for path in root.rglob("*.py") if path != repository
    ) + (("schema.prisma", b"model A { id String @id }"),)
    source = ("email_rebinding/repository.py", repository.read_bytes())
    target = (*baseline, source)
    assert additive_manager_schema_upgrade(baseline, target)
    assert not additive_manager_schema_upgrade(target, baseline)
    assert not additive_manager_schema_upgrade(baseline, (*target, ("bad.py", b'SQL="DROP TABLE old"')))
    assert not additive_manager_schema_upgrade(baseline, (*target, (
        "extra.py", b'SQL="CREATE TABLE IF NOT EXISTS account_pool_unreviewed (id uuid)"',
    )))
    assert not additive_manager_schema_upgrade(baseline, tuple(
        (name, b"model B { id String @id }" if name == "schema.prisma" else content)
        for name, content in target
    ))


@pytest.mark.parametrize("original,replacement", (
    ("id integer PRIMARY KEY", "id text PRIMARY KEY"),
    ("CHECK(id=1)", "CHECK(id=2)"),
    ("CHECK(id=1)", ""),
    ("payload jsonb", "payload text"),
    ("payload jsonb NOT NULL", "payload jsonb"),
    ("payload jsonb NOT NULL", "payload jsonb NOT NULL, extra text"),
))
def test_email_rebinding_upgrade_rejects_unreviewed_schema_changes(original: str, replacement: str) -> None:
    root = Path(__file__).resolve().parents[1] / "account_pool"
    source = (root / "email_rebinding" / "repository.py").read_bytes()
    baseline = (("schema.prisma", b"model A { id String @id }"),)
    assert original.encode() in source
    target = (*baseline, ("email_rebinding/repository.py", source.replace(original.encode(), replacement.encode())))
    assert not additive_manager_schema_upgrade(baseline, target)


def test_proxy_catalog_upgrade_allows_only_reviewed_additive_schema() -> None:
    root: Final = Path(__file__).resolve().parents[1] / "account_pool"
    baseline: Final = tuple((str(path.relative_to(root)), path.read_bytes()) for path in root.rglob("*.py")
                           if path.name != "proxy_catalog_repository.py") + (("schema.prisma", b"model A { id String @id }"),)
    catalog: Final = ("proxy_catalog_repository.py", (root / "proxy_catalog_repository.py").read_bytes())
    target: Final = (*baseline, catalog)
    assert additive_manager_schema_upgrade(baseline, target)
    assert not additive_manager_schema_upgrade(target, baseline)
    assert not additive_manager_schema_upgrade(baseline, (*target, ("bad.py", b'SQL="ALTER TABLE old DROP COLUMN id"')))
    assert not additive_manager_schema_upgrade(baseline, (*baseline, (catalog[0], catalog[1].replace(b"enabled boolean", b"enabled text"))))


def test_quota_reset_upgrade_allows_only_exact_additive_table_and_index() -> None:
    root = Path(__file__).resolve().parents[1] / "account_pool"
    baseline = tuple((str(path.relative_to(root)), path.read_bytes()) for path in root.rglob("*.py")
                     if path.name != "quota_reset_repository.py") + (("schema.prisma", b"model A { id String @id }"),)
    source = (root / "quota_reset_repository.py").read_bytes()
    target = (*baseline, ("quota_reset_repository.py", source))
    assert additive_manager_schema_upgrade(baseline, target)
    assert not additive_manager_schema_upgrade(target, baseline)
    assert not additive_manager_schema_upgrade(baseline, (*baseline, ("quota_reset_repository.py", source.replace(b"request_id uuid", b"request_id text"))))
    assert not additive_manager_schema_upgrade(baseline, (*target, ("bad.py", b'SQL="DROP TABLE account_pool_environments"')))


def test_quota_verification_schema_is_additive_without_relaxing_existing_tables() -> None:
    from account_pool.release_compatibility import QUOTA_RESET_SCHEMA_ADDITIONS, QUOTA_VERIFICATION_SCHEMA_ADDITIONS

    old = (("reset.py", repr(tuple(item.decode() for item in QUOTA_RESET_SCHEMA_ADDITIONS)).encode()),)
    new = (*old, ("verification.py", repr(tuple(item.decode() for item in QUOTA_VERIFICATION_SCHEMA_ADDITIONS)).encode()))
    assert additive_manager_schema_upgrade(old, new)
    assert not additive_manager_schema_upgrade(new, old)
    assert not additive_manager_schema_upgrade(old, (*old, ("verification.py", new[1][1].replace(b"jsonb", b"text"))))


def test_api_call_evidence_column_is_exact_additive_upgrade() -> None:
    from account_pool.release_compatibility import QUOTA_CALL_SCHEMA_ADDITIONS, QUOTA_VERIFICATION_SCHEMA_ADDITIONS

    old = (("verification.py", repr(tuple(item.decode() for item in QUOTA_VERIFICATION_SCHEMA_ADDITIONS)).encode()),)
    column = ("call.py", repr(QUOTA_CALL_SCHEMA_ADDITIONS[0].decode()).encode())
    assert additive_manager_schema_upgrade(old, (*old, column))
    assert not additive_manager_schema_upgrade((*old, column), old)
    assert not additive_manager_schema_upgrade(old, (*old, (column[0], column[1].replace(b"jsonb", b"text"))))


@pytest.mark.parametrize("change,allowed", (("isp", True), ("prisma", False), ("extra", False), ("modified", False)))
def test_additive_upgrade_runtime_inspects_both_images(tmp_path: Path, change: str, allowed: bool) -> None:
    from account_pool.proxy_catalog_repository import _SCHEMA

    settings: Final = ReleaseSettings(token="t" * 32, root=tmp_path, deployment=tmp_path.parent / "deploy")
    current: Final = DockerReleaseRuntime(settings, Commands()).current()
    target: Final = image_pair(tuple(
        image.model_copy(update={"image_id": "sha256:" + ("c" if image.service == "litellm" else "d") * 64})
        for image in current.images
    ))
    old_schema: Final = tuple(
        statement for statement in _SCHEMA if "subscription" not in statement and "front_bindings" not in statement
    )
    new_schema: Final = (
        (*_SCHEMA, "CREATE TABLE account_pool_unreviewed (id uuid)") if change == "extra"
        else tuple(statement.replace("enabled boolean", "enabled text") for statement in _SCHEMA)
        if change == "modified" else _SCHEMA
    )
    archives: Final = {
        current.images[0].image_id: {"schema.prisma": b"model A { id String @id }"},
        current.images[1].image_id: {"account_pool/catalog.py": f"SQL = {old_schema!r}".encode()},
        target.images[0].image_id: {
            "schema.prisma": b"model B { id String @id }" if change == "prisma" else b"model A { id String @id }",
        },
        target.images[1].image_id: {"account_pool/catalog.py": f"SQL = {new_schema!r}".encode()},
    }
    containers: Final[dict[str, str]] = {}

    def command(*args: str, timeout: int = 120) -> bytes:
        if args[0] == "create":
            assert args[3:7] == ("--network", "none", "--entrypoint", "/bin/true")
            containers[args[2]] = args[-1]
            return b""
        if args[0] == "rm":
            del containers[args[-1]]
            return b""
        assert args[0] == "cp"
        name, _, path = args[1].partition(":")
        assert path in ("/app/account_pool", "/app/schema.prisma")
        output: Final = io.BytesIO()
        with tarfile.open(fileobj=output, mode="w") as archive:
            for filename, body in archives[containers[name]].items():
                member: Final = tarfile.TarInfo(filename)
                member.size = len(body)
                archive.addfile(member, io.BytesIO(body))
        return output.getvalue()

    runtime: Final = DockerReleaseRuntime(settings, command)
    assert runtime.is_additive_manager_schema_upgrade(current, target) is allowed
    assert not containers


def test_isp_probe_upgrade_allows_only_the_exact_additive_table() -> None:
    from account_pool.proxy_catalog_repository import _SCHEMA

    probe: Final = next(statement for statement in _SCHEMA if "account_pool_isp_probe_results" in statement)
    catalog: Final = tuple(statement for statement in _SCHEMA if statement != probe)
    baseline: Final = (("schema.prisma", b"model A { id String @id }"),
                       ("catalog.py", f"SQL = {catalog!r}".encode()))
    target: Final = (*baseline, ("probe.py", f"SQL = {probe!r}".encode()))
    assert additive_manager_schema_upgrade(baseline, target)
    assert not additive_manager_schema_upgrade(target, baseline)
    assert not additive_manager_schema_upgrade(baseline, (*baseline, (
        "probe.py", f"SQL = {probe.replace('exit_ip inet', 'exit_ip text')!r}".encode(),
    )))
    assert not additive_manager_schema_upgrade(baseline, (*target, (
        "unreviewed.py", b'SQL = "CREATE TABLE IF NOT EXISTS account_pool_unreviewed (id uuid PRIMARY KEY)"',
    )))


def test_isp_subscription_probe_upgrade_from_existing_v17_catalog() -> None:
    from account_pool.proxy_catalog_repository import _SCHEMA

    probe: Final = next(statement for statement in _SCHEMA if "account_pool_isp_subscription_probe_results" in statement)
    catalog: Final = tuple(statement for statement in _SCHEMA if statement != probe)
    baseline: Final = (("schema.prisma", b"model A { id String @id }"),
                       ("catalog.py", f"SQL = {catalog!r}".encode()))
    target: Final = (*baseline, ("probe.py", f"SQL = {probe!r}".encode()))
    assert additive_manager_schema_upgrade(baseline, target)
    assert not additive_manager_schema_upgrade(target, baseline)
    assert not additive_manager_schema_upgrade(baseline, (*target, (
        "unreviewed.py", b'SQL = "CREATE TABLE IF NOT EXISTS account_pool_unreviewed (id uuid PRIMARY KEY)"',
    )))
    assert not additive_manager_schema_upgrade(baseline, (baseline[0], target[-1]))


@pytest.mark.parametrize("original,replacement", (
    ("INCLUDING CONSTRAINTS", ""),
    ("ON DELETE CASCADE", "ON DELETE RESTRICT"),
    ("account_pool_isp_subscription_nodes", "account_pool_isp_profiles"),
    ("PRIMARY KEY (profile_id)", "PRIMARY KEY (profile_id), extra text"),
))
def test_isp_subscription_probe_upgrade_rejects_unreviewed_table_changes(original: str, replacement: str) -> None:
    from account_pool.proxy_catalog_repository import _SCHEMA

    probe: Final = next(statement for statement in _SCHEMA if "account_pool_isp_subscription_probe_results" in statement)
    catalog: Final = tuple(statement for statement in _SCHEMA if statement != probe)
    baseline: Final = (("schema.prisma", b"model A { id String @id }"),
                       ("catalog.py", f"SQL = {catalog!r}".encode()))
    target: Final = (*baseline, ("probe.py", f"SQL = {probe.replace(original, replacement)!r}".encode()))
    assert not additive_manager_schema_upgrade(baseline, target)


PRODUCT_REPOSITORY = "ghcr.io/vvv-345/litellm-cliproxyapi"


class ProductCommands:
    def __init__(self, broken: str = "", problem: str = "") -> None:
        self.calls = []
        self.broken = broken
        self.problem = problem

    def __call__(self, *args: str, timeout: int = 120) -> bytes:
        from account_pool.release_store import ReleaseError

        self.calls.append((args, timeout))
        if args == ("info", "--format", "{{.OSType}}/{{.Architecture}}"):
            return b"linux/x86_64\n"
        if args[:2] == ("image", "pull"):
            assert timeout == 1800
            if self.broken and self.broken in args[2] and self.problem == "missing":
                raise ReleaseError("manifest unknown: password=secret-value")
            return b"downloaded"
        if args[:2] == ("image", "inspect"):
            component = (
                {"1": "litellm", "2": "manager", "3": "browser-worker", "4": "cliproxyapi"}[args[2][-1]]
                if "@" in args[2]
                else next(
                    name
                    for name in ("browser-worker", "cliproxyapi", "manager", "litellm")
                    if args[2].startswith(PRODUCT_REPOSITORY + ":" + name + "-")
                )
            )
            char = {"litellm": "1", "manager": "2", "browser-worker": "3", "cliproxyapi": "4"}[component]
            labels = {"org.opencontainers.image.revision": "a" * 40, "ai.zlia.component": component}
            if component == "manager":
                labels.update({"ai.zlia.cliproxy-source-revision": "b" * 40,
                               "ai.zlia.cliproxy-patch-sha256": "c" * 64})
                if self.problem == "expected-source":
                    labels["ai.zlia.cliproxy-source-revision"] = "d" * 40
                if self.problem == "expected-patch":
                    labels["ai.zlia.cliproxy-patch-sha256"] = "e" * 64
                if self.problem == "expected-missing":
                    del labels["ai.zlia.cliproxy-source-revision"]
            if component == "cliproxyapi":
                labels.update(
                    {
                        "ai.zlia.source-revision": "b" * 40,
                        "ai.zlia.patch-sha256": "c" * 64,
                        "ai.zlia.managed-identity-version": "1",
                    }
                )
            if component == self.broken and self.problem == "component":
                labels["ai.zlia.component"] = "manager"
            if component == self.broken and self.problem == "revision":
                labels["org.opencontainers.image.revision"] = "b" * 40
            if component == self.broken and self.problem == "identity":
                labels["ai.zlia.managed-identity-version"] = "2"
            return json.dumps(
                [
                    {
                        "Id": "sha256:"
                        + ("9" if component == self.broken and self.problem == "image-id" else char) * 64,
                        "Size": 100,
                        "Os": "linux",
                        "Architecture": "arm64" if self.problem == "platform" else "amd64",
                        "RepoTags": [args[2]],
                        "RepoDigests": []
                        if self.problem == "digest"
                        else [PRODUCT_REPOSITORY + "@sha256:" + char * 64],
                        "Config": {"Labels": labels},
                    }
                ]
            ).encode()
        raise AssertionError(args)


def product_runtime(tmp_path: Path, command: ProductCommands) -> DockerReleaseRuntime:
    return DockerReleaseRuntime(
        ReleaseSettings(token="t" * 32, root=tmp_path, deployment=tmp_path.parent / "deploy", reserve_bytes=0), command
    )


@pytest.mark.parametrize("key", ["e" * 64, "f" * 64, "", "invalid"])
def test_product_accepts_independent_cpa_only_with_matching_manager_build_key(tmp_path: Path, key: str) -> None:
    from account_pool.release_store import ReleaseError

    class IndependentCommands(ProductCommands):
        def __call__(self, *args: str, timeout: int = 120) -> bytes:
            raw = super().__call__(*args, timeout=timeout)
            if args[:2] != ("image", "inspect"):
                return raw
            images = json.loads(raw)
            labels = images[0]["Config"]["Labels"]
            if labels["ai.zlia.component"] == "manager":
                labels["ai.zlia.cliproxy-build-key"] = key
            if labels["ai.zlia.component"] == "cliproxyapi":
                labels["org.opencontainers.image.revision"] = "b" * 40
                labels["ai.zlia.build-key"] = "e" * 64
            return json.dumps(images).encode()

    runtime = product_runtime(tmp_path, IndependentCommands())
    if key == "e" * 64:
        assert runtime.pull("a" * 40).commit == "a" * 40
        assert runtime._product_preflight[2] == PRODUCT_REPOSITORY + "@sha256:" + "4" * 64
    else:
        with pytest.raises(ReleaseError):
            runtime.pull("a" * 40)


def test_native_rollout_stops_at_failed_card_keeps_old_managers_out_and_resumes(tmp_path: Path) -> None:
    from uuid import UUID

    from account_pool.release_store import ReleaseError
    from account_pool.runtime_rollout_repository import CHECKPOINT, RuntimeCheckpoint

    cards = (UUID(int=1), UUID(int=2), UUID(int=3))

    class Commands(ProductCommands):
        def __init__(self):
            super().__init__()
            self.fail = True
            self.completed = ()
            self.switches = ()

        def __call__(self, *args, timeout=120):
            if args[0] == "ps":
                return ("c" * 64).encode()
            if args[0] != "exec":
                return super().__call__(*args, timeout=timeout)
            assert args[args.index("--image") + 1] == PRODUCT_REPOSITORY + "@sha256:" + "4" * 64
            if args[-1] == "--list":
                return json.dumps([str(card) for card in cards]).encode()
            card = UUID(args[-1])
            if "--status" in args:
                return CHECKPOINT.dump_json(RuntimeCheckpoint(card, "a" * 40,
                    PRODUCT_REPOSITORY + "@sha256:" + "4" * 64, phase="failed", failed_phase="switching"))
            if self.fail and card == cards[1]:
                raise ReleaseError("password=must-not-be-exposed")
            if card not in self.completed:
                self.completed += (card,)
                self.switches += (card,)
            return CHECKPOINT.dump_json(RuntimeCheckpoint(card, "a" * 40,
                PRODUCT_REPOSITORY + "@sha256:" + "4" * 64,
                phase="verified", image_verified=True, credential_state="preserved"))

    class RunningRuntime(DockerReleaseRuntime):
        selected = None

        def current(self):
            assert self.selected is not None
            return self.selected

    command = Commands()
    runtime = RunningRuntime(ReleaseSettings(token="t" * 32, root=tmp_path,
        deployment=tmp_path.parent / "deploy", reserve_bytes=0), command)
    selected = runtime.pull("a" * 10)
    runtime.selected = selected
    configuration = runtime.product_configuration(selected, b'{"services":{"litellm":{},"account-pool":{}}}')
    phases = []
    with pytest.raises(ReleaseError, match="switching") as error:
        runtime.rollout_cards(selected, configuration, phases.append)
    assert "password" not in str(error.value)
    assert command.switches == (cards[0],)
    marker = tmp_path / "card-rollout-active.json"
    assert marker.is_file()
    runtime.preflight_apply(selected)
    other = selected.model_copy(update={"commit": "b" * 40})
    with pytest.raises(ReleaseError, match="Manager"):
        runtime.preflight_apply(other)
    with pytest.raises(ReleaseError, match="Manager"):
        runtime.apply(other, configuration)
    with pytest.raises(ReleaseError, match="未完成"):
        runtime.rollout_cards(selected, configuration, phases.append, card_ids=(cards[2],))
    command.fail = False
    runtime.rollout_cards(selected, configuration, phases.append)
    assert command.switches == cards
    assert not marker.exists()
    reports = json.loads((tmp_path / f"card-rollout-{selected.id}.json").read_bytes())
    assert {item["environment_id"] for item in reports} == {str(card) for card in cards}
    assert all(item["image_verified"] and item["model_inference"] == "not_run" for item in reports)


def test_rollout_cards_clears_deleted_interrupted_card_marker(tmp_path: Path) -> None:
    from uuid import UUID

    from account_pool.runtime_rollout_repository import CHECKPOINT, RuntimeCheckpoint

    remaining = (UUID(int=2), UUID(int=3))
    deleted = UUID(int=99)

    class Commands(ProductCommands):
        def __init__(self):
            super().__init__()
            self.switches = ()

        def __call__(self, *args, timeout=120):
            if args[0] == "ps":
                return ("c" * 64).encode()
            if args[0] != "exec":
                return super().__call__(*args, timeout=timeout)
            if args[-1] == "--list":
                return json.dumps([str(card) for card in remaining]).encode()
            card = UUID(args[-1])
            self.switches += (card,)
            return CHECKPOINT.dump_json(
                RuntimeCheckpoint(
                    card,
                    "a" * 40,
                    PRODUCT_REPOSITORY + "@sha256:" + "4" * 64,
                    phase="verified",
                    image_verified=True,
                    credential_state="preserved",
                )
            )

    class RunningRuntime(DockerReleaseRuntime):
        selected = None

        def current(self):
            assert self.selected is not None
            return self.selected

    command = Commands()
    runtime = RunningRuntime(
        ReleaseSettings(token="t" * 32, root=tmp_path, deployment=tmp_path.parent / "deploy", reserve_bytes=0),
        command,
    )
    selected = runtime.pull("a" * 10)
    runtime.selected = selected
    configuration = runtime.product_configuration(selected, b'{"services":{"litellm":{},"account-pool":{}}}')
    marker = tmp_path / "card-rollout-active.json"
    marker.write_text(
        json.dumps(
            {
                "release_id": selected.commit,
                "target_image": PRODUCT_REPOSITORY + "@sha256:" + "4" * 64,
                "environment_id": str(deleted),
            }
        ),
        encoding="utf-8",
    )
    phases = []
    runtime.rollout_cards(selected, configuration, phases.append, card_ids=(remaining[0],))
    assert command.switches == (remaining[0],)
    assert not marker.exists()


@pytest.mark.parametrize("worker", ("", "ghcr.io/vvv-345/account-pool-browser-worker:old"))
def test_unified_release_pulls_all_components_and_pins_only_enabled_worker(tmp_path: Path, worker: str) -> None:
    command = ProductCommands()
    runtime = product_runtime(tmp_path, command)
    pair = runtime.pull("a" * 10)
    assert pair.commit == "a" * 40
    assert {image.repository for image in pair.images} == {PRODUCT_REPOSITORY}
    assert len(pair.images) == 2
    assert set(pair.model_dump()) == {"id", "commit", "images"}
    configuration = json.dumps(
        {
            "services": {
                "litellm": {},
                "account-pool": {
                    "environment": {
                        "ACCOUNT_POOL_OAUTH_BROWSER_IMAGE": worker,
                        "ACCOUNT_POOL_MANAGER_TOKEN": "keep-secret",
                    }
                },
            }
        }
    ).encode()
    resolved = json.loads(runtime.product_configuration(pair, configuration))
    environment = resolved["services"]["account-pool"]["environment"]
    assert environment["ACCOUNT_POOL_CLI_PROXY_IMAGE"] == PRODUCT_REPOSITORY + "@sha256:" + "4" * 64
    assert environment["ACCOUNT_POOL_OAUTH_BROWSER_IMAGE"] == (
        PRODUCT_REPOSITORY + "@sha256:" + "3" * 64 if worker else ""
    )
    assert environment["ACCOUNT_POOL_MANAGER_TOKEN"] == "keep-secret"
    pulls = [args[2] for args, _ in command.calls if args[:2] == ("image", "pull")]
    assert pulls == [
        PRODUCT_REPOSITORY + ":" + component + "-" + "a" * 10
        for component in ("litellm", "manager", "browser-worker", "cliproxyapi")
    ]
    assert not any(args[0] in ("compose", "create", "restart") for args, _ in command.calls)


@pytest.mark.parametrize(
    "component,problem",
    (
        ("browser-worker", "missing"),
        ("browser-worker", "component"),
        ("cliproxyapi", "revision"),
        ("cliproxyapi", "identity"),
        ("litellm", "platform"),
        ("litellm", "digest"),
    ),
)
def test_unified_release_rejects_incomplete_or_wrong_companion_before_apply(tmp_path, component, problem):
    from account_pool.release_store import ReleaseError

    command = ProductCommands(component, problem)
    runtime = product_runtime(tmp_path, command)
    with pytest.raises(ReleaseError) as error:
        runtime.pull("a" * 10)
    assert "secret-value" not in str(error.value)
    assert not any(args[0] == "compose" for args, _ in command.calls)


@pytest.mark.parametrize("component", ("manager", "browser-worker", "cliproxyapi"))
def test_unified_image_cannot_impersonate_litellm(tmp_path: Path, component: str) -> None:
    from account_pool.release_store import ReleaseError

    runtime = product_runtime(tmp_path, ProductCommands())
    with pytest.raises(ReleaseError, match="component"):
        runtime.inspect_image(PRODUCT_REPOSITORY + ":" + component + "-" + "a" * 10, "litellm")


@pytest.mark.parametrize(
    "stderr,category",
    (
        (b"unauthorized token=secret-value", "auth"),
        (b"dial tcp: i/o timeout secret-value", "network"),
        (b"manifest unknown secret-value", "missing"),
        (b"no matching manifest for linux/arm64 secret-value", "platform"),
        (b"no space left on device secret-value", "disk"),
    ),
)
def test_docker_failure_reports_safe_phase_component_category(tmp_path, monkeypatch, caplog, stderr, category):
    import subprocess

    from account_pool.release_store import ReleaseError

    def failed(*args, **kwargs):
        return subprocess.CompletedProcess(args[0], 1, stdout=b"", stderr=stderr)

    monkeypatch.setattr(subprocess, "run", failed)
    runtime = DockerReleaseRuntime(
        ReleaseSettings(token="t" * 32, root=tmp_path, deployment=tmp_path.parent / "deploy")
    )
    with pytest.raises(ReleaseError) as error:
        runtime.run("image", "pull", PRODUCT_REPOSITORY + ":browser-worker-" + "a" * 10, timeout=1800)
    assert "phase=pull" in str(error.value)
    assert "component=browser-worker" in str(error.value)
    assert "category=" + category in str(error.value)
    assert "secret-value" not in str(error.value) + caplog.text


def test_unified_service_target_uses_validated_companion_configuration(tmp_path: Path) -> None:
    from account_pool.release_models import ReleaseAction, ReleaseImage, ReleaseJob
    from account_pool.release_service import ReleaseService
    from account_pool.release_store import ReleaseStore

    class ConfigurationCommands(ProductCommands):
        def __call__(self, *args, timeout=120):
            if args[0] == "compose":
                return b'{"services":{"litellm":{},"account-pool":{"environment":{"ACCOUNT_POOL_OAUTH_BROWSER_IMAGE":""}}}}'
            return super().__call__(*args, timeout=timeout)

    runtime = product_runtime(tmp_path, ConfigurationCommands())
    service = ReleaseService(ReleaseStore(tmp_path), runtime, reserve_bytes=0)
    job = ReleaseJob(
        id="target-test",
        action=ReleaseAction(action="deploy", tag="a" * 10, revision=0),
        status="running",
        phase="pending",
        created_at=0,
        updated_at=0,
    )
    target, configuration = service._target(
        job,
        image_pair(
            tuple(
                ReleaseImage(service=name, image_id="sha256:" + char * 64, repository=name, revision="b" * 40, size=0)
                for name, char in (("litellm", "5"), ("account-pool", "6"))
            )
        ),
    )
    assert target.commit == "a" * 40
    assert (
        json.loads(configuration)["services"]["account-pool"]["environment"]["ACCOUNT_POOL_CLI_PROXY_IMAGE"]
        == PRODUCT_REPOSITORY + "@sha256:" + "4" * 64
    )


@pytest.mark.parametrize("failure", ("unauthorized secret-value", "dial tcp timeout secret-value"))
def test_unified_pull_does_not_fallback_on_auth_or_network_failure(tmp_path, failure):
    from account_pool.release_store import ReleaseError

    calls = []

    def command(*args, timeout=120):
        calls.append(args)
        raise ReleaseError(failure)

    runtime = product_runtime(tmp_path, command)
    with pytest.raises(ReleaseError):
        runtime.pull("a" * 10)
    assert calls == [("image", "pull", PRODUCT_REPOSITORY + ":litellm-" + "a" * 10)]


def test_unified_preflight_failure_discards_previous_companion_pins(tmp_path):
    from account_pool.release_store import ReleaseError

    command = ProductCommands()
    runtime = product_runtime(tmp_path, command)
    pair = runtime.pull("a" * 10)
    command.broken, command.problem = "browser-worker", "missing"
    with pytest.raises(ReleaseError):
        runtime.pull("a" * 10)
    with pytest.raises(ReleaseError, match="预检"):
        runtime.product_configuration(pair, b'{"services":{"litellm":{},"account-pool":{}}}')


def test_unified_discovery_uses_component_filters_without_reclassifying_companions(tmp_path):
    ids = {"litellm": "1", "manager": "2"}

    def command(*args, timeout=120):
        if args[:2] == ("image", "ls"):
            if args[2] != PRODUCT_REPOSITORY:
                return b""
            component = args[4].removeprefix("label=ai.zlia.component=")
            return ("sha256:" + ids[component] * 64).encode()
        component = "litellm" if args[2][-1] == "1" else "manager"
        return ProductCommands()("image", "inspect", PRODUCT_REPOSITORY + ":" + component + "-" + "a" * 10)

    result = product_runtime(tmp_path, command).discover()
    assert len(result) == 1
    assert {image.repository for image in result[0].images} == {PRODUCT_REPOSITORY}
    assert {image.service for image in result[0].images} == {"litellm", "account-pool"}


@pytest.mark.parametrize("matching", (True, False))
def test_unified_pinned_candidate_checks_digest_identity_with_service_order_independent(tmp_path, matching):
    from account_pool.release_models import ReleaseCandidate, RemoteReleaseImage
    from account_pool.release_store import ReleaseError

    command = ProductCommands("litellm", "" if matching else "image-id")
    runtime = product_runtime(tmp_path, command)
    candidate = ReleaseCandidate(
        commit="a" * 40,
        images=(
            RemoteReleaseImage(service="account-pool", digest="sha256:" + "2" * 64, image_id="sha256:" + "2" * 64),
            RemoteReleaseImage(service="litellm", digest="sha256:" + "1" * 64, image_id="sha256:" + "1" * 64),
        ),
    )
    if matching:
        result = runtime.pull_candidate(candidate)
        assert result.commit == candidate.commit
        assert {image.repository for image in result.images} == {PRODUCT_REPOSITORY}
    else:
        with pytest.raises(ReleaseError, match="identity"):
            runtime.pull_candidate(candidate)
    assert not any(args[0] == "compose" for args, _ in command.calls)


def test_product_pair_cannot_mix_new_and_legacy_package(tmp_path):
    from account_pool.release_store import ReleaseError

    pair = product_runtime(tmp_path, ProductCommands()).pull("a" * 10)
    legacy_manager = pair.images[1].model_copy(update={"repository": "ghcr.io/vvv-345/account-pool-manager"})
    with pytest.raises(ReleaseError, match="配套"):
        image_pair((pair.images[0], legacy_manager))


def test_product_validation_failure_is_not_a_retryable_download(tmp_path):
    from account_pool.release_store import ReleaseDownloadError, ReleaseError

    with pytest.raises(ReleaseError) as error:
        product_runtime(tmp_path, ProductCommands("browser-worker", "component")).pull("a" * 10)
    assert not isinstance(error.value, ReleaseDownloadError)


def test_unified_archive_without_registry_references_retains_component_identity(tmp_path):
    def command(*args, timeout=120):
        assert args[:2] == ("image", "inspect")
        return json.dumps([{"Id": "sha256:" + "1" * 64, "Config": {"Labels": {
            "org.opencontainers.image.revision": "a" * 40, "ai.zlia.component": "litellm",
        }}}]).encode()

    image = product_runtime(tmp_path, command).inspect_image("sha256:" + "1" * 64, "litellm")
    assert image.repository == PRODUCT_REPOSITORY


@pytest.mark.parametrize("source", (
    b"async def lifespan(app):\n await _align_cliproxy_images(channel, records)\n yield\n",
    b"async def lifespan(app):\n await channel.align_runtime_image(record)\n yield\n",
    b"", b"not valid python !",
))
def test_apply_blocks_unsafe_or_unreadable_manager_startup_even_when_checks_disabled(tmp_path, source):
    from account_pool.release_store import ReleaseError

    class StartupCommands(Commands):
        def __call__(self, *args, timeout=120):
            if args[0] == "cp":
                data = io.BytesIO()
                with tarfile.open(fileobj=data, mode="w") as archive:
                    member = tarfile.TarInfo("app.py")
                    member.size = len(source)
                    archive.addfile(member, io.BytesIO(source))
                return data.getvalue()
            return super().__call__(*args, timeout=timeout)

    command = StartupCommands()
    runtime = DockerReleaseRuntime(ReleaseSettings(token="t" * 32, root=tmp_path,
        deployment=tmp_path.parent / "deploy", skip_compatibility_checks=True), command)
    with pytest.raises(ReleaseError, match="启动"):
        runtime.apply(runtime.current(), b'{"services":{"litellm":{},"account-pool":{}}}')
    assert not any(call[0] == "compose" or call[:2] == ("image", "tag") for call in command.calls)


@pytest.mark.parametrize("problem", ("expected-source", "expected-patch", "expected-missing"))
def test_product_companion_provenance_must_match_selected_manager_pins(tmp_path, problem):
    from account_pool.release_store import ReleaseError

    command = ProductCommands("manager", problem)
    with pytest.raises(ReleaseError, match="provenance"):
        product_runtime(tmp_path, command).pull("a" * 10)
    assert not any(args[0] == "compose" for args, _ in command.calls)


def test_native_rollout_updates_only_selected_card(tmp_path):
    from uuid import UUID

    from account_pool.runtime_rollout_repository import CHECKPOINT, RuntimeCheckpoint
    cards = (UUID(int=1), UUID(int=2))
    executed = []
    class Commands(ProductCommands):
        def __call__(self, *args, timeout=120):
            if args[0] == "ps":
                return ("c" * 64).encode()
            if args[0] != "exec":
                return super().__call__(*args, timeout=timeout)
            if args[-1] == "--list":
                return json.dumps([str(card) for card in cards]).encode()
            assert args[-2] == "--card"
            card = UUID(args[-1])
            executed.append(card)
            return CHECKPOINT.dump_json(RuntimeCheckpoint(card, "a" * 40,
                PRODUCT_REPOSITORY + "@sha256:" + "4" * 64,
                phase="verified", image_verified=True, credential_state="preserved"))
    class RunningRuntime(DockerReleaseRuntime):
        def current(self):
            return self.selected
    runtime = RunningRuntime(ReleaseSettings(token="t" * 32, root=tmp_path,
        deployment=tmp_path.parent / "deploy", reserve_bytes=0), Commands())
    runtime.selected = runtime.pull("a" * 40)
    configuration = runtime.product_configuration(runtime.selected, b'{"services":{"litellm":{},"account-pool":{}}}')
    runtime.rollout_cards(runtime.selected, configuration, lambda _: None, card_ids=(cards[1],))
    assert executed == [cards[1]]


def test_glm_reset_claim_is_an_exact_additive_upgrade_without_dropping_protection() -> None:
    from account_pool.release_compatibility import GLM_RESET_CLAIM_SCHEMA_ADDITIONS

    before = (("schema.prisma", b"model A { id String @id }"),)
    added = ("glm.py", repr(GLM_RESET_CLAIM_SCHEMA_ADDITIONS[0].decode()).encode())
    after = (*before, added)
    assert additive_manager_schema_upgrade(before, after)
    assert not additive_manager_schema_upgrade(after, before)
    assert not additive_manager_schema_upgrade(before, (*before, (added[0], added[1].replace(b"credit_id text", b"credit_id uuid"))))
    assert not additive_manager_schema_upgrade(before, (*after, ("bad.py", b'SQL="DROP TABLE account_pool_quota_reset_claims"')))


def test_reviewed_enabled_defaults_allow_upgrade_with_or_without_glm_claim_table() -> None:
    from account_pool.release_compatibility import GLM_RESET_CLAIM_SCHEMA_ADDITIONS

    settings = b'''SQL = "CREATE TABLE IF NOT EXISTS account_pool_settings (payload jsonb NOT NULL)"
class QuotaSettingsValues(BaseModel):
    quota_switch_project: bool = False
    quota_switch_preview_model: bool = False
class AccountPoolSettings(BaseModel):
    quota_switch_project: bool = False
    quota_switch_preview_model: bool = False
'''
    policies = b'''SQL = "CREATE TABLE IF NOT EXISTS account_pool_policies (payload jsonb NOT NULL)"
class RoutingPolicy(BaseModel):
    fallback_enabled: bool = False
    session_affinity: bool = False
    custom_enabled: bool = False
'''
    before = (("schema.prisma", b"model A { id String @id }"),
              ("account_pool/settings.py", settings), ("account_pool/policies.py", policies))
    defaults = (before[0], (before[1][0], settings.replace(b"= False", b"= True")),
                (before[2][0], policies.replace(b"fallback_enabled: bool = False", b"fallback_enabled: bool = True").replace(b"session_affinity: bool = False", b"session_affinity: bool = True")))
    added = ("glm.py", repr(GLM_RESET_CLAIM_SCHEMA_ADDITIONS[0].decode()).encode())
    assert additive_manager_schema_upgrade(before, defaults)
    assert additive_manager_schema_upgrade(before, (*defaults, added))
    assert not additive_manager_schema_upgrade(defaults, before)
    assert not additive_manager_schema_upgrade((*defaults, added), before)
    assert not additive_manager_schema_upgrade(before, (*defaults, (added[0], added[1].replace(b"credit_id text", b"credit_id uuid"))))
    assert not additive_manager_schema_upgrade(before, (*defaults, added, ("bad.py", b'SQL="DROP TABLE old"')))
    assert not additive_manager_schema_upgrade(before, (defaults[0], defaults[1],
        (defaults[2][0], defaults[2][1].replace(b"custom_enabled: bool = False", b"custom_enabled: bool = True")), added))
    assert not additive_manager_schema_upgrade(before, (defaults[0],
        (defaults[1][0], defaults[1][1].replace(b"quota_switch_project: bool", b"quota_switch_project: int")), defaults[2], added))
    assert not additive_manager_schema_upgrade(before, (defaults[0],
        ("other.py", defaults[1][1]), defaults[2], added))
