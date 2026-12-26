"""本模块通过受限 Docker TCP 代理导出和恢复配套镜像，应用备份时禁止拉取或构建。"""

from __future__ import annotations

import ast
import gzip
import hashlib
import io
import json
import logging
import os
import re
import shutil
import subprocess
import tarfile
from collections.abc import Callable, Mapping
from functools import lru_cache
from pathlib import Path
from threading import Timer
from types import MappingProxyType
from typing import Final, Protocol
from uuid import UUID, uuid4

from pydantic import BaseModel, Field, JsonValue, SecretStr, TypeAdapter, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from account_pool.config import Settings
from account_pool.release_compatibility import (
    FEATURES,
    STARTUP_SOURCES,
    OAuthBrowserSchemaEvidence,
    RollbackEvidence,
    additive_manager_schema_upgrade,
    credential_contract,
    digest_sources,
    forward_compatible_manager_upgrade,
    manager_source_digest,
    oauth_browser_schema_upgrade,
    schema_member_contract,
)
from account_pool.release_models import ReleaseCandidate, ReleaseImage, ReleasePair, RollbackCheck, RuntimeCardsView
from account_pool.release_store import ReleaseDownloadError, ReleaseError, write_private
from account_pool.runtime_rollout_repository import CHECKPOINT, RuntimeCheckpoint

REPOSITORIES: Final = {"litellm": "ghcr.io/vvv-345/litellm", "account-pool": "ghcr.io/vvv-345/account-pool-manager"}
PRODUCT_REPOSITORY: Final = "ghcr.io/vvv-345/litellm-cliproxyapi"
COMPONENTS: Final = {"litellm": "litellm", "account-pool": "manager"}
_PROJECT_COMPONENTS: Final = frozenset(("litellm", "manager", "cliproxyapi", "browser-worker"))
_PROJECT_DIGEST_PREFIXES: Final = (
    PRODUCT_REPOSITORY + "@sha256:",
    *(repository + "@sha256:" for repository in REPOSITORIES.values()),
    "ghcr.io/vvv-345/cliproxyapi@sha256:",
    "ghcr.io/vvv-345/account-pool-browser-worker@sha256:",
    "litellm-backup/litellm@sha256:",
    "litellm-backup/account-pool@sha256:",
)
logger: Final = logging.getLogger(__name__)


def _is_project_dangling_image(image: ImageInspection) -> bool:
    if image.tags and any(tag != "<none>:<none>" for tag in image.tags):
        return False
    digests: Final = tuple(digest for digest in (image.digests or ()) if digest)
    if any(not digest.startswith(_PROJECT_DIGEST_PREFIXES) for digest in digests):
        return False
    labels: Final = image.config.get("Labels")
    component: Final = labels.get("ai.zlia.component") if isinstance(labels, dict) else None
    has_component: Final = isinstance(component, str) and component in _PROJECT_COMPONENTS
    return has_component or bool(digests)


class DockerOperationError(ReleaseError):
    def __init__(self, phase: str, component: str, category: str) -> None:
        self.category: Final = category
        self.component: Final = component
        super().__init__(f"Docker phase={phase} component={component} category={category}，请检查部署管理服务")


class DockerPullError(DockerOperationError, ReleaseDownloadError):
    """仅镜像下载失败保留自动发布的可重试分类。"""


def docker_error(args: tuple[str, ...], detail: str) -> DockerOperationError:
    lowered: Final = detail.lower()
    category: Final = next(
        (
            name
            for name, markers in (
                ("auth", ("unauthorized", "authentication required", "denied", "forbidden", "401", "403")),
                ("platform", ("no matching manifest", "unsupported platform", "exec format")),
                ("disk", ("no space left", "disk quota", "not enough space")),
                ("missing", ("manifest unknown", "no such manifest", "manifest not found")),
                ("network", ("timeout", "timed out", "connection", "dial tcp", "tls", "no such host", "eof")),
            )
            if any(marker in lowered for marker in markers)
        ),
        "unavailable",
    )
    component: Final = next(
        (
            name
            for name in ("browser-worker", "cliproxyapi", "manager", "litellm")
            if any(value.startswith(PRODUCT_REPOSITORY + ":" + name + "-") for value in args)
        ),
        next(
            (
                COMPONENTS[service]
                for service, repository in REPOSITORIES.items()
                if any(value.startswith((repository + ":", repository + "@")) for value in args)
            ),
            "docker",
        ),
    )
    phase: Final = args[1] if len(args) > 1 and args[0] in ("image", "manifest") else args[0] if args else "command"
    error_type: Final = DockerPullError if args[:2] == ("image", "pull") else DockerOperationError
    return error_type(phase, component, category)


def removal_reference_allowed(service: str, reference: str) -> bool:
    repository: Final = REPOSITORIES[service]
    return (
        bool(
            re.fullmatch(
                re.escape(PRODUCT_REPOSITORY + ":" + COMPONENTS[service] + "-") + r"[A-Za-z0-9_.-]+", reference
            )
        )
        or reference.startswith(PRODUCT_REPOSITORY + "@sha256:")
        or reference.startswith(
            (
                repository + ":",
                repository + "@sha256:",
                "litellm-backup/" + service + ":",
                "litellm-backup/" + service + "@sha256:",
            )
        )
    )


class ReleaseSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="ACCOUNT_POOL_RELEASE_", frozen=True)
    root: Path = Path("/var/lib/litellm-releases")
    deployment: Path = Path("/opt/litellm")
    project: str = Field(default="litellm", pattern=r"^[a-z0-9][a-z0-9_-]*$")
    token: SecretStr = Field(min_length=32)
    docker_host: str = "tcp://docker-socket-proxy:2375"
    reserve_bytes: int = Field(default=1024 * 1024 * 1024, ge=0)
    initialize_backups: bool = True
    database_backups: bool = False
    skip_compatibility_checks: bool = False

    @field_validator("root", "deployment")
    @classmethod
    def absolute_directory(cls, value: Path) -> Path:
        if not value.is_absolute() or value.parent == value:
            raise ValueError("must be a dedicated absolute directory")
        return value

    @model_validator(mode="after")
    def separate_directories(self) -> ReleaseSettings:
        if self.root.resolve().is_relative_to(self.deployment.resolve()) or self.deployment.resolve().is_relative_to(
            self.root.resolve()
        ):
            raise ValueError("backup and deployment directories must not overlap")
        return self

    @field_validator("docker_host")
    @classmethod
    def docker_endpoint(cls, value: str) -> str:
        if value.strip() == "tcp://release-docker-socket-proxy:2375":
            return value.strip()
        return Settings.validate_docker_host(value)


class ImageInspection(BaseModel):
    id: str = Field(alias="Id")
    size: int = Field(default=0, alias="Size")
    digests: tuple[str, ...] | None = Field(default=None, alias="RepoDigests")
    tags: tuple[str, ...] | None = Field(default=None, alias="RepoTags")
    config: dict[str, JsonValue] = Field(alias="Config")
    os: str = Field(default="", alias="Os")
    architecture: str = Field(default="", alias="Architecture")


class ContainerInspection(BaseModel):
    name: str = Field(default="", alias="Name")
    image: str = Field(alias="Image")
    config: dict[str, JsonValue] = Field(alias="Config")
    mounts: tuple[MountInspection, ...] = Field(default=(), alias="Mounts")
    host: dict[str, JsonValue] = Field(default_factory=dict, alias="HostConfig")


class MountInspection(BaseModel):
    type: str = Field(alias="Type")
    source: str = Field(default="", alias="Source")
    destination: str = Field(alias="Destination")
    name: str = Field(default="", alias="Name")
    writable: bool = Field(alias="RW")


class PortBinding(BaseModel):
    host_ip: str = Field(alias="HostIp")
    host_port: str = Field(alias="HostPort")


def snapshot_container(service: dict[str, JsonValue], container: ContainerInspection) -> dict[str, JsonValue]:
    if any(mount.type not in ("bind", "volume", "tmpfs") for mount in container.mounts):
        raise ReleaseError("存在无法归档的容器挂载类型")
    ports: Final = TypeAdapter(dict[str, tuple[PortBinding, ...] | None]).validate_python(
        container.host.get("PortBindings") or {}
    )
    return {
        **service,
        "image": container.image,
        "environment": {
            key: value
            for raw in TypeAdapter(tuple[str, ...]).validate_python(container.config.get("Env") or ())
            for key, _, value in (raw.partition("="),)
        },
        "command": container.config.get("Cmd"),
        "entrypoint": container.config.get("Entrypoint"),
        "user": container.config.get("User", ""),
        "working_dir": container.config.get("WorkingDir", ""),
        "read_only": container.host.get("ReadonlyRootfs", False),
        "volumes": [
            {
                "type": mount.type,
                "source": mount.name if mount.type == "volume" else mount.source,
                "target": mount.destination,
                "read_only": not mount.writable,
            }
            for mount in container.mounts
            if mount.type != "tmpfs"
        ],
        "ports": [
            {
                "target": int(port.partition("/")[0]),
                "protocol": port.partition("/")[2],
                "host_ip": binding.host_ip,
                "published": binding.host_port,
            }
            for port, bindings in ports.items()
            for binding in bindings or ()
        ],
    }


class DockerCommand(Protocol):
    def __call__(self, *args: str, timeout: int = 120) -> bytes: ...


def image_pair(images: tuple[ReleaseImage, ReleaseImage]) -> ReleasePair:
    if {image.service for image in images} != set(REPOSITORIES) or images[0].revision != images[1].revision:
        raise ReleaseError("两个服务的 Git commit 不一致，无法作为配套版本")
    if len({image.repository == PRODUCT_REPOSITORY for image in images}) != 1:
        raise ReleaseError("统一包和旧包不能混用为配套版本")
    ordered: Final = sorted(images, key=lambda image: image.service)
    identifier: Final = hashlib.sha256("|".join(image.image_id for image in ordered).encode()).hexdigest()[:24]
    return ReleasePair(id=identifier, commit=images[0].revision, images=images)


class DockerReleaseRuntime:
    def __init__(self, settings: ReleaseSettings, command: DockerCommand | None = None) -> None:
        self.settings: Final = settings
        self.command: Final = command
        self._product_preflight: tuple[str, str, str] | None = None

    def run(self, *args: str, timeout: int = 120) -> bytes:
        try:
            if args[:2] == ("image", "pull"):
                logger.info("Docker phase=pull component=%s timeout_seconds=%s", docker_error(args, "").component, timeout)
            if self.command is not None:
                return self.command(*args, timeout=timeout)
            result: Final = subprocess.run(
                ("docker", *args),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env={**os.environ, "DOCKER_HOST": self.settings.docker_host},
                timeout=timeout,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired, ReleaseError) as error:
            raise docker_error(
                args, "timeout" if isinstance(error, subprocess.TimeoutExpired) else str(error)
            ) from None
        if result.returncode:
            raise docker_error(args, result.stderr.decode("utf-8", errors="replace")) from None
        return result.stdout

    def inspect_image(self, reference: str, service: str) -> ReleaseImage:
        image: Final = TypeAdapter(tuple[ImageInspection, ...]).validate_json(self.run("image", "inspect", reference))[
            0
        ]
        labels: Final = TypeAdapter(dict[str, str]).validate_python(image.config.get("Labels") or {})
        revision: Final = labels.get("org.opencontainers.image.revision", "")
        if not re.fullmatch(r"[a-f0-9]{40}", revision):
            raise ReleaseError("镜像缺少完整 Git commit 标签，不能识别源码版本")
        if service not in REPOSITORIES:
            raise ReleaseError("不支持的项目服务")
        references: Final = (reference, *(image.tags or ()), *(image.digests or ()))
        product: Final = "ai.zlia.component" in labels or any(
            value.startswith((PRODUCT_REPOSITORY + ":", PRODUCT_REPOSITORY + "@")) for value in references
        )
        if (product or "ai.zlia.component" in labels) and labels.get("ai.zlia.component") != COMPONENTS[service]:
            raise ReleaseError(
                f"Docker phase=inspect component={COMPONENTS[service]} category=component，镜像组件不匹配"
            )
        if not re.fullmatch(r"sha256:[a-f0-9]{64}", reference) and not removal_reference_allowed(service, reference):
            raise ReleaseError("镜像来源不在项目白名单内")
        return ReleaseImage.model_validate(
            {
                "service": service,
                "image_id": image.id,
                "revision": revision,
                "size": image.size,
                "repository": PRODUCT_REPOSITORY if product else REPOSITORIES[service],
                "digests": image.digests or (),
            }
        )

    def containers(self) -> tuple[ContainerInspection, ContainerInspection]:
        ids: Final = tuple(
            self.run(
                "ps",
                "-aq",
                "--filter",
                f"label=com.docker.compose.project={self.settings.project}",
                "--filter",
                f"label=com.docker.compose.service={service}",
            )
            .decode()
            .strip()
            for service in REPOSITORIES
        )
        if any(not re.fullmatch(r"[a-f0-9]{12,64}", identifier) for identifier in ids):
            raise ReleaseError("未找到唯一的 LiteLLM 和 Manager 容器，请检查项目名配置")
        return TypeAdapter(tuple[ContainerInspection, ContainerInspection]).validate_json(self.run("inspect", *ids))

    def current(self) -> ReleasePair:
        first, second = self.containers()
        return image_pair(
            (self.inspect_image(first.image, "litellm"), self.inspect_image(second.image, "account-pool"))
        )

    def discover(self) -> tuple[ReleasePair, ...]:
        references: Final = tuple(
            (service, line)
            for service, repository in REPOSITORIES.items()
            for source in (repository, "litellm-backup/" + service)
            for line in self.run("image", "ls", source, "--quiet", "--no-trunc").decode().splitlines()
            if re.fullmatch(r"sha256:[a-f0-9]{64}", line)
        ) + tuple(
            (service, line)
            for service, component in COMPONENTS.items()
            for line in self.run(
                "image",
                "ls",
                PRODUCT_REPOSITORY,
                "--filter",
                "label=ai.zlia.component=" + component,
                "--quiet",
                "--no-trunc",
            )
            .decode()
            .splitlines()
            if re.fullmatch(r"sha256:[a-f0-9]{64}", line)
        )
        images: Final = tuple(
            self.inspect_image(reference, service) for service, reference in dict.fromkeys(references)
        )
        commits: Final = tuple(dict.fromkeys(image.revision for image in images))
        pairs: Final = tuple(
            image_pair((first, second))
            for commit in commits
            for first in images
            if first.revision == commit and first.service == "litellm"
            for second in images
            if second.revision == commit
            and second.service == "account-pool"
            and (first.repository == PRODUCT_REPOSITORY) == (second.repository == PRODUCT_REPOSITORY)
        )
        return tuple({pair.id: pair for pair in pairs}.values())

    def image_users(self, pair: ReleasePair) -> tuple[str, ...]:
        identifiers: Final = self.run("ps", "-aq").decode().split()
        if not identifiers:
            return ()
        containers: Final = TypeAdapter(tuple[ContainerInspection, ...]).validate_json(
            self.run("inspect", *identifiers)
        )
        return tuple(
            container.name or container.image
            for container in containers
            if container.image in {image.image_id for image in pair.images}
        )

    def _removal_references(self, image: ReleaseImage) -> tuple[str, ...]:
        inspected: Final = TypeAdapter(tuple[ImageInspection, ...]).validate_json(
            self.run("image", "inspect", image.image_id)
        )[0]
        actual: Final = self.inspect_image(image.image_id, image.service)
        if actual.image_id != image.image_id or actual.revision != image.revision:
            raise ReleaseError("镜像身份已变化，请重新扫描")
        references: Final = tuple(dict.fromkeys((*(inspected.tags or ()), *(inspected.digests or ()))))
        if any(not removal_reference_allowed(image.service, reference) for reference in references):
            raise ReleaseError("镜像还被其他仓库标签引用，不能删除")
        return inspected.tags or inspected.digests or (image.image_id,)

    def remove_images(self, pair: ReleasePair) -> None:
        if self.image_users(pair):
            raise ReleaseError("镜像被容器引用，不能删除")
        references: Final = tuple(self._removal_references(image) for image in pair.images)
        for image, expected in zip(pair.images, references, strict=True):
            if self.image_users(pair) or self._removal_references(image) != expected:
                raise ReleaseError("镜像引用已变化，请重新扫描")
            self.run("image", "rm", *expected)
            if image.image_id in self.run("image", "ls", "--quiet", "--no-trunc").decode().split():
                if self.image_users(pair):
                    raise ReleaseError("镜像被容器引用，不能删除")
                self._removal_references(image)
                self.run("image", "rm", image.image_id)
            if image.image_id in self.run("image", "ls", "--quiet", "--no-trunc").decode().split():
                raise ReleaseError("镜像仍有引用，未完全删除，请重新扫描")

    def _used_image_ids(self) -> frozenset[str]:
        container_ids: Final = self.run("ps", "-aq").decode().split()
        if not container_ids:
            return frozenset()
        return frozenset(
            container.image
            for container in TypeAdapter(tuple[ContainerInspection, ...]).validate_json(
                self.run("inspect", *container_ids)
            )
        )

    def _reclaimable_project_dangling_images(self) -> tuple[ImageInspection, ...]:
        raw_ids: Final = tuple(
            dict.fromkeys(
                line.strip()
                for line in self.run("image", "ls", "--filter", "dangling=true", "--quiet", "--no-trunc")
                .decode()
                .splitlines()
                if re.fullmatch(r"sha256:[a-f0-9]{64}", line.strip())
            )
        )
        if not raw_ids:
            return ()
        used_image_ids: Final = self._used_image_ids()
        candidate_ids: Final = tuple(image_id for image_id in raw_ids if image_id not in used_image_ids)
        if not candidate_ids:
            return ()
        inspected: Final = TypeAdapter(tuple[ImageInspection, ...]).validate_json(
            self.run("image", "inspect", *candidate_ids)
        )
        return tuple(image for image in inspected if _is_project_dangling_image(image))

    def dangling_images_summary(self) -> tuple[int, int]:
        reclaimable: Final = self._reclaimable_project_dangling_images()
        return (len(reclaimable), sum(max(0, image.size) for image in reclaimable))

    def prune_dangling_images(self) -> tuple[int, int]:
        reclaimable: Final = self._reclaimable_project_dangling_images()
        if not reclaimable:
            return (0, 0)
        removed_count = 0
        freed_bytes = 0
        # 仅逐个移除本项目白名单内且未被容器引用的无标签悬空镜像，禁止执行宿主机全局 prune。
        for image in reclaimable:
            if image.id in self._used_image_ids():
                continue
            latest: Final = TypeAdapter(tuple[ImageInspection, ...]).validate_json(
                self.run("image", "inspect", image.id)
            )[0]
            if not _is_project_dangling_image(latest):
                continue
            try:
                self.run("image", "rm", image.id, timeout=120)
            except DockerOperationError:
                continue
            removed_count += 1
            freed_bytes += max(0, latest.size)
        return (removed_count, freed_bytes)

    def compose(self) -> bytes:
        raw: Final = self.run(
            "compose",
            "--project-directory",
            str(self.settings.deployment),
            "--project-name",
            self.settings.project,
            "-f",
            str(self.settings.deployment / "docker-compose.yml"),
            "config",
            "--format",
            "json",
        )
        config: Final = TypeAdapter(dict[str, JsonValue]).validate_json(raw)
        services: Final = TypeAdapter(dict[str, dict[str, JsonValue]]).validate_python(config.get("services"))
        if any(service not in services for service in REPOSITORIES):
            raise ReleaseError("部署配置缺少配套服务")
        # 只替换两个业务服务；卷和网络沿用同一 Compose 项目，不执行 down 或删除卷。
        reduced: Final = {
            **config,
            "services": {
                service: {key: value for key, value in services[service].items() if key != "depends_on"}
                for service in REPOSITORIES
            },
        }
        return json.dumps(reduced, ensure_ascii=False).encode()

    def running_compose(self) -> bytes:
        current: Final = self.current()
        active: Final = self.settings.root / "active-compose.json"
        active_pair: Final = self.settings.root / "active-pair.json"
        captured: Final = (
            active.exists()
            and active_pair.exists()
            and ReleasePair.model_validate_json(active_pair.read_bytes()).id == current.id
        )
        template: Final = TypeAdapter(dict[str, JsonValue]).validate_json(
            active.read_bytes() if captured else self.compose()
        )
        services: Final = TypeAdapter(dict[str, dict[str, JsonValue]]).validate_python(template["services"])
        running: Final = self.containers()
        # 首次接管时按容器实际环境变量和启动参数留存，避免 .env 已切到新版本而备份错配。
        snapshots: Final = {
            service: snapshot_container(services[service], container)
            for service, container in zip(REPOSITORIES, running, strict=True)
        }
        volumes: Final = {
            mount.name: {"external": True, "name": mount.name}
            for container in running
            for mount in container.mounts
            if mount.type == "volume"
        }
        return json.dumps({**template, "services": snapshots, "volumes": volumes}, ensure_ascii=False).encode()

    def export(self, pair: ReleasePair, destination: Path) -> None:
        process: Final = subprocess.Popen(
            ("docker", "image", "save", *(image.image_id for image in pair.images)),
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env={**os.environ, "DOCKER_HOST": self.settings.docker_host},
        )
        deadline: Final = Timer(3600, process.kill)
        deadline.start()
        try:
            if process.stdout is None:
                raise ReleaseError("镜像导出管道不可用")
            with destination.open("wb") as raw, gzip.GzipFile(fileobj=raw, mode="wb", compresslevel=3) as output:
                destination.chmod(0o600)
                shutil.copyfileobj(process.stdout, output, length=1024 * 1024)
                output.close()
                raw.flush()
                os.fsync(raw.fileno())
            if process.wait(timeout=3600):
                raise ReleaseError("镜像备份失败，未切换版本")
        finally:
            deadline.cancel()
            if process.poll() is None:
                process.kill()
            process.wait()
            if process.stdout:
                process.stdout.close()

    @lru_cache(maxsize=24)
    def fingerprint(self, pair: ReleasePair) -> str:
        return hashlib.sha256(
            b"\n".join(self._schema(image) for image in sorted(pair.images, key=lambda item: item.service))
        ).hexdigest()

    def is_oauth_browser_schema_upgrade(self, current: ReleasePair, target: ReleasePair) -> bool:
        return oauth_browser_schema_upgrade(
            self._oauth_browser_schema_evidence(current), self._oauth_browser_schema_evidence(target)
        )

    def is_additive_manager_schema_upgrade(self, current: ReleasePair, target: ReleasePair) -> bool:
        return additive_manager_schema_upgrade(
            tuple(
                (name, source) for image in current.images
                for name, source in self._upgrade_sources(image)
                if image.service == "account-pool" or name == "schema.prisma"
            ),
            tuple(
                (name, source) for image in target.images
                for name, source in self._upgrade_sources(image)
                if image.service == "account-pool" or name == "schema.prisma"
            ),
        )

    def is_forward_compatible_upgrade(self, current: ReleasePair, target: ReleasePair) -> bool:
        current_pool: Final = next(image for image in current.images if image.service == "account-pool")
        target_pool: Final = next(image for image in target.images if image.service == "account-pool")
        current_proxy: Final = next(image for image in current.images if image.service == "litellm")
        target_proxy: Final = next(image for image in target.images if image.service == "litellm")
        current_manager_sources: Final = self._upgrade_sources(current_pool)
        target_manager_sources: Final = self._upgrade_sources(target_pool)
        current_prisma: Final = tuple(
            (name, source) for name, source in self._upgrade_sources(current_proxy) if name == "schema.prisma"
        )
        target_prisma: Final = tuple(
            (name, source) for name, source in self._upgrade_sources(target_proxy) if name == "schema.prisma"
        )
        return forward_compatible_manager_upgrade(
            (*current_manager_sources, *current_prisma),
            (*target_manager_sources, *target_prisma),
        )

    @lru_cache(maxsize=24)
    def _oauth_browser_schema_evidence(self, pair: ReleasePair) -> OAuthBrowserSchemaEvidence:
        proxy: Final = next(image for image in pair.images if image.service == "litellm")
        pool: Final = next(image for image in pair.images if image.service == "account-pool")
        prisma: Final = self._upgrade_sources(proxy)
        return OAuthBrowserSchemaEvidence(
            prisma=prisma[0][1] if len(prisma) == 1 and prisma[0][0] == "schema.prisma" else b"",
            pool=self._schema(pool),
            sources=manager_source_digest(self._upgrade_sources(pool)),
            startup=digest_sources(self._inspection_sources(proxy), STARTUP_SOURCES),
        )

    def manager_startup_check(self, pair: ReleasePair) -> RollbackCheck:
        manager: Final = next(image for image in pair.images if image.service == "account-pool")
        try:
            sources: Final = self._inspection_sources(manager)
            source: Final = sources.get("app.py", sources.get("account_pool/app.py", b""))
            tree: Final = ast.parse(source)
            lifespans: Final = tuple(
                node
                for node in ast.walk(tree)
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == "lifespan"
            )
            unsafe: Final = any(
                isinstance(node, ast.Call)
                and (
                    isinstance(node.func, ast.Name)
                    and node.func.id == "_align_cliproxy_images"
                    or isinstance(node.func, ast.Attribute)
                    and node.func.attr == "align_runtime_image"
                )
                for lifespan in lifespans
                for node in ast.walk(lifespan)
            )
        except (ReleaseError, ValueError, SyntaxError, tarfile.TarError):
            return RollbackCheck(
                key="manager-startup",
                title="Manager 启动账号安全",
                status="blocked",
                detail="无法核验目标 Manager 启动源码，禁止切换，不能强制绕过。",
            )
        return RollbackCheck(
            key="manager-startup",
            title="Manager 启动账号安全",
            status="blocked" if unsafe or not lifespans else "compatible",
            detail="目标 Manager 启动会自动重建账号容器，禁止切换，不能强制绕过。"
            if unsafe
            else "未发现 Manager 启动自动对齐账号镜像调用。"
            if lifespans
            else "无法核验目标 Manager 启动入口，禁止切换，不能强制绕过。",
        )

    @lru_cache(maxsize=24)
    def evidence(self, pair: ReleasePair) -> RollbackEvidence:
        proxy: Final = next(image for image in pair.images if image.service == "litellm")
        pool: Final = next(image for image in pair.images if image.service == "account-pool")
        proxy_sources: Final = self._inspection_sources(proxy)
        pool_sources: Final = self._inspection_sources(pool)
        return RollbackEvidence(
            database=hashlib.sha256(self._schema(proxy)).hexdigest(),
            pool=hashlib.sha256(self._schema(pool)).hexdigest(),
            credentials=credential_contract(pool_sources, proxy_sources),
            logs=digest_sources(proxy_sources, ("account_pool_full_logs.py",)),
            startup=digest_sources(proxy_sources, STARTUP_SOURCES),
            features=tuple(
                title
                for filename, (title, marker) in FEATURES.items()
                if filename in proxy_sources and marker.encode() in proxy_sources[filename]
            ),
        )

    def _inspection_sources(self, image: ReleaseImage) -> dict[str, bytes]:
        name: Final = "litellm-release-inspect-" + uuid4().hex
        self.run("create", "--name", name, "--network", "none", "--entrypoint", "/bin/true", image.image_id)
        try:
            if image.service == "account-pool":
                return {
                    **self._read_sources(name, "/app/account_pool"),
                    "credential-client": self._read_sources(
                        name, "/app/account_pool/channels/cliproxyapi/client.py"
                    ).get("client.py", b""),
                }
            venv: Final = self._read_sources(name, "/app/.venv/pyvenv.cfg")
            version: Final = re.search(rb"(?m)^version(?:_info)?\s*=\s*(3\.\d+)", venv.get("pyvenv.cfg", b""))
            if version is None:
                return {}
            packages: Final = "/app/.venv/lib/python" + version[1].decode("ascii") + "/site-packages/"
            return {
                **self._read_sources(name, packages + "litellm/proxy/management_endpoints"),
                **self._read_sources(name, packages + "litellm/proxy/management_helpers/virtual_key_secret.py"),
                **self._read_sources(name, packages + "litellm/proxy/common_utils/encrypt_decrypt_utils.py"),
                **self._read_sources(name, packages + "litellm/proxy/proxy_cli.py"),
                **self._read_sources(name, packages + "litellm_proxy_extras/utils.py"),
                **self._read_sources(name, "/app/docker/prod_entrypoint.sh"),
                "migration-history": self._migration_history(name, packages + "litellm_proxy_extras/migrations"),
            }
        finally:
            self.run("rm", "-v", name)

    def _migration_history(self, container: str, path: str) -> bytes:
        try:
            content: Final = self.run("cp", f"{container}:{path}", "-", timeout=60)
        except ReleaseError:
            return b""
        with tarfile.open(fileobj=io.BytesIO(content)) as archive:
            return b"\n".join(
                sorted(
                    member.name.encode() + b":" + hashlib.sha256(stream.read()).hexdigest().encode()
                    for member in archive.getmembers()
                    if member.isfile() and member.name.endswith(".sql") and member.size < 8 * 1024 * 1024
                    for stream in (archive.extractfile(member),)
                    if stream is not None
                )
            )

    def _read_sources(self, container: str, path: str) -> dict[str, bytes]:
        try:
            content: Final = self.run("cp", f"{container}:{path}", "-", timeout=60)
        except ReleaseError:
            return {}
        with tarfile.open(fileobj=io.BytesIO(content)) as archive:
            names: Final = tuple(member.name for member in archive.getmembers() if member.isfile())
            return {
                (
                    Path(member.name).name
                    if sum(Path(name).name == Path(member.name).name for name in names) == 1
                    else member.name
                ): stream.read()
                for member in archive.getmembers()
                if member.isfile() and member.size <= 8 * 1024 * 1024 and member.name.endswith((".py", ".cfg", ".sh"))
                for stream in (archive.extractfile(member),)
                if stream is not None
            }

    def _upgrade_sources(self, image: ReleaseImage) -> tuple[tuple[str, bytes], ...]:
        name: Final = "litellm-release-inspect-" + uuid4().hex
        self.run("create", "--name", name, "--network", "none", "--entrypoint", "/bin/true", image.image_id)
        try:
            source: Final = "/app/schema.prisma" if image.service == "litellm" else "/app/account_pool"
            content: Final = self.run("cp", f"{name}:{source}", "-", timeout=120)
            with tarfile.open(fileobj=io.BytesIO(content)) as archive:
                members: Final = archive.getmembers()
                if any(not (member.isfile() or member.isdir()) or member.size > 8 * 1024 * 1024 for member in members):
                    raise ReleaseError("无法完整核对受控升级源码")
                return tuple(
                    (member.name, stream.read())
                    for member in members
                    if member.isfile()
                    for stream in (archive.extractfile(member),)
                    if stream is not None
                )
        finally:
            self.run("rm", "-v", name)

    def _schema(self, image: ReleaseImage) -> bytes:
        name: Final = "litellm-release-inspect-" + uuid4().hex
        self.run("create", "--name", name, "--network", "none", "--entrypoint", "/bin/true", image.image_id)
        try:
            source: Final = "/app/schema.prisma" if image.service == "litellm" else "/app/account_pool"
            content: Final = self.run("cp", f"{name}:{source}", "-", timeout=120)
            with tarfile.open(fileobj=io.BytesIO(content)) as archive:
                entries: Final = tuple(
                    member
                    for member in archive.getmembers()
                    if member.isfile() and member.name.endswith((".prisma", ".py"))
                )
                bodies: Final = tuple(self._schema_member(archive, member) for member in entries)
            if not any(bodies):
                raise ReleaseError("无法核对镜像数据库结构")
            return b"\n".join(sorted(part for body in bodies for part in body.splitlines() if part))
        finally:
            self.run("rm", "-v", name)

    @staticmethod
    def _schema_member(archive: tarfile.TarFile, member: tarfile.TarInfo) -> bytes:
        if member.size > 8 * 1024 * 1024:
            raise ReleaseError("镜像结构文件过大")
        stream: Final = archive.extractfile(member)
        if stream is None:
            return b""
        raw: Final = stream.read()
        return schema_member_contract(member.name, raw)

    def load(self, pair: ReleasePair, archive: Path) -> None:
        self.run("image", "load", "--input", str(archive), timeout=3600)
        for image in pair.images:
            if self.inspect_image(image.image_id, image.service).revision != pair.commit:
                raise ReleaseError("导入镜像与备份记录不一致")

    def preflight_apply(self, pair: ReleasePair) -> None:
        marker: Final = self.settings.root / "card-rollout-active.json"
        if marker.exists():
            pending: Final = TypeAdapter(dict[str, str]).validate_json(marker.read_bytes())
            if pending.get("release_id") != pair.commit:
                raise ReleaseError("逐卡发布尚未完成，不能切换其他 Manager 版本；请先续跑原目标")

    def apply(self, pair: ReleasePair, configuration: bytes) -> None:
        self.preflight_apply(pair)
        startup: Final = self.manager_startup_check(pair)
        if startup.status != "compatible":
            raise ReleaseError(startup.detail)
        config: Final = TypeAdapter(dict[str, JsonValue]).validate_json(configuration)
        services: Final = TypeAdapter(dict[str, dict[str, JsonValue]]).validate_python(config["services"])
        for image in pair.images:
            self.run("image", "tag", image.image_id, f"litellm-backup/{image.service}:{pair.id}")
        resolved: Final = {
            **config,
            "services": {
                image.service: {
                    **services[image.service],
                    "image": f"litellm-backup/{image.service}:{pair.id}",
                    "pull_policy": "never",
                }
                for image in pair.images
            },
        }
        path: Final = self.settings.root / "switch-compose.json"
        # Compose 会再次插值已解析的配置，执行文件需转义字面量美元符号。
        write_private(path, json.dumps(resolved, ensure_ascii=False).replace("$", "$$").encode())
        self.run(
            "compose",
            "--project-directory",
            str(self.settings.deployment),
            "--project-name",
            self.settings.project,
            "-f",
            str(path),
            "up",
            "-d",
            "--no-deps",
            "--no-build",
            "--pull",
            "never",
            "--force-recreate",
            "--wait",
            "--wait-timeout",
            "180",
            *REPOSITORIES,
            timeout=240,
        )
        if self.current().id != pair.id:
            raise ReleaseError("服务运行的镜像与目标版本不一致")
        self.check_health(pair)
        write_private(self.settings.root / "active-compose.json", json.dumps(resolved, ensure_ascii=False).encode())
        write_private(self.settings.root / "active-pair.json", pair.model_dump_json().encode())

    def pull(self, tag: str) -> ReleasePair:
        if not re.fullmatch(r"[a-f0-9]{10,40}", tag):
            raise ReleaseError("新版本必须使用 Git commit 标签")
        try:
            return self._pull_product(tag)
        except DockerOperationError as error:
            if error.component != "litellm" or error.category != "missing":
                raise
        for repository in REPOSITORIES.values():
            self.run("image", "pull", f"{repository}:{tag}", timeout=1800)
        pair: Final = image_pair(
            (
                self.inspect_image(f"{REPOSITORIES['litellm']}:{tag}", "litellm"),
                self.inspect_image(f"{REPOSITORIES['account-pool']}:{tag}", "account-pool"),
            )
        )
        if not pair.commit.startswith(tag):
            raise ReleaseError("拉取镜像的 commit 与标签不一致")
        return pair

    def pull_candidate(self, candidate: ReleaseCandidate) -> ReleasePair:
        if {image.service for image in candidate.images} != set(REPOSITORIES):
            raise ReleaseError("远程镜像必须包含两个不同的配套服务")
        try:
            return self._pull_product(candidate.commit[:10], candidate)
        except DockerOperationError as error:
            if error.component != "litellm" or error.category != "missing":
                raise
        images: Final = tuple(self._pull_pinned(candidate, index) for index in range(2))
        return image_pair((images[0], images[1]))

    def _download(self, reference: str, component: str) -> None:
        try:
            self.run("image", "pull", reference, timeout=1800)
        except DockerOperationError as error:
            raise DockerPullError("pull", component, error.category) from None

    def _pull_product(self, tag: str, candidate: ReleaseCandidate | None = None) -> ReleasePair:
        self._product_preflight = None
        if shutil.disk_usage(self.settings.root).free < self.settings.reserve_bytes:
            raise DockerOperationError("preflight", "product", "disk")
        selected: Final = {COMPONENTS[image.service]: image for image in candidate.images} if candidate else {}
        components: Final = ("litellm", "manager", "browser-worker", "cliproxyapi")
        references: Final = tuple(
            PRODUCT_REPOSITORY
            + ("@" + selected[component].digest if component in selected else ":" + component + "-" + tag[:10])
            for component in components
        )
        # 只允许第一个新包镜像明确不存在时尝试旧仓库，不能把配套缺失或鉴权失败隐藏为降级。
        self._download(references[0], "litellm")
        platform: Final = self.run("info", "--format", "{{.OSType}}/{{.Architecture}}").decode().strip()
        normalized: Final = platform.replace("/x86_64", "/amd64").replace("/aarch64", "/arm64")
        if normalized not in ("linux/amd64", "linux/arm64"):
            raise DockerOperationError("preflight", "product", "platform")
        first: Final = self._inspect_product(references[0], "litellm", tag, normalized)
        manager: Final = self._download_product(references[1], "manager", tag, normalized)
        manager_labels: Final = TypeAdapter(dict[str, str]).validate_python(manager.config["Labels"])
        build_key: Final = manager_labels.get("ai.zlia.cliproxy-build-key")
        if build_key is not None and re.fullmatch(r"[a-f0-9]{64}", build_key) is None:
            raise DockerOperationError("preflight", "manager", "provenance")
        inspected: Final = (
            first, manager,
            self._download_product(references[2], "browser-worker", tag, normalized),
            self._download_product(references[3], "cliproxyapi", tag, normalized, build_key=build_key),
        )
        revision: Final = TypeAdapter(dict[str, str]).validate_python(first.config["Labels"])[
            "org.opencontainers.image.revision"
        ]
        for component, image in zip(components, inspected, strict=True):
            if (
                TypeAdapter(dict[str, str]).validate_python(image.config["Labels"])["org.opencontainers.image.revision"]
                != revision and not (component == "cliproxyapi" and build_key is not None)
            ):
                raise DockerOperationError("preflight", component, "revision")
            if (
                candidate is not None
                and component in selected
                and (
                    image.id not in (selected[component].image_id, selected[component].digest)
                    or revision != candidate.commit
                )
            ):
                raise ReleaseError(f"Docker phase=preflight component={component} category=identity，镜像身份不一致")
        cliproxy_labels: Final = TypeAdapter(dict[str, str]).validate_python(inspected[3].config["Labels"])
        if any(
            manager_labels.get("ai.zlia.cliproxy-" + suffix) != cliproxy_labels.get("ai.zlia." + suffix)
            for suffix in ("source-revision", "patch-sha256")
        ):
            raise DockerOperationError("preflight", "cliproxyapi", "provenance")
        images: Final = tuple(
            ReleaseImage(
                service=service,
                image_id=image.id,
                repository=PRODUCT_REPOSITORY,
                revision=revision,
                size=image.size,
                digests=image.digests or (),
            )
            for service, image in zip(REPOSITORIES, inspected[:2], strict=True)
        )
        pair: Final = image_pair((images[0], images[1]))
        if (
            shutil.disk_usage(self.settings.root).free
            < sum(image.size for image in pair.images) + self.settings.reserve_bytes
        ):
            raise DockerOperationError("preflight", "product", "disk")
        self._product_preflight = (pair.id, self._product_digest(inspected[2]), self._product_digest(inspected[3]))
        return pair

    def _download_product(
        self, reference: str, component: str, tag: str, platform: str, *, build_key: str | None = None,
    ) -> ImageInspection:
        self._download(reference, component)
        return self._inspect_product(reference, component, tag, platform, build_key=build_key)

    def _inspect_product(
        self, reference: str, component: str, tag: str, platform: str, *, build_key: str | None = None,
    ) -> ImageInspection:
        image: Final = TypeAdapter(tuple[ImageInspection, ...]).validate_json(self.run("image", "inspect", reference))[
            0
        ]
        labels: Final = TypeAdapter(dict[str, str]).validate_python(image.config.get("Labels") or {})
        revision: Final = labels.get("org.opencontainers.image.revision", "")
        if labels.get("ai.zlia.component") != component:
            raise DockerOperationError("preflight", component, "component")
        independent: Final = component == "cliproxyapi" and build_key is not None
        if independent and (
            re.fullmatch(r"[a-f0-9]{64}", build_key or "") is None
            or labels.get("ai.zlia.build-key") != build_key
            or revision != labels.get("ai.zlia.source-revision")
        ):
            raise DockerOperationError("preflight", component, "provenance")
        if not re.fullmatch(r"[a-f0-9]{40}", revision) or (not independent and not revision.startswith(tag)):
            raise DockerOperationError("preflight", component, "revision")
        if image.os + "/" + image.architecture != platform:
            raise DockerOperationError("preflight", component, "platform")
        if (
            not self._product_digest(image)
            or not re.fullmatch(r"sha256:[a-f0-9]{64}", image.id)
            or ("@" in reference and reference not in (image.digests or ()))
        ):
            raise DockerOperationError("preflight", component, "digest")
        if component == "cliproxyapi" and (
            labels.get("ai.zlia.managed-identity-version") != "1"
            or not re.fullmatch(r"[a-f0-9]{40}", labels.get("ai.zlia.source-revision", ""))
            or not re.fullmatch(r"[a-f0-9]{64}", labels.get("ai.zlia.patch-sha256", ""))
        ):
            raise DockerOperationError("preflight", component, "managed-identity")
        return image

    @staticmethod
    def _product_digest(image: ImageInspection) -> str:
        return next(
            (
                digest
                for digest in image.digests or ()
                if re.fullmatch(re.escape(PRODUCT_REPOSITORY) + r"@sha256:[a-f0-9]{64}", digest)
            ),
            "",
        )

    def product_configuration(self, pair: ReleasePair, configuration: bytes) -> bytes:
        if self._product_preflight is None or self._product_preflight[0] != pair.id:
            raise ReleaseError("尚未完成目标版本四组件预检，未替换服务")
        _, browser, cliproxyapi = self._product_preflight
        config: Final = TypeAdapter(dict[str, JsonValue]).validate_json(configuration)
        services: Final = TypeAdapter(dict[str, dict[str, JsonValue]]).validate_python(config["services"])
        manager: Final = services["account-pool"]
        environment: Final = TypeAdapter(dict[str, JsonValue]).validate_python(manager.get("environment") or {})
        return json.dumps(
            {
                **config,
                "services": {
                    **services,
                    "account-pool": {
                        **manager,
                        "environment": {
                            **environment,
                            "ACCOUNT_POOL_CLI_PROXY_IMAGE": cliproxyapi,
                            **(
                                {"ACCOUNT_POOL_OAUTH_BROWSER_IMAGE": browser}
                                if environment.get("ACCOUNT_POOL_OAUTH_BROWSER_IMAGE")
                                else {}
                            ),
                        },
                    },
                },
            },
            ensure_ascii=False,
        ).encode()

    def runtime_cards(self) -> RuntimeCardsView:
        pair: Final = self.current()
        config: Final = TypeAdapter(dict[str, JsonValue]).validate_json(self.running_compose())
        services: Final = TypeAdapter(dict[str, dict[str, JsonValue]]).validate_python(config["services"])
        environment: Final = TypeAdapter(dict[str, JsonValue]).validate_python(services["account-pool"]["environment"])
        image: Final = environment.get("ACCOUNT_POOL_CLI_PROXY_IMAGE")
        if not isinstance(image, str) or re.fullmatch(re.escape(PRODUCT_REPOSITORY) + r"@sha256:[0-9a-f]{64}", image) is None:
            raise ReleaseError("新卡默认镜像未固定为已部署版本的摘要，请先完成整站发布")
        result: Final = RuntimeCardsView.model_validate_json(
            self.run(*self._runtime_command(pair, image), "--inventory", timeout=120)
        )
        if result.default_image != image or self.current().id != pair.id:
            raise ReleaseError("读取期间运行版本发生变化，请刷新")
        return result

    def _runtime_command(self, pair: ReleasePair, image: str) -> tuple[str, ...]:
        manager: Final = self.run(
            "ps", "-q", "--filter", f"label=com.docker.compose.project={self.settings.project}",
            "--filter", "label=com.docker.compose.service=account-pool",
        ).decode().strip()
        if re.fullmatch(r"[a-f0-9]{12,64}", manager) is None:
            raise ReleaseError("逐卡升级未找到唯一的目标 Manager")
        return (
            "exec", manager, "python", "-m", "account_pool.runtime_rollout", "--release", pair.commit, "--image", image,
        )

    def rollout_cards(
        self, pair: ReleasePair, configuration: bytes, progress: Callable[[str], None],
        *, card_ids: tuple[UUID, ...] | None = None,
    ) -> None:
        if self._product_preflight is None or self._product_preflight[0] != pair.id:
            raise ReleaseError("逐卡升级需要此次目标版本的四组件预检，不能追踪 latest")
        _, _browser, image = self._product_preflight
        config: Final = TypeAdapter(dict[str, JsonValue]).validate_json(configuration)
        services: Final = TypeAdapter(dict[str, dict[str, JsonValue]]).validate_python(config["services"])
        environment: Final = TypeAdapter(dict[str, JsonValue]).validate_python(services["account-pool"]["environment"])
        if environment.get("ACCOUNT_POOL_CLI_PROXY_IMAGE") != image or self.current().id != pair.id:
            raise ReleaseError("逐卡升级目标与当前 Manager 或预检固定镜像不一致")
        marker: Final = self.settings.root / "card-rollout-active.json"
        identity: Final = {"release_id": pair.commit, "target_image": image}
        pending: Final[Mapping[str, str]] = (
            TypeAdapter(dict[str, str]).validate_json(marker.read_bytes()) if marker.exists() else MappingProxyType({})
        )
        if marker.exists() and any(pending.get(key) != value for key, value in identity.items()):
            raise ReleaseError("必须先续跑原逐卡发布，不能改用其他目标镜像")
        command: Final = self._runtime_command(pair, image)
        available: Final = TypeAdapter(tuple[UUID, ...]).validate_json(self.run(*command, "--list", timeout=60))
        interrupted_raw: Final = pending.get("environment_id")
        interrupted_candidate: Final = UUID(interrupted_raw) if interrupted_raw is not None else None
        interrupted: Final = (
            interrupted_candidate if interrupted_candidate is not None and interrupted_candidate in available else None
        )
        if marker.exists() and interrupted is not None and card_ids is not None and interrupted not in card_ids:
            raise ReleaseError("所选卡片必须包含上次未完成的卡片")
        if card_ids is not None and (not card_ids or not frozenset(card_ids).issubset(available)):
            raise ReleaseError("所选卡片不存在或不支持 CPA 升级")
        selected: Final = available if card_ids is None else card_ids
        if interrupted is not None and interrupted not in selected:
            raise ReleaseError("上次未完成的卡片不可用，请核对维护检查点")
        if not selected:
            if marker.exists():
                marker.unlink()
            return
        cards: Final = ((interrupted,) + tuple(card for card in selected if card != interrupted)
                        if interrupted is not None else selected)
        write_private(marker, json.dumps(identity).encode())
        for card in cards:
            self._rollout_card(pair, command, card, image, progress)
        marker.unlink()

    def _rollout_card(
        self, pair: ReleasePair, command: tuple[str, ...], card: UUID, image: str, progress: Callable[[str], None],
    ) -> None:
        if self.current().id != pair.id:
            raise ReleaseError("逐卡升级期间业务版本变化，已停止后续卡片")
        progress(f"逐卡运行时升级 {card}")
        write_private(self.settings.root / "card-rollout-active.json", json.dumps({
            "release_id": pair.commit, "target_image": image, "environment_id": str(card),
        }).encode())
        try:
            report: Final = CHECKPOINT.validate_json(self.run(*command, "--card", str(card), timeout=600))
        except ReleaseError:
            status: Final = TypeAdapter(RuntimeCheckpoint | None).validate_json(
                self.run(*command, "--status", str(card), timeout=60)
            )
            phase: Final = "unknown" if status is None else status.failed_phase or status.phase
            progress(f"逐卡运行时升级 {card} / {phase} 失败，门禁保留")
            raise ReleaseError(f"卡片 {card} 在 {phase} 阶段失败，已停止后续卡片；请按原目标续跑") from None
        if (report.environment_id != card or report.release_id != pair.commit or report.target_image != image
                or report.phase != "verified" or not report.image_verified
                or report.credential_state not in ("preserved", "absent")):
            raise ReleaseError(f"卡片 {card} 没有完整的运行时验证结果，已停止后续卡片")
        report_file: Final = self.settings.root / f"card-rollout-{pair.id}.json"
        previous: Final = (TypeAdapter(tuple[RuntimeCheckpoint, ...]).validate_json(report_file.read_bytes())
                           if report_file.exists() else ())
        reports: Final = tuple(item for item in previous if item.environment_id != card) + (report,)
        write_private(report_file, TypeAdapter(tuple[RuntimeCheckpoint, ...]).dump_json(reports))
        progress(f"逐卡运行时升级 {card} / {'unchanged' if report.unchanged else 'image_verified'} / credential={report.credential_state} / model_inference=not_run")

    def _pull_pinned(self, candidate: ReleaseCandidate, index: int) -> ReleaseImage:
        selected: Final = candidate.images[index]
        reference: Final = f"{REPOSITORIES[selected.service]}@{selected.digest}"
        self._download(reference, COMPONENTS[selected.service])
        actual: Final = self.inspect_image(reference, selected.service)
        if actual.image_id not in (selected.image_id, selected.digest) or actual.revision != candidate.commit:
            raise ReleaseError("拉取后的镜像身份与检查结果不一致，未替换服务")
        return actual

    def check_health(self, pair: ReleasePair) -> None:
        for service in REPOSITORIES:
            self._check_service_health(service)
        if self.current().id != pair.id:
            raise ReleaseError("健康检查期间运行镜像发生变化")

    def _check_service_health(self, service: str) -> None:
        identifier: Final = (
            self.run(
                "ps",
                "-aq",
                "--filter",
                f"label=com.docker.compose.project={self.settings.project}",
                "--filter",
                f"label=com.docker.compose.service={service}",
            )
            .decode()
            .strip()
        )
        if not re.fullmatch(r"[a-f0-9]{12,64}", identifier):
            raise ReleaseError("无法找到唯一的业务容器进行就绪检查")
        # 使用容器自身的内部凭据，只有退出状态返回发布器；不打印账号列表或令牌。
        request: Final = (
            "urllib.request.Request('http://127.0.0.1:4000/health/readiness')"
            if service == "litellm"
            else "urllib.request.Request('http://127.0.0.1:8091/api/environments', "
            "headers={'Authorization':'Bearer '+os.environ['ACCOUNT_POOL_MANAGER_TOKEN']})"
        )
        validation: Final = (
            "assert result.get('db') == 'connected' and result.get('status') == 'healthy'"
            if service == "litellm"
            else "assert isinstance(result, list)"
        )
        script: Final = (
            "import json,os,time,urllib.request\n"
            "deadline=time.monotonic()+60\n"
            "while True:\n"
            " try:\n"
            f"  with urllib.request.urlopen({request},timeout=5) as response: result=json.load(response)\n"
            f"  {validation}\n"
            "  break\n"
            " except Exception:\n"
            "  if time.monotonic()>=deadline: raise SystemExit(1)\n"
            "  time.sleep(2)\n"
        )
        self.run("exec", identifier, "python", "-c", script, timeout=75)
