"""本模块执行号池 Docker Compose 和网络生命周期，不负责配置渲染。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import shutil
import tarfile
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Literal, Protocol
from uuid import UUID, uuid4

import yaml
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from account_pool.compose_renderer import (
    data_volume_name,
    render_cli_proxy_config,
    render_compose,
    render_oauth_browser_compose,
)
from account_pool.config import Settings
from account_pool.domain import EnvironmentRecord, EnvironmentStatus
from account_pool.manager_logs import BrowserStartupStep, ManagerDiagnostic, RecordManagerDiagnostic
from account_pool.oauth_browser import (
    BROWSER_LOCALE_PATTERN,
    OAUTH_BROWSER_COMMAND_TIMEOUT_SECONDS,
    OAUTH_BROWSER_WAIT_TIMEOUT_SECONDS,
    OAuthBrowserAutomation,
    OAuthBrowserSession,
)
from account_pool.shared.secrets import EnvironmentSecretDeriver, SecretPurpose


class DockerProcess(Protocol):
    @property
    def returncode(self) -> int | None: ...

    @property
    def stdin(self) -> asyncio.StreamWriter | None: ...

    async def communicate(self) -> tuple[bytes, bytes]: ...

    def kill(self) -> None: ...


DockerRunner = Callable[[tuple[str, ...], dict[str, str]], Awaitable[DockerProcess]]

_LOGGER: Final = logging.getLogger(__name__)
_SUBPROCESS_CLEANUP_WAIT_SECONDS: Final = 5.0


class _BrowserContainerState(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")
    service: Literal["browser", "callback-relay", "egress-relay"] = Field(alias="Service")
    state: Literal["created", "restarting", "running", "removing", "paused", "exited", "dead"] = Field(alias="State")
    health: Literal["", "starting", "healthy", "unhealthy"] = Field(default="", alias="Health")
    exit_code: int = Field(default=0, alias="ExitCode", ge=-1, le=255, strict=True)


class _BrowserStartupEvent(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")
    stage: BrowserStartupStep
    status: Literal["started", "ready", "failed"]
    elapsed_ms: int = Field(ge=0, le=3_600_000, strict=True)
    reason: Literal["timeout", "proxy_error", "tls_error", "process_error"] | None = None


_BROWSER_STATES: Final = TypeAdapter(_BrowserContainerState | tuple[_BrowserContainerState, ...])

# 仅用于 chown 数据卷的固定 alpine 版本，digest 与 cli_proxy_image 同等锁定。
_CHOWN_IMAGE: Final = "alpine:3.20@sha256:d9e853e87e55526f6b2917df91a2115c36dd7c696a35be12163d44e6e2a4b6bc"


async def run_docker(arguments: tuple[str, ...], environment: dict[str, str]) -> DockerProcess:
    return await asyncio.create_subprocess_exec(
        *arguments,
        # 写入凭据的交互命令需要管道；普通 Compose 命令保持原有输入方式。
        stdin=asyncio.subprocess.PIPE if "--interactive" in arguments else None,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=environment,
    )


class _RuntimeContainerMissing(ValueError):
    pass


class ComposeRuntime:
    def __init__(
        self,
        settings: Settings,
        secrets: EnvironmentSecretDeriver,
        *,
        runner: DockerRunner = run_docker,
        record_diagnostic: RecordManagerDiagnostic | None = None,
    ) -> None:
        self._settings: Final = settings
        self._secrets: Final = secrets
        self._runner: Final = runner
        self._record_diagnostic: Final = record_diagnostic

    def environment_dir(self, environment_id: UUID) -> Path:
        return self._settings.data_root / environment_id.hex

    def oauth_browser_dir(self, session_id: UUID) -> Path:
        return self._settings.data_root / f"oauth-browser-{session_id.hex}"

    @property
    def settings(self) -> Settings:
        return self._settings

    async def provision(
        self,
        record: EnvironmentRecord,
        *,
        compose: str | None = None,
        config: str | None = None,
    ) -> None:
        environment_dir: Final = self.environment_dir(record.id)
        environment_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        selected_compose: Final = compose or render_compose(record, self._settings)
        selected_config: Final = config or render_cli_proxy_config(
            self._secrets.derive(record.id, SecretPurpose.MANAGEMENT),
            self._secrets.derive(record.id, SecretPurpose.GATEWAY),
        )
        _write_private(environment_dir / "compose.yaml", selected_compose)
        await self._create_data_volume(record.id)
        await self._write_data_volume(record.id, selected_config)
        await self._ensure_runtime_network()
        pull: Final = "missing" if "@sha256:" in self._settings.cli_proxy_image else "always"
        await self._compose(record.id, "up", "-d", "--pull", pull, "--remove-orphans")
        await self.ensure_control_plane_connections(record.id)

    async def _create_data_volume(self, environment_id: UUID) -> None:
        volume: Final = data_volume_name(environment_id)
        # 卷必须先于 compose up 存在，否则 compose 会把外部卷当成本项目资源，down 时一并删除。
        # 新卷根目录归 root，先用一次性 root 容器把所有权交给运行账号容器 UID，再由它写入配置。
        create: Final = await self._runner(
            ("docker", "volume", "create", "--label", f"account-pool-environment={environment_id.hex}", volume),
            self._docker_environment(),
        )
        stdout, stderr = await communicate_with_timeout(create, self._settings.docker_command_timeout_seconds)
        if create.returncode != 0:
            detail: Final = (
                stderr.decode("utf-8", errors="replace").strip() or stdout.decode("utf-8", errors="replace").strip()
            )
            raise RuntimeError(f"failed to create {volume}: {detail[:500]}")
        chown: Final = await self._runner(
            (
                "docker",
                "run",
                "--rm",
                "--network",
                "none",
                "-v",
                f"{volume}:/data:rw",
                _CHOWN_IMAGE,
                "chown",
                self._settings.cli_proxy_user,
                "/data",
            ),
            self._docker_environment(),
        )
        chown_stdout, chown_stderr = await communicate_with_timeout(
            chown, self._settings.docker_command_timeout_seconds
        )
        if chown.returncode != 0:
            detail: Final = (
                chown_stderr.decode("utf-8", errors="replace").strip()
                or chown_stdout.decode("utf-8", errors="replace").strip()
            )
            raise RuntimeError(f"failed to chown {volume}: {detail[:500]}")

    async def _write_data_volume(self, environment_id: UUID, config: str) -> None:
        await self.write_volume_files(
            environment_id,
            image=self._settings.cli_proxy_image,
            script=(
                "umask 077 && mkdir -p /data/config /data/auths /data/plugins "
                "&& cat > /data/config/config.yaml "
                "&& chmod 700 /data/config /data/auths /data/plugins "
                "&& chmod 600 /data/config/config.yaml"
            ),
            stdin_content=config,
        )

    def _uses_legacy_network(self, environment_id: UUID) -> bool:
        compose_file: Final = self.environment_dir(environment_id) / "compose.yaml"
        if not compose_file.is_file():
            return False
        try:
            document: Final = yaml.safe_load(compose_file.read_text(encoding="utf-8"))
        except Exception:
            return False
        if not isinstance(document, dict):
            return False
        networks: Final = document.get("networks")
        environment: Final = networks.get("environment") if isinstance(networks, dict) else None
        return isinstance(environment, dict) and environment.get("name") == f"account-pool-{environment_id.hex}"

    async def _compose_project_label(self) -> str | None:
        try:
            process: Final = await self._runner(
                (
                    "docker",
                    "inspect",
                    "--format",
                    '{{index .Config.Labels "com.docker.compose.project"}}',
                    self._settings.manager_container,
                ),
                self._docker_environment(),
            )
            stdout, _stderr = await communicate_with_timeout(
                process, min(10.0, self._settings.docker_command_timeout_seconds)
            )
            if process.returncode != 0:
                return None
            label: Final = stdout.decode("utf-8", errors="replace").strip()
            return label if label and label != "<no value>" else None
        except Exception:
            return None

    async def _ensure_runtime_network(self) -> None:
        inspect_process: Final = await self._runner(
            ("docker", "network", "inspect", "--format",
             '{{index .Labels "com.docker.compose.network"}}', self._settings.runtime_network),
            self._docker_environment(),
        )
        label, _ = await communicate_with_timeout(inspect_process, min(10.0, self._settings.docker_command_timeout_seconds))
        if inspect_process.returncode == 0:
            if label.strip() != b"account-pool-runtime":
                _LOGGER.warning("Network %s lacks the expected Compose network label; inspect it during maintenance "
                                "before upgrading with Compose", self._settings.runtime_network)
            return
        create_args: list[str] = ["docker", "network", "create", "--driver", "bridge"]
        project: Final = await self._compose_project_label()
        if project is not None:
            create_args.extend(
                [
                    "--label",
                    f"com.docker.compose.project={project}",
                    "--label",
                    "com.docker.compose.network=account-pool-runtime",
                ]
            )
        create_args.append(self._settings.runtime_network)
        process: Final = await self._runner(tuple(create_args), self._docker_environment())
        stdout, stderr = await communicate_with_timeout(process, self._settings.docker_command_timeout_seconds)
        detail: Final = (
            stderr.decode("utf-8", errors="replace").strip() or stdout.decode("utf-8", errors="replace").strip()
        )
        already_exists: Final = "already exists" in detail.lower()
        if process.returncode != 0 and not already_exists:
            raise RuntimeError(f"failed to create runtime network {self._settings.runtime_network}: {detail[:500]}")

    async def ensure_runtime_network_connected(self) -> None:
        await self._ensure_runtime_network()
        await self._connect_network(self._settings.runtime_network, self._settings.manager_container)
        await self._connect_network(self._settings.runtime_network, self._settings.gateway_container)

    async def ensure_control_plane_connections(self, environment_id: UUID) -> None:
        await self.ensure_runtime_network_connected()
        await self.ensure_legacy_control_plane_connections(environment_id)

    async def ensure_legacy_control_plane_connections(self, environment_id: UUID) -> None:
        if self._uses_legacy_network(environment_id):
            await self._connect_control_plane(environment_id, self._settings.manager_container)
            await self._connect_control_plane(environment_id, self._settings.gateway_container)

    async def missing_control_plane_connections(self, environment_ids: tuple[UUID, ...]) -> tuple[UUID, ...]:
        if not environment_ids:
            return ()
        manager_networks: Final = await self._connected_networks(self._settings.manager_container)
        gateway_networks: Final = await self._connected_networks(self._settings.gateway_container)
        if manager_networks is None or gateway_networks is None:
            return environment_ids
        both: Final = manager_networks & gateway_networks
        if self._settings.runtime_network not in both:
            return environment_ids
        return tuple(
            environment_id
            for environment_id in environment_ids
            if self._uses_legacy_network(environment_id) and f"account-pool-{environment_id.hex}" not in both
        )

    async def _connected_networks(self, container: str) -> frozenset[str] | None:
        try:
            process: Final = await self._runner(
                ("docker", "inspect", "--format", "{{json .NetworkSettings.Networks}}", container),
                self._docker_environment(),
            )
            stdout, _stderr = await communicate_with_timeout(process, min(10.0, self._settings.docker_command_timeout_seconds))
            if process.returncode != 0:
                return None
            parsed: Final = json.loads(stdout.decode("utf-8", errors="replace").strip() or "{}")
            if not isinstance(parsed, dict):
                return None
            return frozenset(name for name in parsed if isinstance(name, str))
        except Exception:
            return None

    async def backup_runtime(
        self, record: EnvironmentRecord, directory: Path,
        capture: Callable[[EnvironmentRecord], Awaitable[str]],
    ) -> str:
        if (directory / "manifest.json").exists():
            return (await asyncio.to_thread(_load_runtime_backup, directory)).state
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        directory.chmod(0o700)
        compose: Final = (self.environment_dir(record.id) / "compose.yaml").read_bytes()
        running: Final = await self._is_running(record.id)
        image_id: Final = await self._runtime_image_id(record.id)
        await self._require_runtime_volume(record.id)
        state: Final = await capture(record) if running else ""
        process: Final = await self._runner(
            ("docker", "run", "--rm", "--network", "none", "--user", "0", "--entrypoint", "tar", "--mount",
             f"type=volume,src={data_volume_name(record.id)},dst=/data,readonly",
             image_id, "-C", "/data", "-cf", "-", "."),
            self._docker_environment(),
        )
        data_file: Final = directory / "data.tar"
        image_file: Final = directory / "image.tar"
        timeout: Final = self._settings.docker_command_timeout_seconds
        data_sha256: Final = await _save_backup_archive(process, data_file, timeout)
        try:
            image_process: Final = await self._runner(("docker", "image", "save", image_id), self._docker_environment())
            image_sha256: Final = await _save_backup_archive(image_process, image_file, timeout)
            if shutil.disk_usage(directory).free < image_file.stat().st_size + data_file.stat().st_size:
                image_file.unlink()
                raise ValueError("insufficient space for protected runtime backup")
        except BaseException:
            data_file.unlink(missing_ok=True)
            raise
        meta_files: Final = (
            ("compose.yaml", compose),
            ("record.json", record.model_dump_json().encode()),
        )
        for name, content in meta_files:
            _write_private_bytes(directory / name, content)
        backup: Final = _RuntimeBackup(
            image_id,
            running,
            state,
            (
                *((name, hashlib.sha256(content).hexdigest()) for name, content in meta_files),
                ("data.tar", data_sha256), ("image.tar", image_sha256),
            ),
        )
        _write_private_bytes(directory / "manifest.json", _RUNTIME_BACKUP.dump_json(backup))
        return (await asyncio.to_thread(_load_runtime_backup, directory)).state

    async def _runtime_image_id(self, environment_id: UUID) -> str:
        return await self._inspect_image_id("container", await self._runtime_container_id(environment_id))

    async def runtime_image_identity(self, environment_id: UUID) -> tuple[str, str | None]:
        current: Final = await self._runtime_image_id(environment_id)
        try:
            target: Final = await self._inspect_image_id("image", self._settings.cli_proxy_image)
        except ValueError:
            return current, None
        return current, target

    async def retain_current_runtime_image(self, record: EnvironmentRecord) -> bool:
        current, target = await self.runtime_image_identity(record.id)
        if current != target:
            return False
        await self._require_runtime_volume(record.id)
        compose_file: Final = self.environment_dir(record.id) / "compose.yaml"
        content: Final = compose_file.read_text(encoding="utf-8")
        if _compose_service_image(content) != self._settings.cli_proxy_image:
            _write_private_bytes(compose_file, _replace_compose_service_image(content, self._settings.cli_proxy_image).encode())
        return True

    async def _runtime_container_id(self, environment_id: UUID) -> str:
        process: Final = await self._runner(
            ("docker", "compose", "--project-name", f"account-pool-{environment_id.hex}", "--file",
             str(self.environment_dir(environment_id) / "compose.yaml"),
             "ps", "--all", "--format", "{{.ID}}", "cli-proxy-api"),
            self._docker_environment(),
        )
        stdout, _stderr = await communicate_with_timeout(process, self._settings.docker_command_timeout_seconds)
        identifier: Final = stdout.decode().strip()
        if process.returncode == 0 and not identifier:
            raise _RuntimeContainerMissing("runtime container identity is missing")
        if process.returncode != 0 or re.fullmatch(r"[a-f0-9]{12,64}", identifier) is None:
            raise ValueError("runtime container identity is missing or ambiguous")
        return identifier

    async def _require_runtime_volume(self, environment_id: UUID) -> None:
        identifier: Final = await self._runtime_container_id(environment_id)
        process: Final = await self._runner(
            ("docker", "inspect", "--type", "container", "--format",
             '{{range .Mounts}}{{if eq .Destination "/data"}}{{.Type}}|{{.Name}}{{end}}{{end}}', identifier),
            self._docker_environment(),
        )
        stdout, _stderr = await communicate_with_timeout(process, self._settings.docker_command_timeout_seconds)
        if process.returncode != 0 or stdout.decode().strip() != "volume|" + data_volume_name(environment_id):
            raise ValueError("runtime must retain the original card data volume")

    async def _inspect_image_id(self, kind: str, reference: str) -> str:
        process: Final = await self._runner(
            ("docker", "inspect", "--type", kind, "--format", "{{.Image}}" if kind == "container" else "{{.Id}}", reference),
            self._docker_environment(),
        )
        stdout, _stderr = await communicate_with_timeout(process, self._settings.docker_command_timeout_seconds)
        image_id: Final = stdout.decode().strip()
        if process.returncode != 0 or re.fullmatch(r"sha256:[a-f0-9]{64}", image_id) is None:
            raise ValueError("runtime image identity is unavailable")
        return image_id

    async def align_runtime_image(
        self, record: EnvironmentRecord, *, verify: Callable[[EnvironmentRecord], Awaitable[None]]
    ) -> bool:
        if record.enabled or record.status is not EnvironmentStatus.DISABLED:
            raise ValueError("runtime update requires a disabled card")
        return await self._switch_runtime_image(record, verify=verify)

    async def rollout_runtime_image(
        self, record: EnvironmentRecord, directory: Path, *, verify: Callable[[EnvironmentRecord], Awaitable[None]]
    ) -> bool:
        """只供已安装持久门禁且已排空租约的显式发布编排调用。"""
        backup: Final = await asyncio.to_thread(_load_runtime_backup, directory)
        if EnvironmentRecord.model_validate_json((directory / "record.json").read_bytes()).id != record.id:
            raise ValueError("runtime backup belongs to another card")
        return await self._switch_runtime_image(
            record, verify=verify, backup=backup,
            original=(directory / "compose.yaml").read_text(encoding="utf-8"),
            image_archive=directory / "image.tar",
        )

    async def _switch_runtime_image(
        self, record: EnvironmentRecord, *, verify: Callable[[EnvironmentRecord], Awaitable[None]],
        backup: _RuntimeBackup | None = None, original: str | None = None, image_archive: Path | None = None,
    ) -> bool:
        if re.fullmatch(r"ghcr\.io/vvv-345/litellm-cliproxyapi@sha256:[0-9a-f]{64}", self._settings.cli_proxy_image) is None:
            raise ValueError("runtime update requires a published unified-package digest")
        compose_file: Final = self.environment_dir(record.id) / "compose.yaml"
        if not compose_file.is_file():
            raise ValueError("card compose file is missing")
        current: Final = compose_file.read_text(encoding="utf-8")
        desired: Final = _replace_compose_service_image(current, self._settings.cli_proxy_image)
        try:
            before_image = await self._runtime_image_id(record.id)
        except _RuntimeContainerMissing:
            if backup is None:
                raise
            before_image = None
        running: Final = before_image is not None and await self._is_running(record.id)
        restore_compose: Final = current if original is None else original
        restore_image: Final = backup.image_id if backup is not None else before_image
        assert restore_image is not None
        restore_running: Final = running if backup is None else backup.running
        _write_private_bytes(compose_file, desired.encode())
        try:
            await self._compose(record.id, "pull", "cli-proxy-api")
            target_image: Final = await self._inspect_image_id("image", self._settings.cli_proxy_image)
            changed: Final = before_image != target_image or _compose_service_image(current) != self._settings.cli_proxy_image
            if before_image != target_image or not running:
                await self._compose(record.id, "up", "-d", "--pull", "never", "--no-deps", "cli-proxy-api")
            if await self._runtime_image_id(record.id) != target_image:
                raise ValueError("running card image differs from the release digest")
            await self._require_runtime_volume(record.id)
            await verify(record)
            if not restore_running:
                await self.set_running(record, False)
        except (Exception, asyncio.CancelledError):
            # 只回退实际旧镜像与运行状态，不用备份卷覆盖可能已经轮换的新凭据。
            _write_private_bytes(compose_file, _replace_compose_service_image(restore_compose, restore_image).encode())
            if image_archive is not None:
                await asyncio.shield(self._load_runtime_image(image_archive))
            try:
                current_image = await self._runtime_image_id(record.id)
            except _RuntimeContainerMissing:
                current_image = None
            if current_image != restore_image or await self._is_running(record.id) != restore_running:
                await asyncio.shield(self._restore_runtime(record, restore_running))
            if await self._runtime_image_id(record.id) != restore_image or await self._is_running(record.id) != restore_running:
                raise ValueError("runtime image rollback could not be verified") from None
            await self._require_runtime_volume(record.id)
            _write_private_bytes(compose_file, restore_compose.encode())
            raise
        return changed

    async def _load_runtime_image(self, archive: Path) -> None:
        process: Final = await self._runner(
            ("docker", "image", "load", "--input", str(archive)), self._docker_environment(),
        )
        _stdout, _stderr = await communicate_with_timeout(process, self._settings.docker_command_timeout_seconds)
        if process.returncode != 0:
            raise ValueError("runtime image archive could not be loaded for rollback")

    async def _restore_runtime(self, record: EnvironmentRecord, running: bool) -> None:
        await self._compose(record.id, "up", "-d", "--pull", "never", "--no-deps", "cli-proxy-api")
        if not running:
            await self.set_running(record, False)

    async def _is_running(self, environment_id: UUID) -> bool:
        compose_file: Final = self.environment_dir(environment_id) / "compose.yaml"
        process: Final = await self._runner(
            (
                "docker", "compose", "--project-name", f"account-pool-{environment_id.hex}",
                "--file", str(compose_file), "ps", "--all", "--format", "{{.State}}", "cli-proxy-api",
            ),
            self._docker_environment(),
        )
        stdout, stderr = await communicate_with_timeout(process, self._settings.docker_command_timeout_seconds)
        state: Final = stdout.decode("utf-8", errors="replace").strip()
        if process.returncode != 0 or state not in {"running", "exited", "created"}:
            raise RuntimeError("card runtime state must be running, exited or created before maintenance")
        return state == "running"

    async def write_volume_files(
        self,
        environment_id: UUID,
        image: str,
        script: str,
        stdin_content: str,
        *,
        user: str | None = None,
    ) -> None:
        """在一次性容器里执行 script，通过 stdin 传入敏感内容，避免拼进命令行参数。"""
        volume: Final = data_volume_name(environment_id)
        arguments: Final = (
            "docker",
            "run",
            "--rm",
            "--name",
            f"account-pool-{environment_id.hex}-seed",
            "--network",
            "none",
            "--user",
            user or self._settings.cli_proxy_user,
            "--interactive",
            "--entrypoint",
            "sh",
            "-v",
            f"{volume}:/data:rw",
            image,
            "-c",
            script,
        )
        process: Final = await self._runner(arguments, self._docker_environment())
        try:
            await asyncio.wait_for(
                self._write_stdin(process, stdin_content),
                timeout=self._settings.docker_command_timeout_seconds,
            )
        except (TimeoutError, RuntimeError) as error:
            process.kill()
            raise RuntimeError(f"failed to write {volume} seed files: {error}") from error
        stdout, stderr = await communicate_with_timeout(process, self._settings.docker_command_timeout_seconds)
        if process.returncode != 0:
            detail: Final = (
                stderr.decode("utf-8", errors="replace").strip() or stdout.decode("utf-8", errors="replace").strip()
            )
            raise RuntimeError(f"failed to write {volume} seed files: {detail[:500]}")

    async def restart(self, environment_id: UUID) -> None:
        await self._compose(environment_id, "restart")

    async def start_oauth_browser(
        self,
        session: OAuthBrowserSession,
        *,
        proxy_url: str,
        authorization_url: str,
        callback_token: str,
        callback_port: int,
        callback_path: str,
        automation: OAuthBrowserAutomation | None = None,
    ) -> None:
        compose: Final = render_oauth_browser_compose(
            session,
            self._settings,
            proxy_url=proxy_url,
            authorization_url=authorization_url,
            callback_token=callback_token,
            callback_port=callback_port,
            callback_path=callback_path,
            automation=automation,
        )
        directory: Final = self.oauth_browser_dir(session.id)
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        _write_private(directory / "compose.yaml", compose)
        try:
            await self._record_browser(session, ManagerDiagnostic(step="compose", state="started"))
            await self._compose_at(
                f"account-pool-oauth-browser-{session.id.hex}",
                directory,
                "up",
                "-d",
                "--wait",
                "--wait-timeout",
                str(OAUTH_BROWSER_WAIT_TIMEOUT_SECONDS),
                "--pull",
                "never",
                "--remove-orphans",
                timeout_seconds=OAUTH_BROWSER_COMMAND_TIMEOUT_SECONDS,
            )
        except BaseException as error:
            reason: Final = (
                "cancelled" if isinstance(error, asyncio.CancelledError)
                else "docker_timeout" if isinstance(error.__cause__, TimeoutError)
                else "compose_failed"
            )
            _LOGGER.warning("OAuth browser startup failed session=%s reason=%s", session.id, reason)
            try:
                if isinstance(error, Exception):
                    await self._record_browser(session, ManagerDiagnostic(
                        step="compose", state="failed", reason="docker_timeout" if reason == "docker_timeout" else "compose_failed",
                    ))
                    await self._log_oauth_browser_diagnostics(session, directory)
            finally:
                await asyncio.shield(self.remove_oauth_browser(session.id))
            raise
        await self._record_browser(session, ManagerDiagnostic(step="compose", state="ready"))

    async def _record_browser(self, session: OAuthBrowserSession, diagnostic: ManagerDiagnostic) -> None:
        if self._record_diagnostic is not None:
            await self._record_diagnostic(session.environment_id, session.id, diagnostic)

    async def _log_oauth_browser_diagnostics(self, session: OAuthBrowserSession, directory: Path) -> None:
        session_id: Final = session.id
        for action in (
            ("ps", "--all", "--format", "json"),
            ("logs", "--no-color", "--no-log-prefix", "--tail", "30", "browser"),
        ):
            try:
                process: Final = await self._runner(
                    (
                        "docker",
                        "compose",
                        "--project-name",
                        f"account-pool-oauth-browser-{session_id.hex}",
                        "--file",
                        str(directory / "compose.yaml"),
                        *action,
                    ),
                    self._docker_environment(),
                )
                stdout, stderr = await communicate_with_timeout(process, 5)
                if process.returncode != 0:
                    _LOGGER.warning("OAuth browser diagnostics unavailable session=%s source=%s", session_id, action[0])
                    continue
                # 只接受固定字段与枚举，不能把容器原始日志、命令或环境变量转存到 Manager。
                lines: Final = (
                    line
                    for output in (stdout, stderr)
                    for line in output[:16_384].decode("utf-8", errors="replace").splitlines()[:30]
                )
                for line in lines:
                    try:
                        if action[0] == "ps":
                            parsed: Final = _BROWSER_STATES.validate_json(line)
                            states: Final = parsed if isinstance(parsed, tuple) else (parsed,)
                            for state in states[:3]:
                                _LOGGER.warning(
                                    "OAuth browser state session=%s %s", session_id, state.model_dump_json()
                                )
                        elif line.startswith("oauth_browser_startup "):
                            event: Final = _BrowserStartupEvent.model_validate_json(
                                line.removeprefix("oauth_browser_startup ")
                            )
                            _LOGGER.warning("OAuth browser stage session=%s %s", session_id, event.model_dump_json())
                            await self._record_browser(session, ManagerDiagnostic(
                                step=event.stage, state=event.status, reason=event.reason, duration_ms=event.elapsed_ms,
                            ))
                    except ValidationError:
                        continue
            except Exception:
                _LOGGER.warning("OAuth browser diagnostics unavailable session=%s source=%s", session_id, action[0])

    async def remove_oauth_browser(self, session_id: UUID) -> None:
        directory: Final = self.oauth_browser_dir(session_id)
        if not (directory / "compose.yaml").is_file():
            return
        await self._compose_at(
            f"account-pool-oauth-browser-{session_id.hex}",
            directory,
            "down",
            "--volumes",
            "--remove-orphans",
        )
        await asyncio.to_thread(_remove_environment_directory, directory, self._settings.data_root)

    async def oauth_worker_check(self, action: tuple[str, ...]) -> bytes:
        if action != ("self-check",) and not (
            len(action) in {2, 3} and action[0] == "generate-profile"
            and (re.fullmatch(BROWSER_LOCALE_PATTERN, action[1]) or re.fullmatch(r"[A-Z]{2}", action[1]))
            and (len(action) == 2 or action[2] in {"linux", "windows", "macos"})
        ):
            raise ValueError("unsupported worker check")
        image: Final = self._settings.oauth_browser_image
        if image is None or re.fullmatch(r"[^\s@]+@sha256:[a-f0-9]{64}", image) is None:
            raise ValueError("OAuth browser image must be pinned by sha256 digest")
        name: Final = f"account-pool-oauth-check-{uuid4().hex}"
        process: Final = await self._runner((
            "docker", "run", "--rm", "--pull=never", "--name", name, "--network", "none", "--read-only",
            "--user", "10001:10001", "--memory", "1g", "--cpus", "2", "--pids-limit", "256",
            "--shm-size", "256m", "--cap-drop", "ALL", "--security-opt", "no-new-privileges:true",
            "--tmpfs", "/tmp:rw,noexec,nosuid,size=384m", image, *action,
        ), self._docker_environment())
        try:
            stdout, stderr = await communicate_with_timeout(process, 90)
            if process.returncode != 0 or len(stdout) > 65_536:
                raise RuntimeError("isolated OAuth worker check failed")
            return stdout
        finally:
            # run 客户端超时或 Manager 重启不能留下自检容器，名称来自本次生成的 UUID。
            cleanup: Final = await self._runner(("docker", "rm", "--force", name), self._docker_environment())
            await communicate_with_timeout(cleanup, 15)

    async def _write_stdin(self, process: DockerProcess, stdin_content: str) -> None:
        stdin = process.stdin
        if stdin is None:
            raise RuntimeError("docker process stdin is unavailable")
        try:
            stdin.write(stdin_content.encode("utf-8"))
            await stdin.drain()
            stdin.close()
            await stdin.wait_closed()
        except (BrokenPipeError, ConnectionResetError, OSError) as error:
            raise RuntimeError("docker process closed stdin early") from error

    async def set_running(self, record: EnvironmentRecord, running: bool) -> None:
        command: Final = ("start",) if running else ("stop",)
        await self._compose(record.id, *command)

    async def remove(self, record: EnvironmentRecord) -> None:
        await self.remove_compose(record)
        await self.remove_directory(record.id)

    async def remove_compose(self, record: EnvironmentRecord) -> None:
        await self._disconnect_control_plane(record.id, self._settings.manager_container)
        await self._disconnect_control_plane(record.id, self._settings.gateway_container)
        await self._compose(record.id, "down", "--remove-orphans")
        await self._remove_legacy_network(f"account-pool-{record.id.hex}")
        await self._remove_data_volume(record.id)

    async def _remove_data_volume(self, environment_id: UUID) -> None:
        volume: Final = data_volume_name(environment_id)
        process: Final = await self._runner(
            ("docker", "volume", "rm", "--force", volume),
            self._docker_environment(),
        )
        stdout, stderr = await communicate_with_timeout(process, self._settings.docker_command_timeout_seconds)
        detail: Final = (
            stderr.decode("utf-8", errors="replace").strip() or stdout.decode("utf-8", errors="replace").strip()
        )
        absent: Final = "no such volume" in detail.lower()
        if process.returncode != 0 and not absent:
            raise RuntimeError(f"failed to remove {volume}: {detail[:500]}")

    async def remove_legacy(self, project_name: str, directory: Path) -> None:
        _validate_project_directory(project_name, directory, self._settings.data_root)
        slug: Final = project_name.removeprefix("account-pool-")
        await self._disconnect_control_plane_by_network(slug)
        await self._compose_at(project_name, directory, "down", "--remove-orphans")
        await self._remove_legacy_network(f"account-pool-{slug}")
        _remove_environment_directory(directory, self._settings.data_root)

    async def remove_directory(self, environment_id: UUID) -> None:
        await asyncio.to_thread(
            _remove_environment_directory,
            self.environment_dir(environment_id),
            self._settings.data_root,
        )

    async def _connect_control_plane(self, environment_id: UUID, container: str) -> None:
        await self._connect_network(f"account-pool-{environment_id.hex}", container)

    async def _connect_network(self, network: str, container: str) -> None:
        process: Final = await self._runner(
            ("docker", "network", "connect", "--gw-priority=-1", network, container), self._docker_environment()
        )
        stdout, stderr = await communicate_with_timeout(process, self._settings.docker_command_timeout_seconds)
        detail: Final = (
            stderr.decode("utf-8", errors="replace").strip() or stdout.decode("utf-8", errors="replace").strip()
        )
        already_connected: Final = "already exists in network" in detail.lower()
        if process.returncode != 0 and not already_connected:
            raise RuntimeError(f"failed to attach {container} to {network}: {detail[:500]}")

    async def _remove_legacy_network(self, network: str) -> None:
        if network == self._settings.runtime_network:
            return
        process: Final = await self._runner(("docker", "network", "rm", network), self._docker_environment())
        stdout, stderr = await communicate_with_timeout(process, self._settings.docker_command_timeout_seconds)
        detail: Final = (
            stderr.decode("utf-8", errors="replace").strip() or stdout.decode("utf-8", errors="replace").strip()
        )
        ignorable: Final = (
            "not found" in detail.lower()
            or "no such network" in detail.lower()
            or "has active endpoints" in detail.lower()
        )
        if process.returncode != 0 and not ignorable:
            raise RuntimeError(f"failed to remove legacy network {network}: {detail[:500]}")

    async def _disconnect_control_plane(self, environment_id: UUID, container: str) -> None:
        network: Final = f"account-pool-{environment_id.hex}"
        process: Final = await self._runner(
            ("docker", "network", "disconnect", network, container), self._docker_environment()
        )
        stdout, stderr = await communicate_with_timeout(process, self._settings.docker_command_timeout_seconds)
        detail: Final = (
            stderr.decode("utf-8", errors="replace").strip() or stdout.decode("utf-8", errors="replace").strip()
        )
        absent: Final = (
            "is not connected" in detail.lower()
            or "no such container" in detail.lower()
            or re.search(r"network \S+ not found", detail, re.IGNORECASE) is not None
        )
        if process.returncode != 0 and not absent:
            raise RuntimeError(f"failed to detach {container} from {network}: {detail[:500]}")

    async def _compose(self, environment_id: UUID, *arguments: str) -> None:
        compose_file: Final = self.environment_dir(environment_id) / "compose.yaml"
        await self._compose_at(f"account-pool-{environment_id.hex}", compose_file.parent, *arguments)

    async def _compose_at(
        self, project_name: str, environment_dir: Path, *arguments: str, timeout_seconds: float | None = None,
    ) -> None:
        compose_file: Final = environment_dir / "compose.yaml"
        if not compose_file.exists() and arguments and arguments[0] == "down":
            return
        process: Final = await self._runner(
            ("docker", "compose", "--project-name", project_name, "--file", str(compose_file), *arguments),
            self._docker_environment(),
        )
        stdout, stderr = await communicate_with_timeout(
            process, self._settings.docker_command_timeout_seconds if timeout_seconds is None else timeout_seconds,
        )
        if process.returncode != 0:
            detail: Final = (
                stderr.decode("utf-8", errors="replace").strip() or stdout.decode("utf-8", errors="replace").strip()
            )
            raise RuntimeError(f"docker compose failed: {detail[:500]}")

    def _docker_environment(self) -> dict[str, str]:
        # 子进程环境不能省略 PATH，否则 exec 找不到内嵌的 docker CLI。
        path: str | None = os.environ.get("PATH")
        if path is None:
            return {"DOCKER_HOST": self._settings.docker_host, "HOME": "/tmp"}
        return {"DOCKER_HOST": self._settings.docker_host, "HOME": "/tmp", "PATH": path}

    async def _disconnect_control_plane_by_network(self, slug: str) -> None:
        if not re.fullmatch(r"[0-9a-f]{32}", slug):
            raise ValueError("invalid account pool project name")
        await self._disconnect_control_plane(UUID(hex=slug), self._settings.manager_container)
        await self._disconnect_control_plane(UUID(hex=slug), self._settings.gateway_container)


@dataclass(frozen=True, slots=True)
class _RuntimeBackup:
    image_id: str
    running: bool
    state: str
    hashes: tuple[tuple[str, str], ...]


_RUNTIME_BACKUP: Final = TypeAdapter(_RuntimeBackup)


async def _save_backup_archive(process: DockerProcess, path: Path, timeout: float) -> str:
    pending: Final = path.with_name("." + path.name + "." + uuid4().hex + ".tmp")
    digest: Final = hashlib.sha256()

    async def drain(reader: asyncio.StreamReader) -> None:
        while await reader.read(65536):
            pass

    try:
        with os.fdopen(os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as out:
            if isinstance(process, asyncio.subprocess.Process) and process.stdout is not None:
                async with asyncio.timeout(timeout):
                    async with asyncio.TaskGroup() as group:
                        if process.stderr is not None:
                            group.create_task(drain(process.stderr))
                        while chunk := await process.stdout.read(1024 * 1024):
                            out.write(chunk)
                            digest.update(chunk)
                    await process.wait()
            else:
                data, _ = await communicate_with_timeout(process, timeout)
                out.write(data)
                digest.update(data)
        if process.returncode != 0:
            raise ValueError(f"runtime {path.stem} backup failed")
        with tarfile.open(pending, mode="r:") as archive:
            if path.name == "image.tar":
                archive.getmember("manifest.json")
            elif not archive.getmembers():
                raise ValueError("runtime volume backup is empty")
        pending.replace(path)
        return digest.hexdigest()
    except BaseException:
        if process.returncode is None:
            with suppress(ProcessLookupError):
                process.kill()
            try:
                await asyncio.wait_for(process.communicate(), _SUBPROCESS_CLEANUP_WAIT_SECONDS)
            except (OSError, TimeoutError) as error:
                _LOGGER.warning("Runtime backup process cleanup failed: %s", type(error).__name__)
        raise
    finally:
        pending.unlink(missing_ok=True)


def _file_sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _load_runtime_backup(directory: Path) -> _RuntimeBackup:
    backup: Final = _RUNTIME_BACKUP.validate_json((directory / "manifest.json").read_bytes())
    if ({name for name, _digest in backup.hashes} != {"compose.yaml", "record.json", "data.tar", "image.tar"}
            or re.fullmatch(r"sha256:[a-f0-9]{64}", backup.image_id) is None
            or any((directory / name).is_symlink()
                   or _file_sha256(directory / name) != digest
                   for name, digest in backup.hashes)):
        raise ValueError("runtime backup checksum mismatch")
    return backup


def _write_private_bytes(path: Path, content: bytes) -> None:
    pending: Final = path.with_name(path.name + "." + uuid4().hex)
    with os.fdopen(os.open(pending, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as stream:
        stream.write(content)
    pending.replace(path)


class _ComposeService(BaseModel):
    model_config = ConfigDict(frozen=True, extra="allow")

    image: str


class _ComposeDocument(BaseModel):
    model_config = ConfigDict(frozen=True, extra="allow")

    services: dict[str, _ComposeService]


def _compose_service_image(content: str) -> str:
    document: Final = TypeAdapter(_ComposeDocument).validate_python(yaml.safe_load(content))
    service: Final = document.services.get("cli-proxy-api")
    if service is None or not service.image.strip():
        raise ValueError("cli proxy compose image is missing")
    return service.image


def _replace_compose_service_image(content: str, image: str) -> str:
    node = yaml.compose(content)
    for key in ("services", "cli-proxy-api", "image"):
        if not isinstance(node, yaml.MappingNode):
            raise ValueError("cli proxy compose image is missing")
        node = next((value for name, value in node.value if name.value == key), None)
    if not isinstance(node, yaml.ScalarNode):
        raise ValueError("cli proxy compose image is missing")
    return content[: node.start_mark.index] + image + content[node.end_mark.index :]


def _write_private(path: Path, content: str) -> None:
    _write_private_bytes(path, content.replace("\r\n", "\n").encode("utf-8"))


async def communicate_with_timeout(process: DockerProcess, timeout_seconds: float) -> tuple[bytes, bytes]:
    try:
        return await asyncio.wait_for(process.communicate(), timeout=timeout_seconds)
    except TimeoutError as error:
        process.kill()
        await process.communicate()
        raise RuntimeError("Docker command timed out") from error
    except asyncio.CancelledError:
        if process.returncode is None:
            process.kill()
        await process.communicate()
        raise


def _remove_environment_directory(environment_dir: Path, data_root: Path) -> None:
    root: Final = data_root.resolve()
    target: Final = environment_dir.resolve()
    if target.parent != root or target.name == "":
        raise RuntimeError("refusing to remove an environment directory outside the configured data root")
    if target.is_symlink():
        target.unlink()
    elif target.exists():
        shutil.rmtree(target)


def _validate_project_directory(project_name: str, environment_dir: Path, data_root: Path) -> None:
    if not re.fullmatch(r"account-pool-[0-9a-f]{32}", project_name):
        raise ValueError("invalid account pool project name")
    root: Final = data_root.resolve()
    target: Final = environment_dir.resolve()
    if target.parent != root or target.name != project_name.removeprefix("account-pool-"):
        raise ValueError("project name and environment directory do not match")
