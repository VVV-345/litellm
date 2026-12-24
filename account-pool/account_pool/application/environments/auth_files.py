"""编排认证文件上传与替换，共用凭据所有权、环境锁和配置恢复。"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Final
from uuid import UUID

from account_pool.application.environments.contracts import (
    AUTHORIZATION_COMPLETE_STATUSES as _AUTHORIZATION_COMPLETE_STATUSES,
)
from account_pool.application.environments.contracts import (
    ApplyAndPersistConfigurationOperation,
    ChannelOperation,
    GatewayEnvironmentOperation,
    LockForOperation,
    LogEventOperation,
    RefreshIfNeededOperation,
    WaitForDirectCredentialOperation,
)
from account_pool.channels.openai_compatible import OpenAICompatibleChannel
from account_pool.config import validate_proxy_profile_url
from account_pool.credential_import import normalize_auth_file
from account_pool.credential_ownership import CredentialConflict, CredentialOwnership, credential_identity
from account_pool.domain import (
    ChannelKind,
    EnvironmentRecord,
    EnvironmentStatus,
    EnvironmentView,
    QuotaSnapshot,
    configuration_from_record,
    configured_models,
    to_view,
    uses_codex_model_catalog,
    utc_now,
)
from account_pool.ports import (
    CLIProxyClient,
    EnvironmentRepository,
    ProxyProfileRepository,
)
from account_pool.shared.error_safety import safe_error as _safe_error
from account_pool.shared.result import Failure, FailureCode, Result, Success
from account_pool.shared.secrets import EnvironmentSecretDeriver


@dataclass(frozen=True, slots=True)
class EnvironmentAuthFiles:
    _apply_and_persist_configuration: ApplyAndPersistConfigurationOperation
    _channel: ChannelOperation
    _cli_proxy: CLIProxyClient
    _gateway_environment: GatewayEnvironmentOperation
    _lock_for: LockForOperation
    _log_event: LogEventOperation
    _ownership: CredentialOwnership
    _refresh_if_needed: RefreshIfNeededOperation
    _repository: EnvironmentRepository
    _proxy_profiles: ProxyProfileRepository
    _secrets: EnvironmentSecretDeriver
    _wait_for_direct_credential: WaitForDirectCredentialOperation

    async def upload_auth_file(
        self, environment_id: UUID, filename: str, content: bytes, content_type: str | None, *, replace: bool = False
    ) -> Result[EnvironmentView]:
        lock: Final = await self._lock_for(environment_id)
        async with lock, self._ownership.operation(environment_id):
            record: Final = await self._repository.get(environment_id)
            if record is None:
                return Failure(FailureCode.NOT_FOUND, "environment not found")
            if record.oauth_automation_operation is not None:
                return Failure(FailureCode.CONFLICT, "卡片正由授权自动化独占，请先取消任务")
            if record.channel is not ChannelKind.CLIPROXYAPI:
                return Failure(FailureCode.INVALID, "auth files are supported by CLIProxyAPI cards only")
            if record.status is EnvironmentStatus.DELETING:
                return Failure(FailureCode.CONFLICT, "environment is being deleted")
            if not replace and (record.auth_file_name is not None or record.credential_fingerprints):
                return Failure(
                    FailureCode.CONFLICT, "该卡片已有凭证，一张卡片只能绑定一个凭证。如需替换，请使用“更换文件”"
                )
            try:
                normalized: Final = normalize_auth_file(content, record.supplier.value)
                identity: Final = credential_identity(normalized, record.supplier.value, self._secrets)
                await self._ownership.claim(record.id, identity.fingerprints)
            except CredentialConflict as error:
                return Failure(FailureCode.CONFLICT, str(error))
            blocked: Final = record.model_copy(
                update={
                    "version": record.version + 1,
                    "status": EnvironmentStatus.AWAITING_AUTHORIZATION,
                    "desired_state": EnvironmentStatus.AWAITING_AUTHORIZATION,
                    "configuration_pending": False,
                    "oauth_state": None,
                    "oauth_provider_state": None,
                    "oauth_expires_at": None,
                    "oauth_state_signature": None,
                    "oauth_state_consumed_at": None,
                    "oauth_authorization_url": None,
                    "authorization_user_code": None,
                    "updated_at": utc_now(),
                }
            )
            claimed_upload: Final = await self._repository.save_if_version(blocked, record.version)
            if claimed_upload is None:
                return Failure(FailureCode.CONFLICT, "environment was changed by another request")
            normalized_filename: Final = (
                filename if filename.lower().endswith(".json") else filename.rsplit(".", 1)[0] + ".json"
            )
            return await self.upload_auth_file_locked(
                claimed_upload, normalized_filename, normalized, "application/json",
                record.oauth_provider_state or record.oauth_state,
            )

    async def upload_auth_file_locked(
        self,
        record: EnvironmentRecord,
        filename: str,
        content: bytes,
        content_type: str | None,
        pending_state: str | None,
    ) -> Result[EnvironmentView]:
        if record.oauth_automation_operation is not None:
            return Failure(FailureCode.CONFLICT, "卡片正由授权自动化独占，请先取消任务")
        channel: Final = self._channel(record)
        try:
            if pending_state is not None:
                await channel.cancel_oauth_session(record, pending_state)
            await self._cli_proxy.upload_auth_file(record, filename, content, content_type)
            identity: Final = credential_identity(content, record.supplier.value, self._secrets)
            uploaded: Final = record.model_copy(
                update={
                    "auth_file_name": filename,
                    "credential_fingerprints": identity.fingerprints,
                    "credential_email": identity.email,
                    "credential_account_id": identity.account_id,
                }
            )
            observed: Final = await self._wait_for_direct_credential(channel, uploaded)
        except Exception as error:
            failed: Final = record.model_copy(
                update={
                    "version": record.version + 1,
                    "status": EnvironmentStatus.ERROR,
                    "desired_state": EnvironmentStatus.ERROR,
                    "auth_file_name": filename,
                    "credential_fingerprints": (),
                    "credential_email": None,
                    "credential_account_id": None,
                    "last_error": "认证文件替换或验证失败，卡片已停止接单，请重试上传或删除",
                    "updated_at": utc_now(),
                }
            )
            await self._repository.save_if_version(failed, record.version)
            await self._ownership.retain(record.id)
            await self._log_event(record, "authentication", error)
            return Failure(FailureCode.UPSTREAM, f"auth file validation failed: {_safe_error(error)}")
        completed: Final = observed.model_copy(
            update={
                "version": record.version + 1,
                "desired_state": observed.status,
                "oauth_state": None,
                "oauth_expires_at": None,
                "oauth_state_consumed_at": None,
                "oauth_state_signature": None,
                "oauth_provider_state": None,
                "oauth_authorization_url": None,
                "authorization_user_code": None,
                "last_error": None,
                "updated_at": utc_now(),
            }
        )
        initial_desired: Final = completed.desired_configuration or configuration_from_record(completed)
        first_catalog: Final = (
            not record.available_models and record.model_selection is None and not configured_models(record)
        )
        desired: Final = initial_desired.model_copy(update={
            "enabled_models": (
                configured_models(record)
                if uses_codex_model_catalog(record) and not first_catalog
                else completed.enabled_models
            ),
        })
        pending: Final = completed.model_copy(
            update={
                "configuration_pending": True,
                "desired_configuration_version": completed.desired_configuration_version + 1,
                "desired_configuration": desired,
                "configuration_last_error": None,
            }
        )
        claimed: Final = await self._repository.save_if_version(pending, record.version)
        if claimed is None:
            return Failure(FailureCode.CONFLICT, "environment was changed by another request")
        reconciled: Final = await self._apply_and_persist_configuration(claimed, desired)
        if isinstance(reconciled, Failure):
            return reconciled
        persisted: Final = await self._repository.get(record.id)
        if persisted is None or persisted.status not in _AUTHORIZATION_COMPLETE_STATUSES:
            return Failure(FailureCode.CONFLICT, "auth file validation did not reach a usable state")
        if persisted.configuration_pending:
            return Failure(FailureCode.CONFLICT, "auth file validation is still being reconciled")
        verified: Final = await self._repository.save_if_version(
            persisted.model_copy(update=MappingProxyType({
                "version": persisted.version + 1, "oauth_verification_pending": False,
                "oauth_model_check_deferred": False, "updated_at": utc_now(),
            })), persisted.version,
        ) if persisted.oauth_verification_pending else persisted
        if verified is None:
            return Failure(FailureCode.CONFLICT, "environment was changed while validating the credential")
        if verified.status is EnvironmentStatus.READY and not self._gateway_environment(verified).routable:
            return Failure(FailureCode.CONFLICT, "auth file validation is still being reconciled")
        await self._ownership.retain(record.id, verified.credential_fingerprints)
        await self._log_event(verified, "authentication", None)
        return Success(to_view(verified))

    async def download_auth_file(self, environment_id: UUID) -> Result[tuple[bytes, str, str]]:
        record: Final = await self._repository.get(environment_id)
        if record is None:
            return Failure(FailureCode.NOT_FOUND, "environment not found")
        if record.channel is not ChannelKind.CLIPROXYAPI or record.auth_file_name is None:
            return Failure(FailureCode.INVALID, "this card has no downloadable auth file")
        try:
            content, content_type = await self._cli_proxy.download_auth_file(record, record.auth_file_name)
        except Exception as error:
            await self._log_event(record, "authentication", error)
            return Failure(FailureCode.UPSTREAM, "auth file download failed")
        return Success((content, content_type, record.auth_file_name))

    async def delete_auth_file(self, environment_id: UUID) -> Result[EnvironmentView]:
        lock: Final = await self._lock_for(environment_id)
        async with lock, self._ownership.operation(environment_id):
            record: Final = await self._repository.get(environment_id)
            if record is None:
                return Failure(FailureCode.NOT_FOUND, "environment not found")
            if record.oauth_automation_operation is not None:
                return Failure(FailureCode.CONFLICT, "卡片正由授权自动化独占，请先取消任务")
            if record.channel is not ChannelKind.CLIPROXYAPI:
                return Failure(FailureCode.INVALID, "this card has no auth file")
            if record.status is EnvironmentStatus.DELETING:
                return Failure(FailureCode.CONFLICT, "environment is being deleted")
            blocked: Final = record.model_copy(
                update={
                    "version": record.version + 1,
                    "status": EnvironmentStatus.AWAITING_AUTHORIZATION,
                    "desired_state": EnvironmentStatus.AWAITING_AUTHORIZATION,
                    "configuration_pending": False,
                    "oauth_state": None,
                    "oauth_provider_state": None,
                    "oauth_expires_at": None,
                    "oauth_state_signature": None,
                    "oauth_state_consumed_at": None,
                    "oauth_authorization_url": None,
                    "authorization_user_code": None,
                    "available_models": (),
                    "model_selection": None,
                    "enabled_models": (),
                    "updated_at": utc_now(),
                }
            )
            saved: Final = await self._repository.save_if_version(blocked, record.version)
            if saved is None:
                return Failure(FailureCode.CONFLICT, "environment was changed by another request")
            try:
                state: Final = record.oauth_provider_state or record.oauth_state
                if state is not None:
                    await self._channel(record).cancel_oauth_session(record, state)
                await self._cli_proxy.delete_auth_file(saved, record.auth_file_name or "")
            except Exception as error:
                await self._log_event(saved, "authentication", error)
                return Failure(FailureCode.UPSTREAM, "认证文件清理失败，卡片已停止接单，请重试删除")
            cleared: Final = saved.model_copy(
                update={
                    "version": saved.version + 1,
                    "auth_file_name": None,
                    "auth_index": None,
                    "auth_file_disabled": False,
                    "quota": QuotaSnapshot(),
                    "model_quotas": (),
                    "cooldown_until": None,
                    "automatic_cooldown": False,
                    "model_cooldowns": (),
                    "credential_fingerprints": (),
                    "credential_email": None,
                    "credential_account_id": None,
                    "last_error": None,
                    "updated_at": utc_now(),
                }
            )
            completed: Final = await self._repository.save_if_version(
                cleared, saved.version, clear_model_cooldowns=True
            )
            if completed is None:
                return Failure(FailureCode.CONFLICT, "environment was changed while deleting the credential")
            await self._ownership.retain(record.id)
            return Success(to_view(completed))

    async def patch_auth_file_status(self, environment_id: UUID, disabled: bool) -> Result[EnvironmentView]:
        lock: Final = await self._lock_for(environment_id)
        async with lock, self._ownership.operation(environment_id):
            record: Final = await self._repository.get(environment_id)
            if record is None:
                return Failure(FailureCode.NOT_FOUND, "environment not found")
            if record.oauth_automation_operation is not None:
                return Failure(FailureCode.CONFLICT, "卡片正由授权自动化独占，请先取消任务")
            if record.channel is not ChannelKind.CLIPROXYAPI or record.auth_file_name is None:
                return Failure(FailureCode.INVALID, "this card has no auth file")
            if record.status is EnvironmentStatus.DELETING:
                return Failure(FailureCode.CONFLICT, "environment is being deleted")
            try:
                await self._cli_proxy.patch_auth_file_status(record, record.auth_file_name, record.auth_index, disabled)
            except Exception as error:
                await self._log_event(record, "authentication", error)
                return Failure(FailureCode.UPSTREAM, "auth file status update failed")
        refreshed: Final = await self._refresh_if_needed(record, credential_state_changed=True, wait_for_lock=True)
        return Success(to_view(refreshed))

    async def patch_auth_file_fields(
        self, environment_id: UUID, fields: Mapping[str, object]
    ) -> Result[EnvironmentView]:
        lock: Final = await self._lock_for(environment_id)
        async with lock, self._ownership.operation(environment_id):
            record: Final = await self._repository.get(environment_id)
            if record is None:
                return Failure(FailureCode.NOT_FOUND, "environment not found")
            if record.oauth_automation_operation is not None:
                return Failure(FailureCode.CONFLICT, "卡片正由授权自动化独占，请先取消任务")
            if record.channel is not ChannelKind.CLIPROXYAPI or record.auth_file_name is None:
                return Failure(FailureCode.INVALID, "this card has no auth file")
            if record.status is EnvironmentStatus.DELETING:
                return Failure(FailureCode.CONFLICT, "environment is being deleted")
            if not fields or not set(fields).issubset({"priority", "prefix", "proxy_url", "proxy_profile_id"}):
                return Failure(FailureCode.INVALID, "auth file fields are required")
            priority: Final = fields.get("priority", 0)
            prefix: Final = fields.get("prefix", "")
            if type(priority) is not int or not -2147483648 <= priority <= 2147483647:
                return Failure(FailureCode.INVALID, "priority must be a 32-bit integer")
            if not isinstance(prefix, str) or len(prefix) > 256:
                return Failure(FailureCode.INVALID, "prefix must be a string up to 256 characters")
            profile_id: Final = fields.get("proxy_profile_id")
            if "proxy_profile_id" in fields and (not isinstance(profile_id, str) or "proxy_url" in fields):
                return Failure(FailureCode.INVALID, "select one proxy profile only")
            selected_url: Final = (
                await self._proxy_profiles.get_url(profile_id) if isinstance(profile_id, str) and profile_id else ""
            )
            if selected_url is None:
                return Failure(FailureCode.INVALID, "selected proxy profile is unavailable")
            proxy_url: Final = selected_url if "proxy_profile_id" in fields else fields.get("proxy_url", "")
            if not isinstance(proxy_url, str):
                return Failure(FailureCode.INVALID, "proxy URL must be a string")
            try:
                validated_proxy_url: Final = validate_proxy_profile_url(proxy_url) if proxy_url else ""
            except ValueError:
                return Failure(FailureCode.INVALID, "selected proxy URL is invalid")
            updates: Final = {
                **{key: value for key, value in fields.items() if key not in {"proxy_profile_id", "proxy_url"}},
                **({"proxy_url": validated_proxy_url} if "proxy_profile_id" in fields or "proxy_url" in fields else {}),
            }
            try:
                await self._cli_proxy.patch_auth_file_fields(record, record.auth_file_name, updates)
            except Exception as error:
                await self._log_event(record, "authentication", error)
                return Failure(FailureCode.UPSTREAM, "auth file fields update failed")
        refreshed: Final = await self._refresh_if_needed(record, wait_for_lock=True)
        return Success(to_view(refreshed))

    async def get_auth_file_models(self, environment_id: UUID) -> Result[tuple[str, ...]]:
        record: Final = await self._repository.get(environment_id)
        if record is None:
            return Failure(FailureCode.NOT_FOUND, "environment not found")
        if record.channel is not ChannelKind.CLIPROXYAPI or record.auth_file_name is None:
            return Failure(FailureCode.INVALID, "this card has no auth file")
        try:
            return Success(await self._cli_proxy.get_auth_file_models(record, record.auth_file_name))
        except Exception as error:
            await self._log_event(record, "authentication", error)
            return Failure(FailureCode.UPSTREAM, "auth file model query failed")

    async def discover_model_catalog(self, environment_id: UUID) -> Result[tuple[str, ...]]:
        lock: Final = await self._lock_for(environment_id)
        async with lock, self._ownership.operation(environment_id):
            record: Final = await self._repository.get(environment_id)
            if record is None:
                return Failure(FailureCode.NOT_FOUND, "environment not found")
            channel: Final = self._channel(record) if record.channel is ChannelKind.OPENAI_COMPATIBLE else None
            if not isinstance(channel, OpenAICompatibleChannel) and (
                not uses_codex_model_catalog(record) or record.auth_file_name is None
            ):
                return Failure(FailureCode.INVALID, "card does not support model catalog discovery")
            if record.configuration_pending or record.oauth_automation_operation or record.status in (
                EnvironmentStatus.PROVISIONING, EnvironmentStatus.VALIDATING,
                EnvironmentStatus.AWAITING_AUTHORIZATION, EnvironmentStatus.DELETING,
            ):
                return Failure(FailureCode.CONFLICT, "card operation is in progress")
            try:
                models: Final = (
                    await channel.discover_model_catalog(record) if isinstance(channel, OpenAICompatibleChannel)
                    else await self._cli_proxy.discover_model_catalog(record, record.auth_file_name or "")
                )
            except Exception as error:
                await self._log_event(record, "configuration", error)
                return Failure(FailureCode.UPSTREAM, "upstream model catalog query failed")
            if models != record.available_models:
                # 只写目录；与正在编辑的配置共用锁，但不改勾选、版本、认证和额度。
                saved: Final = await self._repository.save_if_version(
                    record.model_copy(update={"available_models": models}), record.version,
                )
                if saved is None:
                    return Failure(FailureCode.CONFLICT, "environment was changed by another request")
            return Success(models)
