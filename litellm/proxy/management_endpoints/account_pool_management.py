"""本模块代理卡片凭据、策略和日志接口，复用统一传输及管理员权限检查。"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from typing import Annotated, Final, Literal, TypeVar
from urllib.parse import quote, urlencode
from uuid import UUID

import httpx
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Response
from pydantic import TypeAdapter

from litellm.proxy._types import UserAPIKeyAuth
from litellm.proxy.auth.user_api_key_auth import user_api_key_auth
from litellm.proxy.management_endpoints.account_pool_management_models import (
    AccountPoolCredential,
    AccountPoolCredentialDeleteRequest,
    AccountPoolCredentialMutationResult,
    AccountPoolCredentialRequest,
    AccountPoolLogClearResult,
    AccountPoolPluginManifest,
    AccountPoolPluginRecord,
    AccountPoolSettingsHistoryEntry,
    AccountPoolSettingsPreview,
    AccountPoolSettingsRollbackRequest,
    AccountPoolSettingsUpdate,
    AccountPoolSettingsView,
    BatchJob,
    BatchRequest,
    ManagerLogPage,
    ManagerLogQuery,
    PolicyUpdate,
    PolicyView,
)

T = TypeVar("T")  # rebind-ok: TypeVar must remain unannotated for generic type recognition
ManagementRequest = Callable[
    [Literal["GET", "POST", "PUT", "DELETE", "PATCH"], str, bytes | None], Awaitable[httpx.Response]
]


_GENERIC_POOL_ERROR: Final = "Account pool operation failed; refresh and retry"
_DETAIL_LIMIT: Final = 400
_PLUGIN_ID_RE: Final = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def validate_plugin_id(plugin_id: str) -> str:
    if _PLUGIN_ID_RE.fullmatch(plugin_id) is None or ".." in plugin_id:
        raise HTTPException(status_code=400, detail="Invalid plugin ID")
    return quote(plugin_id, safe="._-")


def _operator_detail(content: bytes) -> str:
    try:
        payload: Final = TypeAdapter(dict[str, object]).validate_json(content)
    except ValueError:
        return _GENERIC_POOL_ERROR
    detail: Final = payload.get("detail")
    if not isinstance(detail, str):
        return _GENERIC_POOL_ERROR
    text: Final = " ".join(detail.split())
    if not text or len(text) > _DETAIL_LIMIT or "Bearer " in text or "sk-" in text:
        return _GENERIC_POOL_ERROR
    return text


def create_management_router(
    request_manager: ManagementRequest,
    require_admin: Callable[[UserAPIKeyAuth], None],
    on_change: Callable[[], Awaitable[None]] | None = None,
) -> APIRouter:
    def authorize(user: Annotated[UserAPIKeyAuth, Depends(user_api_key_auth)]) -> None:
        require_admin(user)

    router: Final = APIRouter(dependencies=[Depends(authorize)])

    async def call(
        method: Literal["GET", "POST", "PUT", "DELETE", "PATCH"], path: str, body: bytes | None = None
    ) -> bytes:
        response: Final = await request_manager(method, path, body)
        if response.is_error:
            if path.startswith("/api/manager-logs?"):
                raise HTTPException(response.status_code, _GENERIC_POOL_ERROR)
            raise HTTPException(response.status_code, _operator_detail(response.content))
        return response.content

    async def saved(payload: bytes, adapter: TypeAdapter[T]) -> T:
        result: Final = parse_response(payload, adapter)
        if on_change is not None:
            await on_change()
        return result

    async def manager_logs(query: Annotated[ManagerLogQuery, Query()], response: Response) -> ManagerLogPage:
        response.headers["Cache-Control"] = "no-store"
        params: Final = urlencode(query.model_dump(mode="json", exclude_none=True))
        return parse_response(await call("GET", f"/api/manager-logs?{params}"), TypeAdapter(ManagerLogPage))

    async def delete_manager_logs(
        older_than_days: Annotated[int, Query(ge=1, le=365)], response: Response,
    ) -> AccountPoolLogClearResult:
        response.headers["Cache-Control"] = "no-store"
        return parse_response(
            await call("DELETE", f"/api/manager-logs?older_than_days={older_than_days}"),
            TypeAdapter(AccountPoolLogClearResult),
        )

    router.add_api_route("/manager-logs", manager_logs, methods=["GET"])
    router.add_api_route("/manager-logs", delete_manager_logs, methods=["DELETE"])

    @router.get("/credentials", response_model=tuple[AccountPoolCredential, ...])
    @router.get("/auth-files", response_model=tuple[AccountPoolCredential, ...])
    async def credentials() -> tuple[AccountPoolCredential, ...]:
        return parse_response(await call("GET", "/api/auth-files"), TypeAdapter(tuple[AccountPoolCredential, ...]))

    @router.post("/environments/{card_id}/credentials")
    async def add_credential(
        card_id: UUID, request: AccountPoolCredentialRequest
    ) -> AccountPoolCredentialMutationResult:
        return parse_response(
            await call("POST", f"/api/environments/{card_id}/credentials", request.model_dump_json().encode()),
            TypeAdapter(AccountPoolCredentialMutationResult),
        )

    @router.delete("/environments/{card_id}/credentials")
    async def delete_credential(
        card_id: UUID, request: AccountPoolCredentialDeleteRequest
    ) -> AccountPoolCredentialMutationResult:
        return parse_response(
            await call("DELETE", f"/api/environments/{card_id}/credentials", request.model_dump_json().encode()),
            TypeAdapter(AccountPoolCredentialMutationResult),
        )

    @router.get("/plugins", response_model=tuple[AccountPoolPluginRecord, ...])
    async def plugins() -> tuple[AccountPoolPluginRecord, ...]:
        return parse_response(await call("GET", "/api/plugins"), TypeAdapter(tuple[AccountPoolPluginRecord, ...]))

    @router.get("/plugin-store", response_model=tuple[AccountPoolPluginManifest, ...])
    async def plugin_store() -> tuple[AccountPoolPluginManifest, ...]:
        return parse_response(
            await call("GET", "/api/plugin-store"), TypeAdapter(tuple[AccountPoolPluginManifest, ...])
        )

    @router.post("/plugins", response_model=AccountPoolPluginRecord)
    async def install_plugin(manifest: AccountPoolPluginManifest) -> AccountPoolPluginRecord:
        return parse_response(
            await call("POST", "/api/plugins", manifest.model_dump_json().encode()),
            TypeAdapter(AccountPoolPluginRecord),
        )

    @router.post("/plugins/{plugin_id}/enable", response_model=AccountPoolPluginRecord)
    async def enable_plugin(plugin_id: str) -> AccountPoolPluginRecord:
        encoded: Final = validate_plugin_id(plugin_id)
        return parse_response(
            await call("POST", f"/api/plugins/{encoded}/enable"), TypeAdapter(AccountPoolPluginRecord)
        )

    @router.post("/plugins/{plugin_id}/disable", response_model=AccountPoolPluginRecord)
    async def disable_plugin(plugin_id: str) -> AccountPoolPluginRecord:
        encoded: Final = validate_plugin_id(plugin_id)
        return parse_response(
            await call("POST", f"/api/plugins/{encoded}/disable"), TypeAdapter(AccountPoolPluginRecord)
        )

    @router.delete("/plugins/{plugin_id}", status_code=204)
    async def uninstall_plugin(plugin_id: str) -> None:
        encoded: Final = validate_plugin_id(plugin_id)
        await call("DELETE", f"/api/plugins/{encoded}")

    @router.get("/environments/{card_id}/policy")
    async def get_policy(card_id: UUID) -> PolicyView:
        return parse_response(await call("GET", f"/api/environments/{card_id}/policy"), TypeAdapter(PolicyView))

    @router.get("/policies")
    async def list_policies() -> tuple[PolicyView, ...]:
        return parse_response(await call("GET", "/api/policies"), TypeAdapter(tuple[PolicyView, ...]))

    @router.put("/environments/{card_id}/policy")
    async def save_policy(card_id: UUID, request: PolicyUpdate) -> PolicyView:
        return await saved(
            await call("PUT", f"/api/environments/{card_id}/policy", request.model_dump_json().encode()),
            TypeAdapter(PolicyView),
        )

    @router.delete("/environments/{card_id}/policy")
    async def reset_policy(card_id: UUID) -> PolicyView:
        return await saved(
            await call("DELETE", f"/api/environments/{card_id}/policy"),
            TypeAdapter(PolicyView),
        )

    @router.get("/settings/history")
    async def settings_history() -> tuple[AccountPoolSettingsHistoryEntry, ...]:
        return parse_response(
            await call("GET", "/api/settings/history"), TypeAdapter(tuple[AccountPoolSettingsHistoryEntry, ...])
        )

    @router.post("/settings/preview")
    async def preview_settings(request: AccountPoolSettingsUpdate) -> AccountPoolSettingsPreview:
        return parse_response(
            await call("POST", "/api/settings/preview", request.model_dump_json().encode()),
            TypeAdapter(AccountPoolSettingsPreview),
        )

    @router.post("/settings/rollback")
    async def rollback_settings(request: AccountPoolSettingsRollbackRequest) -> AccountPoolSettingsView:
        return await saved(
            await call("POST", "/api/settings/rollback", request.model_dump_json().encode()),
            TypeAdapter(AccountPoolSettingsView),
        )

    @router.post("/batches", response_model=BatchJob, status_code=202)
    async def submit_batch(request: BatchRequest, response: Response, background_tasks: BackgroundTasks) -> BatchJob:
        response.headers["Cache-Control"] = "no-store"
        job: Final = parse_response(
            await call("POST", "/api/batches", request.model_dump_json().encode()), TypeAdapter(BatchJob)
        )
        if on_change is not None:
            background_tasks.add_task(on_change)
        return job

    @router.get("/batches", response_model=tuple[BatchJob, ...])
    async def list_batches(response: Response) -> tuple[BatchJob, ...]:
        response.headers["Cache-Control"] = "no-store"
        return parse_response(await call("GET", "/api/batches"), TypeAdapter(tuple[BatchJob, ...]))

    @router.get("/batches/{job_id}", response_model=BatchJob)
    async def get_batch(job_id: UUID, response: Response) -> BatchJob:
        response.headers["Cache-Control"] = "no-store"
        return parse_response(await call("GET", f"/api/batches/{job_id}"), TypeAdapter(BatchJob))

    return router


def parse_response(payload: bytes, adapter: TypeAdapter[T]) -> T:
    try:
        return adapter.validate_json(payload)
    except ValueError as error:
        raise HTTPException(502, "Account Pool Manager returned an invalid response") from error
