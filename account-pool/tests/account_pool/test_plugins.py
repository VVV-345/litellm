"""本文件验证插件清单校验、幂等安装和启停状态转换。"""

from __future__ import annotations

from typing import Final

import pytest
from account_pool.plugins import PluginManifest, PluginRecord, PluginService, parse_plugin_registry


class MemoryPlugins:
    def __init__(self) -> None:
        self.records: dict[str, PluginRecord] = {}

    async def initialize(self) -> None:
        return None

    async def list(self) -> tuple[PluginRecord, ...]:
        return tuple(self.records.values())

    async def get(self, plugin_id: str) -> PluginRecord | None:
        return self.records.get(plugin_id)

    async def save(self, record: PluginRecord) -> PluginRecord:
        self.records[record.manifest.plugin_id] = record
        return record

    async def delete(self, plugin_id: str) -> None:
        self.records.pop(plugin_id, None)


def manifest(runtime: str = "sidecar") -> PluginManifest:
    return PluginManifest(
        plugin_id="quota-viewer",
        display_name="Quota viewer",
        version="1.0.0",
        runtime=runtime,
        entrypoint="/opt/plugins/quota-viewer",
        sha256="a" * 64,
    )


@pytest.mark.asyncio
async def test_plugin_install_toggle_and_uninstall_are_idempotent() -> None:
    repository: Final = MemoryPlugins()
    service: Final = PluginService(repository, (manifest(),))

    installed: Final = await service.install(manifest())
    assert installed.state == "installed"
    enabled: Final = await service.set_enabled("quota-viewer", True)
    assert enabled is not None and enabled.state == "enabled"
    disabled: Final = await service.set_enabled("quota-viewer", False)
    assert disabled is not None and disabled.state == "disabled"
    assert await service.uninstall("quota-viewer") is True
    assert await service.uninstall("quota-viewer") is False


@pytest.mark.asyncio
async def test_plugin_install_rejects_manifest_not_in_registry() -> None:
    repository: Final = MemoryPlugins()
    approved: Final = manifest()
    service: Final = PluginService(repository, (approved,))
    tampered: Final = approved.model_copy(update={"entrypoint": "/tmp/unapproved"})

    assert await service.install(tampered) is None
    assert repository.records == {}


def test_plugin_registry_rejects_invalid_hash_and_accepts_manifest() -> None:
    parsed: Final = parse_plugin_registry(
        '[{"plugin_id": "quota-viewer", "display_name": "Quota viewer", "version": "1", "entrypoint": "sidecar", "sha256": "'
        + "a" * 64
        + '"}]'
    )
    assert parsed[0].plugin_id == "quota-viewer"
    assert parsed[0].sha256 == "a" * 64
    with pytest.raises(ValueError):
        PluginManifest(
            plugin_id="quota-viewer",
            display_name="Quota viewer",
            version="1",
            entrypoint="sidecar",
            sha256="bad",
        )


@pytest.mark.asyncio
async def test_unknown_plugin_cannot_be_enabled() -> None:
    repository: Final = MemoryPlugins()
    service: Final = PluginService(repository)
    assert await service.set_enabled("missing", True) is None


@pytest.mark.parametrize("bad_id", ("../auth-files", "a/b", "a?b=c", "%2e%2e", "..", "", "foo..bar", "a#b"))
def test_plugin_id_validation_blocks_path_traversal(bad_id: str) -> None:
    from account_pool.application.plugin_validation import is_valid_plugin_id

    assert not is_valid_plugin_id(bad_id)


@pytest.mark.asyncio
async def test_plugin_operations_reject_traversal_at_service_and_client_layers() -> None:
    from account_pool.application.environments.plugins import EnvironmentPlugins
    from account_pool.channels.cliproxyapi.client import HttpCLIProxyClient
    from account_pool.domain import EnvironmentStatus
    from account_pool.result import Failure, FailureCode
    from account_pool.shared.secrets import EnvironmentSecretDeriver
    from test_account_pool import MemoryRepository, _record

    record: Final = _record(status=EnvironmentStatus.READY)
    calls: list[str] = []

    class _RecordingCLI:
        async def list_plugin_store(self, _record):
            return {"plugins": []}

        async def install_plugin(self, _record, plugin_id, _version, _source):
            calls.append(plugin_id)
            return {}

        async def set_plugin_enabled(self, _record, plugin_id, _enabled):
            calls.append(plugin_id)
            return {}

        async def uninstall_plugin(self, _record, plugin_id):
            calls.append(plugin_id)
            return {}

        async def get_plugin_config(self, _record, plugin_id):
            calls.append(plugin_id)
            return {}

        async def put_plugin_config(self, _record, plugin_id, _config):
            calls.append(plugin_id)
            return {}

    async def _log(_record, _stage, _error) -> None:
        return None

    plugins: Final = EnvironmentPlugins(_RecordingCLI(), _log, MemoryRepository(record))
    for bad in ("../auth-files", "a/b", "a?b=c", "%2e%2e"):
        for result in (
            await plugins.install_card_plugin(record.id, bad, "1.0.0", None),
            await plugins.set_card_plugin_enabled(record.id, bad, True),
            await plugins.uninstall_card_plugin(record.id, bad),
            await plugins.get_card_plugin_config(record.id, bad),
            await plugins.put_card_plugin_config(record.id, bad, {}),
        ):
            assert isinstance(result, Failure) and result.code is FailureCode.INVALID
    assert calls == []

    client: Final = HttpCLIProxyClient(EnvironmentSecretDeriver("s" * 32))
    try:
        with pytest.raises(ValueError, match="invalid plugin id"):
            await client.uninstall_plugin(record, "../auth-files")
        with pytest.raises(ValueError, match="invalid plugin id"):
            await client.set_plugin_enabled(record, "a/b", True)
        with pytest.raises(ValueError, match="invalid plugin id"):
            await client.get_plugin_config(record, "a?b=c")
        with pytest.raises(ValueError, match="invalid plugin id"):
            await client.put_plugin_config(record, "%2e%2e", {})
    finally:
        await client.close()
