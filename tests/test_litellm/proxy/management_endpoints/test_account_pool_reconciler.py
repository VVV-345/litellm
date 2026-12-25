"""本文件验证号池环境到 LiteLLM Deployment 的确定性对账。"""

from __future__ import annotations

from dataclasses import replace
from typing import Final
from uuid import NAMESPACE_URL, uuid4, uuid5

import pytest

from litellm.proxy.management_endpoints.account_pool_reconciler import (
    GatewayEnvironment,
    ManagedDeployment,
    desired_deployments,
    reconcile,
)


def test_reconciler_status_reports_snapshot_age_and_staleness() -> None:
    from datetime import datetime, timedelta, timezone

    from litellm.proxy.management_endpoints.account_pool_reconciler import ReconcilerHealth

    health: Final = ReconcilerHealth()
    start: Final = datetime.now(timezone.utc)
    health.success(start)

    fresh: Final = health.status(30.0, start + timedelta(seconds=20))
    assert fresh.age_seconds == 20
    assert fresh.stale is False
    assert fresh.last_error is None

    stale: Final = health.status(30.0, start + timedelta(seconds=600))
    assert stale.stale is True

    health.failure(RuntimeError("manager unreachable"), start + timedelta(seconds=610))
    failed: Final = health.status(30.0, start + timedelta(seconds=620))
    assert failed.last_error == "manager unreachable"
    assert failed.last_failure_at is not None


@pytest.mark.parametrize(
    "raw,expected",
    [(None, 30.0), ("0", 5.0), ("30", 30.0), ("3600", 60.0), ("abc", 30.0), ("nan", 30.0)],
)
def test_reconcile_interval_stays_within_a_safe_range(raw: str | None, expected: float) -> None:
    from litellm.proxy.management_endpoints.account_pool_reconciler import _poll_interval

    assert _poll_interval(raw) == expected



class FakeGatewayClient:
    def __init__(self, environments: tuple[GatewayEnvironment, ...]) -> None:
        self.environments: Final = environments

    async def list_environments(self) -> tuple[GatewayEnvironment, ...]:
        return self.environments


class FakeDeploymentStore:
    def __init__(self, deployments: tuple[ManagedDeployment, ...]) -> None:
        self.deployments = {deployment.id: deployment for deployment in deployments}
        self.upserted: list[ManagedDeployment] = []
        self.deleted: tuple[str, ...] = ()
        self.reload_count = 0

    async def list_managed(self) -> tuple[ManagedDeployment, ...]:
        return tuple(self.deployments.values())

    async def upsert(self, deployment: ManagedDeployment) -> bool:
        self.deployments[deployment.id] = deployment
        self.upserted.append(deployment)
        return True

    async def delete(self, deployment_ids: tuple[str, ...]) -> bool:
        self.deleted = deployment_ids
        for deployment_id in deployment_ids:
            self.deployments.pop(deployment_id, None)
        return bool(deployment_ids)

    async def reload(self) -> None:
        self.reload_count += 1


def _environment(*, routable: bool, models: tuple[str, ...] = ("gpt-5",)) -> GatewayEnvironment:
    return GatewayEnvironment(
        id=uuid4(),
        policy_version=2,
        routable=routable,
        concurrency_limit=4,
        enabled_models=models,
        api_base="http://cliproxy.example:8317/v1",
        api_key="gateway-secret",
        custom_llm_provider="openai",
    )


def test_desired_deployments_keep_protocol_identity_stable() -> None:
    environment: Final = _environment(routable=True, models=("gpt-5", "gpt-4.1"))

    deployments: Final = desired_deployments((environment,))

    assert len(deployments) == 2
    for deployment in deployments:
        assert deployment.provider_model == f"openai/{deployment.model_name}"
        assert deployment.litellm_params["custom_llm_provider"] == "openai"
        assert deployment.id == str(
            uuid5(NAMESPACE_URL, f"litellm-account-pool:{environment.id.hex}:{deployment.model_name}")
        )
        assert deployment.model_info["managed_by"] == "account_pool"
        assert deployment.model_info["account_pool_environment_id"] == str(environment.id)
    assert [deployment.model_name for deployment in deployments] == ["gpt-5", "gpt-4.1"]


@pytest.mark.parametrize("interval", [0, 17])
def test_heartbeat_reaches_native_managed_deployment(interval):
    from litellm.proxy.common_utils.sse_keepalive import resolve_ttft_keepalive_interval

    environment = _environment(routable=True).model_copy(update={"sse_heartbeat_interval_seconds": interval})
    deployment = desired_deployments((environment,))[0]
    assert deployment.litellm_params["keepalive_seconds"] == interval
    assert deployment.litellm_params["allow_client_keepalive_override"] is False
    resolved = resolve_ttft_keepalive_interval(({"litellm_params": deployment.litellm_params},), 10)
    assert resolved == (None if interval == 0 else 17)


def test_non_routable_snapshots_keep_disabled_deployments() -> None:
    blocked: Final = _environment(routable=False, models=("gpt-5", "gpt-4.1"))

    deployments: Final = desired_deployments((blocked,))

    assert len(deployments) == 2
    assert all(deployment.blocked for deployment in deployments)


def test_zero_concurrency_limit_removes_litellm_parallel_request_limit() -> None:
    environment: Final = _environment(routable=True).model_copy(update={"concurrency_limit": 0})

    deployment: Final = desired_deployments((environment,))[0]

    assert deployment.max_parallel_requests is None
    assert deployment.litellm_params["max_parallel_requests"] is None


def test_public_aliases_reach_internal_gateway_without_upstream_secrets() -> None:
    environment = _environment(routable=True).model_copy(update={"public_models": ("my-model",)})
    deployment = desired_deployments((environment,))[0]
    assert deployment.model_name == "my-model"
    assert deployment.provider_model == "openai/my-model"
    assert deployment.api_base.endswith(f"/{environment.id}/v1")
    assert deployment.api_key != environment.api_key
    assert deployment.litellm_params["num_retries"] == 0


@pytest.mark.asyncio
async def test_reconcile_only_exposes_routable_models_and_removes_stale_deployments() -> None:
    environment: Final = _environment(routable=True, models=("gpt-5", "gpt-4.1"))
    disabled: Final = _environment(routable=False)
    stale: Final = ManagedDeployment(
        id="stale",
        environment_id=str(disabled.id),
        model_name="gpt-4o",
        provider_model="openai/gpt-4o",
        api_base="http://old/v1",
        api_key="old-secret",
        max_parallel_requests=1,
    )
    store: Final = FakeDeploymentStore((stale,))

    changed: Final = await reconcile(FakeGatewayClient((environment, disabled)), store)

    assert changed is True
    assert {deployment.model_name for deployment in store.upserted} == {"gpt-5", "gpt-4.1"}
    assert store.deleted == ("stale",)
    assert store.reload_count == 1
    assert all(deployment.max_parallel_requests == 4 for deployment in store.upserted)
    assert {
        deployment.model_info["account_pool_environment_id"] for deployment in store.upserted if not deployment.blocked
    } == {str(environment.id)}
    assert {deployment.litellm_params["max_parallel_requests"] for deployment in store.upserted} == {4}


@pytest.mark.asyncio
async def test_reconcile_is_idempotent_for_an_unchanged_snapshot() -> None:
    environment: Final = _environment(routable=True)
    first_store: Final = FakeDeploymentStore(())
    first_changed: Final = await reconcile(FakeGatewayClient((environment,)), first_store)
    second_store: Final = FakeDeploymentStore(tuple(first_store.deployments.values()))

    second_changed: Final = await reconcile(FakeGatewayClient((environment,)), second_store)

    assert first_changed is True
    assert second_changed is False
    assert second_store.upserted == []
    assert second_store.reload_count == 0


@pytest.mark.asyncio
async def test_quota_refresh_updates_selection_without_reloading_deployments():
    from litellm.proxy.management_endpoints.account_pool_native_routing import snapshots

    environment = GatewayEnvironment.model_validate(
        {
            **_environment(routable=True).model_dump(),
            "quota": {"plan_type": "plus", "windows": [{"remaining_percent": 0}]},
            "model_aliases": {"public": "actual"},
            "quota_reserve_percent": 10,
        }
    )
    store = FakeDeploymentStore(desired_deployments((environment,)))
    previous = snapshots.values
    try:
        assert await reconcile(FakeGatewayClient((environment,)), store) is False
        snapshot = snapshots.values[str(environment.id)]
        assert snapshot.quota.remaining_percent == 0
        assert snapshot.quota_reserve_percent == 10
        assert snapshot.policy_version == 2
        assert snapshot.model_aliases == {"public": "actual"}
        assert snapshot.plan_rank is not None
        assert store.reload_count == 0
        assert store.upserted == []
    finally:
        snapshots.replace(previous)


@pytest.mark.asyncio
async def test_reconcile_unblocks_a_managed_deployment_when_it_is_still_desired() -> None:
    environment: Final = _environment(routable=True)
    desired: Final = desired_deployments((environment,))[0]
    blocked: Final = replace(desired, blocked=True)
    store: Final = FakeDeploymentStore((blocked,))

    changed: Final = await reconcile(FakeGatewayClient((environment,)), store)

    assert changed is True
    assert store.upserted == [desired]
    assert store.reload_count == 1


@pytest.mark.asyncio
async def test_reconcile_refreshes_quota_switches_without_recreating_deployments():
    from litellm.proxy.management_endpoints.account_pool_native_routing import snapshots

    environment = _environment(routable=True)
    store = FakeDeploymentStore(desired_deployments((environment,)))
    previous = snapshots.values
    try:
        enabled = environment.model_copy(update={
            "quota_switch_project": True, "quota_switch_preview_model": True, "fallback_enabled": True,
        })
        await reconcile(FakeGatewayClient((enabled,)), store)
        assert snapshots.values[str(environment.id)].quota_switch_project is True
        assert snapshots.values[str(environment.id)].quota_switch_preview_model is True
        assert snapshots.values[str(environment.id)].fallback_enabled is True
        disabled = environment.model_copy(update={
            "quota_switch_project": False, "quota_switch_preview_model": False, "fallback_enabled": False,
        })
        await reconcile(FakeGatewayClient((disabled,)), store)
        assert snapshots.values[str(environment.id)].quota_switch_project is False
        assert snapshots.values[str(environment.id)].quota_switch_preview_model is False
        assert snapshots.values[str(environment.id)].fallback_enabled is False
        assert store.reload_count == 0
    finally:
        snapshots.replace(previous)


@pytest.mark.asyncio
async def test_native_routing_migrates_after_manager_upgrade_and_preserves_native_edits():
    from unittest.mock import AsyncMock

    from litellm.models.model import LiteLLM_ProxyModelTable
    from litellm.proxy.management_endpoints.account_pool_reconciler import LiteLLMDeploymentStore
    from litellm.repositories.model_repository import ModelRepository

    environment = _environment(routable=True)
    old = desired_deployments((environment,))[0]
    row = LiteLLM_ProxyModelTable(
        model_id=old.id,
        model_name=old.model_name,
        litellm_params=old.litellm_params,
        model_info=old.model_info,
        blocked=False,
    )
    repository = AsyncMock(spec=ModelRepository)
    repository.find_by_id.return_value = row
    store = LiteLLMDeploymentStore(None, repository)
    assert await store.upsert(old) is False
    upgraded = desired_deployments((environment.model_copy(update={"routing_weight": 7, "routing_order": -12}),))[0]
    assert await store.upsert(upgraded) is True
    first = repository.update_model.call_args.kwargs
    assert first["litellm_params"]["weight"] == 7
    assert first["litellm_params"]["order"] == -12
    assert first["model_info"]["account_pool_native_routing"] is True
    edited = {**first["litellm_params"], "weight": 20, "order": 3, "timeout": 90, "guardrails": ["guard"]}
    repository.find_by_id.return_value = row.model_copy(
        update={"litellm_params": edited, "model_info": first["model_info"]}
    )
    assert await store.upsert(upgraded) is False
    assert await store.upsert(old) is False
    assert await store.upsert(replace(upgraded, blocked=True)) is True
    saved = repository.update_model.call_args.kwargs
    assert saved["litellm_params"] == edited
    assert saved["blocked"] is True
    assert saved["model_info"]["account_pool_native_routing"] is True


def test_messages_native_capability_is_advertised_only_when_channel_supports_it() -> None:
    from litellm.llms.anthropic.experimental_pass_through.messages.handler import (
        _deployment_passes_through_anthropic_messages,
    )

    generic = _environment(routable=True)
    native = generic.model_copy(update={"supported_endpoints": ("/v1/messages",)})
    assert _deployment_passes_through_anthropic_messages(desired_deployments((native,))[0].model_info)
    assert not _deployment_passes_through_anthropic_messages(desired_deployments((generic,))[0].model_info)


@pytest.mark.asyncio
@pytest.mark.parametrize("native_params", [
    {"keepalive_seconds": 23, "allow_client_keepalive_override": True},
    {"keepalive_seconds": 0, "allow_client_keepalive_override": False},
    {"keepalive_seconds": None},
    {},
])
async def test_heartbeat_inherit_restores_native_params_after_multiple_overrides(native_params):
    from unittest.mock import AsyncMock

    from litellm.models.model import LiteLLM_ProxyModelTable
    from litellm.proxy.management_endpoints.account_pool_reconciler import LiteLLMDeploymentStore
    from litellm.repositories.model_repository import ModelRepository

    inherited: Final = desired_deployments((_environment(routable=True),))[0]
    row: Final = LiteLLM_ProxyModelTable(
        model_id=inherited.id,
        model_name=inherited.model_name,
        litellm_params={**inherited.litellm_params, **native_params, "timeout": 91},
        model_info=inherited.model_info,
        blocked=False,
    )
    repository: Final = AsyncMock(spec=ModelRepository)
    repository.find_by_id.return_value = row
    store: Final = LiteLLMDeploymentStore(None, repository)
    for interval in (0, 17, None, 4, None):
        assert await store.upsert(replace(inherited, sse_heartbeat_interval_seconds=interval)) is True
        saved = repository.update_model.call_args.kwargs
        expected: Final = native_params if interval is None else {
            "keepalive_seconds": interval, "allow_client_keepalive_override": False,
        }
        assert {key: value for key, value in saved["litellm_params"].items()
                if key in ("keepalive_seconds", "allow_client_keepalive_override")} == expected
        assert saved["litellm_params"]["timeout"] == 91
        repository.find_by_id.return_value = row.model_copy(update={
            "litellm_params": saved["litellm_params"], "model_info": saved["model_info"],
        })
        assert await store.upsert(replace(inherited, sse_heartbeat_interval_seconds=interval)) is False


@pytest.mark.parametrize(("providers", "target", "reference"), [
    (("bigmodel.cn",), "glm-5.3", "bigmodel.cn/glm-5.3"),
    (("zai",), "openai/glm-5.3", "zai/glm-5.3"),
    (("anthropic",), "openai/claude-example", "anthropic/claude-example"),
    (("moonshot",), "moonshot/kimi-example", "moonshot/kimi-example"),
    (("gemini", "anthropic"), "claude-example", "anthropic/claude-example"),
    (("gemini", "anthropic"), "unidentified", None),
    ((), "openai/gpt-example", None),
])
def test_reference_follows_upstream_not_forwarding_alias(providers, target, reference) -> None:
    environment: Final = _environment(routable=True, models=(target,)).model_copy(update={
        "catalog_providers": providers, "model_prefix": "pool:", "public_models": ("card-alias",),
        "model_aliases": {"card-alias": f"pool:{target}"},
    })
    deployment: Final = desired_deployments((environment,))[0]
    assert deployment.model_info.get("account_pool_price_reference") == reference
    assert deployment.litellm_params["model"] == "openai/card-alias"
    assert "base_model" not in deployment.model_info


@pytest.mark.asyncio
async def test_existing_card_gets_price_reference_in_place_once():
    from unittest.mock import AsyncMock

    from litellm.models.model import LiteLLM_ProxyModelTable
    from litellm.proxy.management_endpoints.account_pool_reconciler import LiteLLMDeploymentStore
    from litellm.repositories.model_repository import ModelRepository

    env = _environment(routable=True, models=("glm-5.3",)).model_copy(update={"catalog_providers": ("zai",)})
    desired = desired_deployments((env,))[0]
    params = {**desired.litellm_params, "input_cost_per_token": 0.000001, "weight": 7}
    row = LiteLLM_ProxyModelTable(
        model_id=desired.id, model_name=desired.model_name, blocked=False, litellm_params=params,
        model_info={k: v for k, v in desired.model_info.items() if k != "account_pool_price_reference"},
    )
    repo = AsyncMock(spec=ModelRepository)
    repo.find_by_id.return_value = row
    store = LiteLLMDeploymentStore(None, repo)
    assert await store.upsert(desired)
    saved = repo.update_model.call_args.kwargs
    assert saved["model_id"] == row.model_id and saved["litellm_params"] == params
    assert saved["model_info"]["account_pool_price_reference"] == "zai/glm-5.3"
    repo.find_by_id.return_value = row.model_copy(update={"model_info": saved["model_info"]})
    assert not await store.upsert(desired)
    unidentified = desired_deployments((env.model_copy(update={"catalog_providers": ()}),))[0]
    assert await store.upsert(unidentified)
    assert repo.update_model.call_args.kwargs["model_info"]["account_pool_price_reference"] is None
    repo.create_model.assert_not_called()


@pytest.mark.parametrize(
    "base",
    [
        "https://open.bigmodel.cn/api/paas/v4",
        "https://api.z.ai/api/paas/v4/",
        "https://open.bigmodel.cn/api/coding/paas/v4",
        "https://api.z.ai/api/coding/paas/v4/",
    ],
)
def test_glm_reasoning_is_allowed_on_standard_and_coding_deployments(base: str) -> None:
    environment: Final = _environment(routable=True, models=("vendor-alias",)).model_copy(update={"api_base": base})
    deployment: Final = desired_deployments((environment,))[0]
    assert deployment.litellm_params["allowed_openai_params"] == ["reasoning_effort", "thinking"]
    assert deployment.model_info["account_pool_glm_standard_api"] is ("/coding/" not in base)
    assert deployment.model_info["account_pool_glm_chat_api"] is True
    assert "drop_params" not in deployment.litellm_params


@pytest.mark.parametrize("base", ["https://api.example.com/v1", "https://api.z.ai.attacker.test/api/paas/v4", "http://api.z.ai/api/paas/v4", "https://api.z.ai/api/paas/v4?path=coding"])
def test_glm_reasoning_does_not_change_generic_deployments(base: str) -> None:
    environment: Final = _environment(routable=True, models=("glm-5.3",)).model_copy(update={"api_base": base})
    deployment: Final = desired_deployments((environment,))[0]
    assert "allowed_openai_params" not in deployment.litellm_params
    assert deployment.model_info.get("account_pool_glm_standard_api") is not True
    assert deployment.model_info.get("account_pool_glm_chat_api") is not True
    assert deployment.model_info["account_pool_chat_completions_bridge"] is True


@pytest.mark.parametrize(
    ("api_base", "supported_endpoints", "passthrough_enabled", "expected_bridge"),
    [
        ("https://open.bigmodel.cn/api/paas/v4", (), False, True),
        ("https://api.deepseek.com/v1", (), False, True),
        ("https://opencode.ai/zen/v1", (), False, True),
        ("https://api.openai.com/v1", (), False, False),
        ("https://api.x.ai/v1", (), False, False),
        ("https://my-resource.openai.azure.com/openai/deployments/x", (), False, False),
        ("http://cliproxy-1234.local:8317/v1", ("/v1/messages",), False, False),
        ("https://api.deepseek.com/v1", (), True, False),
        ("https://api.example.com/v1", ("/v1/messages",), False, False),
    ],
)
def test_chat_completions_bridge_flag_tracks_chat_only_compatible_deployments(
    api_base: str,
    supported_endpoints: tuple[str, ...],
    passthrough_enabled: bool,
    expected_bridge: bool,
) -> None:
    environment: Final = _environment(routable=True, models=("gpt-5.4",)).model_copy(
        update={
            "api_base": api_base,
            "supported_endpoints": supported_endpoints,
            "passthrough_enabled": passthrough_enabled,
        }
    )
    deployment: Final = desired_deployments((environment,))[0]
    assert deployment.chat_completions_bridge is expected_bridge
    assert deployment.model_info["account_pool_chat_completions_bridge"] is expected_bridge


@pytest.mark.asyncio
@pytest.mark.parametrize("flag_attr", ["glm_standard_api", "glm_chat_api"])
@pytest.mark.parametrize("native_allowed", [[], ["seed"], ["thinking", "seed"]])
async def test_glm_allowlist_transition_preserves_native_settings_and_is_idempotent(flag_attr, native_allowed):
    from unittest.mock import AsyncMock

    from litellm.models.model import LiteLLM_ProxyModelTable
    from litellm.proxy.management_endpoints.account_pool_reconciler import LiteLLMDeploymentStore
    from litellm.repositories.model_repository import ModelRepository

    generic: Final = desired_deployments((_environment(routable=True, models=("glm-5.3",)),))[0]
    row: Final = LiteLLM_ProxyModelTable(
        model_id=generic.id, model_name=generic.model_name, blocked=False, model_info=generic.model_info,
        litellm_params={**generic.litellm_params, "allowed_openai_params": native_allowed, "timeout": 91},
    )
    repository: Final = AsyncMock(spec=ModelRepository)
    repository.find_by_id.return_value = row
    store: Final = LiteLLMDeploymentStore(None, repository)
    info_key: Final = "account_pool_glm_standard_api" if flag_attr == "glm_standard_api" else "account_pool_glm_chat_api"
    for active in (True, False, True, False):
        desired: Final = replace(generic, **{flag_attr: active})
        assert await store.upsert(desired) is True
        saved = repository.update_model.call_args.kwargs
        expected: Final = list(dict.fromkeys([*native_allowed, "reasoning_effort", "thinking"])) if active else native_allowed
        assert saved["litellm_params"]["allowed_openai_params"] == expected
        assert saved["litellm_params"]["timeout"] == 91
        assert "drop_params" not in saved["litellm_params"]
        assert saved["model_info"][info_key] is active
        repository.find_by_id.return_value = row.model_copy(update={
            "litellm_params": saved["litellm_params"], "model_info": saved["model_info"],
        })
        assert await store.upsert(desired) is False


@pytest.mark.asyncio
async def test_reconcile_keeps_extra_usage_permission_and_hard_limit_window_identity() -> None:
    from datetime import datetime, timezone

    from litellm.proxy.management_endpoints.account_pool_native_routing import available, snapshots

    now: Final = datetime.now(timezone.utc)
    environment: Final = GatewayEnvironment.model_validate({
        **_environment(routable=True).model_dump(),
        "quota": {"observed_at": now, "refresh_status": "complete", "extra_usage_enabled": True, "windows": [
            {"name": "5 hour", "remaining_percent": 0},
            {"name": "Extra usage", "remaining_percent": 20},
        ]},
    })
    previous: Final = snapshots.values
    try:
        await reconcile(FakeGatewayClient((environment,)), FakeDeploymentStore(desired_deployments((environment,))))
        snapshot: Final = snapshots.values[str(environment.id)]
        assert snapshot.quota.extra_usage_enabled is True
        assert snapshot.quota.refresh_status == "complete"
        assert tuple(w.name for w in snapshot.quota.windows) == ("5 hour", "Extra usage")
        assert available(snapshot, environment.enabled_models[0], now)
    finally:
        snapshots.replace(previous)


@pytest.mark.asyncio
async def test_policy_center_weight_and_order_changes_sync_and_preserve_later_native_edits() -> None:
    from unittest.mock import AsyncMock

    from litellm.models.model import LiteLLM_ProxyModelTable
    from litellm.proxy.management_endpoints.account_pool_reconciler import LiteLLMDeploymentStore
    from litellm.repositories.model_repository import ModelRepository

    environment = _environment(routable=True).model_copy(update={"routing_weight": 5, "routing_order": -10})
    initial = desired_deployments((environment,))[0]
    row = LiteLLM_ProxyModelTable(
        model_id=initial.id,
        model_name=initial.model_name,
        litellm_params={**initial.litellm_params, **initial.routing_defaults},
        model_info={**initial.model_info, "account_pool_synced_routing": initial.routing_defaults},
        blocked=False,
    )
    repository = AsyncMock(spec=ModelRepository)
    repository.find_by_id.return_value = row
    store = LiteLLMDeploymentStore(None, repository)

    assert await store.upsert(initial) is False

    updated_policy = desired_deployments(
        (environment.model_copy(update={"routing_weight": 15, "routing_order": 20001}),)
    )[0]
    assert await store.upsert(updated_policy) is True
    saved = repository.update_model.call_args.kwargs
    assert saved["litellm_params"]["weight"] == 15
    assert saved["litellm_params"]["order"] == 20001
    assert saved["model_info"]["account_pool_synced_routing"] == {"weight": 15, "order": 20001}

    edited_params = {**saved["litellm_params"], "weight": 99, "timeout": 45}
    repository.find_by_id.return_value = row.model_copy(
        update={"litellm_params": edited_params, "model_info": saved["model_info"]}
    )
    assert await store.upsert(updated_policy) is False

    partial_clear = desired_deployments(
        (environment.model_copy(update={"routing_weight": 15, "routing_order": None}),)
    )[0]
    assert await store.upsert(partial_clear) is True
    partial_saved = repository.update_model.call_args.kwargs
    assert partial_saved["litellm_params"]["weight"] == 15
    assert "order" not in partial_saved["litellm_params"]
    assert partial_saved["model_info"]["account_pool_synced_routing"] == {"weight": 15}

    repository.find_by_id.return_value = row.model_copy(
        update={"litellm_params": partial_saved["litellm_params"], "model_info": partial_saved["model_info"]}
    )
    full_clear = desired_deployments(
        (environment.model_copy(update={"routing_weight": None, "routing_order": None}),)
    )[0]
    # 全空策略保留已有原生路由编辑，避免旧版 Manager 或未声明路由字段的策略覆盖手工调优。
    assert await store.upsert(full_clear) is False


@pytest.mark.asyncio
async def test_reconcile_preserves_active_local_cooldown_without_pinning_cleared_db_cooldown() -> None:
    from datetime import datetime, timedelta, timezone

    from litellm.proxy.management_endpoints.account_pool_native_routing import (
        available,
        cooldown_failed_deployment,
        snapshots,
    )
    from litellm.proxy.management_endpoints.account_pool_reconciler import ModelCooldown

    primary: Final = _environment(routable=True, models=("glm-5.4",))
    backup: Final = _environment(routable=True, models=("glm-5.4",))
    deployments: Final = (
        {"model_info": {"id": f"dep-{primary.id}", "account_pool_environment_id": str(primary.id)}},
        {"model_info": {"id": f"dep-{backup.id}", "account_pool_environment_id": str(backup.id)}},
    )

    class CooldownError(Exception):
        def __init__(self, deployment_id: str) -> None:
            super().__init__("rate limited")
            self.failed_deployment_id = deployment_id
            self.headers = {"x-account-pool-failure": "rate_limit", "x-account-pool-rebuild": "retry-exhausted"}

    previous: Final = snapshots.values
    try:
        await reconcile(
            FakeGatewayClient((primary, backup)),
            FakeDeploymentStore(desired_deployments((primary, backup))),
        )
        assert cooldown_failed_deployment(CooldownError(f"dep-{primary.id}"), deployments, "glm-5.4") is True
        local_until: Final = snapshots.values[str(primary.id)].model_cooldowns["glm-5.4"]

        shorter_db_until: Final = datetime.now(timezone.utc) + timedelta(seconds=3)
        primary_short_db: Final = primary.model_copy(
            update={"model_cooldowns": (ModelCooldown(model="glm-5.4", retry_at=shorter_db_until),)}
        )
        await reconcile(
            FakeGatewayClient((primary_short_db, backup)),
            FakeDeploymentStore(desired_deployments((primary_short_db, backup))),
        )
        assert snapshots.values[str(primary.id)].model_cooldowns["glm-5.4"] == local_until
        assert not available(snapshots.values[str(primary.id)], "glm-5.4", datetime.now(timezone.utc))

        snapshots.sync(
            {
                str(primary.id): snapshots.values[str(primary.id)].model_copy(update={"model_cooldowns": {}}),
                str(backup.id): snapshots.values[str(backup.id)],
            },
            local_until + timedelta(seconds=1),
        )
        assert "glm-5.4" not in snapshots.values[str(primary.id)].model_cooldowns

        remote_only_until: Final = datetime.now(timezone.utc) + timedelta(seconds=20)
        backup_remote: Final = backup.model_copy(
            update={"model_cooldowns": (ModelCooldown(model="glm-5.4", retry_at=remote_only_until),)}
        )
        await reconcile(
            FakeGatewayClient((primary, backup_remote)),
            FakeDeploymentStore(desired_deployments((primary, backup_remote))),
        )
        assert snapshots.values[str(backup.id)].model_cooldowns["glm-5.4"] == remote_only_until
        await reconcile(
            FakeGatewayClient((primary, backup)),
            FakeDeploymentStore(desired_deployments((primary, backup))),
        )
        assert "glm-5.4" not in snapshots.values[str(backup.id)].model_cooldowns
    finally:
        snapshots.replace(previous)
