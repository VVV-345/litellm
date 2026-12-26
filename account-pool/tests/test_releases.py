"""本文件验证确认协议、真实文件生命周期及切换失败恢复，不连接生产 Docker。"""

from __future__ import annotations

import gzip
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Final

import pytest
from account_pool.release_app import release_application, worker_lock
from account_pool.release_compatibility import RollbackEvidence, compare_evidence, configuration_checks, evidence_state
from account_pool.release_models import ReleaseAction, ReleaseJob, ReleasePair
from account_pool.release_runtime import ReleaseSettings, image_pair
from account_pool.release_service import ReleaseService
from account_pool.release_store import ReleaseError, ReleaseStore
from fastapi.testclient import TestClient
from pydantic import ValidationError


def pair(number: int) -> ReleasePair:
    return ReleasePair.model_validate(
        {
            "id": f"{number:024x}",
            "commit": f"{number:040x}",
            "images": tuple(
                {
                    "service": service,
                    "image_id": f"sha256:{number * 2 + index:064x}",
                    "repository": service,
                    "revision": f"{number:040x}",
                    "size": 50,
                }
                for index, service in enumerate(("litellm", "account-pool"))
            ),
        }
    )


OLD: Final = pair(1)
CURRENT: Final = pair(2)
NEW: Final = pair(3)


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class Runtime:
    def __init__(self) -> None:
        self.running = CURRENT
        self.events: tuple[str, ...] = ()
        self.fail_export = False
        self.fail_apply: str | None = None
        self.changed_schema: str | None = None
        self.oauth_schema_upgrade = False
        self.forward_compatible_upgrade = False
        self.configuration: str | None = None
        self.missing_feature: str | None = None
        self.missing_image: str | None = None
        self.fail_health = False
        self.unsafe_startup = None
        self.local_pairs = (CURRENT, OLD, NEW)
        self.used_pairs: tuple[str, ...] = ()
        self.dangling_count = 0
        self.dangling_bytes = 0

    def check_health(self, pair: ReleasePair) -> None:
        if self.fail_health:
            raise ReleaseError("应用就绪检查失败")

    def current(self) -> ReleasePair:
        return self.running

    def discover(self) -> tuple[ReleasePair, ...]:
        return self.local_pairs

    def image_users(self, selected: ReleasePair) -> tuple[str, ...]:
        return ("protected-container",) if selected.id in (self.running.id, *self.used_pairs) else ()

    def remove_images(self, selected: ReleasePair) -> None:
        if self.image_users(selected):
            raise ReleaseError("镜像被容器引用")
        self.local_pairs = tuple(item for item in self.local_pairs if item.id != selected.id)
        self.events += ("remove:" + selected.id,)

    def dangling_images_summary(self) -> tuple[int, int]:
        return (self.dangling_count, self.dangling_bytes)

    def prune_dangling_images(self) -> tuple[int, int]:
        removed = (self.dangling_count, self.dangling_bytes)
        self.dangling_count = 0
        self.dangling_bytes = 0
        self.events += ("prune_dangling_images",)
        return removed

    def compose(self) -> bytes:
        return json.dumps(
            {
                "services": {
                    "litellm": {
                        "command": ["--use_v2_migration_resolver"],
                        "entrypoint": ["docker/prod_entrypoint.sh"],
                    },
                    "account-pool": {},
                }
            }
        ).encode()

    def running_compose(self) -> bytes:
        return self.configuration.encode() if self.configuration else self.compose()

    def export(self, pair: ReleasePair, destination: Path) -> None:
        self.events += ("export:" + pair.id,)
        if self.fail_export:
            destination.write_bytes(b"partial")
            raise ReleaseError("导出失败")
        destination.write_bytes(gzip.compress(pair.model_dump_json().encode()))

    def fingerprint(self, pair: ReleasePair) -> str:
        return "changed" if self.changed_schema == pair.id else "identical-schema"

    def is_oauth_browser_schema_upgrade(self, current: ReleasePair, target: ReleasePair) -> bool:
        return self.oauth_schema_upgrade and current == CURRENT and target == NEW

    def is_forward_compatible_upgrade(self, current: ReleasePair, target: ReleasePair) -> bool:
        return self.forward_compatible_upgrade and current == CURRENT and target == NEW

    def is_additive_manager_schema_upgrade(self, current: ReleasePair, target: ReleasePair) -> bool:
        return False

    def manager_startup_check(self, pair: ReleasePair):
        from account_pool.release_models import RollbackCheck
        return RollbackCheck(key="manager-startup", title="Manager 启动账号安全", detail="启动自动重建",
                             status="blocked" if pair.id == self.unsafe_startup else "compatible")

    def evidence(self, pair: ReleasePair) -> RollbackEvidence:
        if self.missing_image == pair.id:
            raise ReleaseError("镜像已清理")
        return RollbackEvidence(
            self.fingerprint(pair),
            "pool",
            "credentials",
            "logs",
            "startup",
            () if pair.id == self.missing_feature else ("完整日志查询",),
        )

    def load(self, pair: ReleasePair, archive: Path) -> None:
        assert ReleasePair.model_validate_json(gzip.decompress(archive.read_bytes())).id == pair.id
        self.events += ("load:" + pair.id,)
        self.missing_image = None

    def preflight_apply(self, pair: ReleasePair) -> None:
        return None

    def apply(self, pair: ReleasePair, configuration: bytes) -> None:
        assert configuration == self.running_compose()
        self.events += ("apply:" + pair.id,)
        self.running = pair
        if self.fail_apply == pair.id:
            raise ReleaseError("健康检查失败")

    def pull(self, tag: str) -> ReleasePair:
        self.events += ("pull:" + tag,)
        return NEW


@pytest.fixture
def setup(tmp_path: Path) -> tuple[ReleaseService, Runtime, Clock]:
    clock: Final = Clock()
    runtime: Final = Runtime()
    return ReleaseService(ReleaseStore(tmp_path, clock), runtime, 0), runtime, clock


def action(service: ReleaseService, name: str, **fields: str) -> ReleaseAction:
    return ReleaseAction.model_validate({"action": name, "revision": service.store.settings()[0], **fields})


def queued(service: ReleaseService, clock: Clock, request: ReleaseAction) -> ReleaseJob:
    prepared: Final = service.prepare(request, "admin")
    clock.now += prepared.delay_seconds
    return service.execute(prepared.token, "admin")


@pytest.mark.parametrize(("name", "delay"), (("apply", 5), ("delete", 10), ("note", 5), ("guide", 5)))
def test_confirmations_are_delayed_bound_and_single_use(
    setup: tuple[ReleaseService, Runtime, Clock], name: str, delay: int
) -> None:
    service, runtime, clock = setup
    service.backup(OLD, runtime.compose())
    request: Final = action(service, name, **({"version_id": OLD.id} if name != "guide" else {}))
    confirmation: Final = service.prepare(request, "admin")
    assert confirmation.delay_seconds == delay
    with pytest.raises(ReleaseError, match="倒计时"):
        service.execute(confirmation.token, "admin")
    clock.now += delay
    with pytest.raises(ReleaseError, match="失效"):
        service.execute(confirmation.token, "another-admin")
    job: Final = service.execute(confirmation.token, "admin")
    assert job.action == request
    with pytest.raises(ReleaseError, match="失效"):
        service.execute(confirmation.token, "admin")


@pytest.mark.parametrize("change", ("expiry", "revision", "current"))
def test_stale_confirmations_cannot_execute(setup: tuple[ReleaseService, Runtime, Clock], change: str) -> None:
    service, runtime, clock = setup
    confirmation: Final = service.prepare(action(service, "guide", text="draft"), "admin")
    clock.now += 301 if change == "expiry" else 5
    if change == "revision":
        service.store.edit(action(service, "guide", text="newer"))
    if change == "current":
        runtime.running = OLD
    with pytest.raises(ReleaseError, match="失效|变化"):
        service.execute(confirmation.token, "admin")


def test_concurrent_confirmations_allow_one_job(setup: tuple[ReleaseService, Runtime, Clock]) -> None:
    service, _, clock = setup
    tokens: Final = tuple(service.prepare(action(service, "guide"), "admin").token for _ in range(2))
    clock.now += 5

    def attempt(token: str) -> bool:
        try:
            service.execute(token, "admin")
            return True
        except ReleaseError:
            return False

    with ThreadPoolExecutor(max_workers=2) as executor:
        assert sum(executor.map(attempt, tokens)) == 1


def test_apply_uses_archive_and_backs_up_current_before_replacing(setup: tuple[ReleaseService, Runtime, Clock]) -> None:
    service, runtime, clock = setup
    service.backup(OLD, runtime.compose())
    service.run(queued(service, clock, action(service, "apply", version_id=OLD.id)))
    assert runtime.running == OLD
    assert runtime.events == ("export:" + OLD.id, "load:" + OLD.id, "export:" + CURRENT.id, "apply:" + OLD.id)
    assert service.store.jobs()[0].status == "succeeded"
    saved: Final = service.store.backup(CURRENT.id)
    assert saved is not None
    assert service.verify(saved).joinpath("images.tar.gz").is_file()
    service.backup(CURRENT, runtime.compose())
    assert runtime.events.count("export:" + CURRENT.id) == 1


@pytest.mark.parametrize("failure", ("export", "space", "archive", "schema"))
def test_invalid_backups_and_incompatibility_never_replace_current(
    setup: tuple[ReleaseService, Runtime, Clock], failure: str
) -> None:
    service, runtime, clock = setup
    service.backup(OLD, runtime.compose())
    job: Final = queued(service, clock, action(service, "apply", version_id=OLD.id))
    if failure == "export":
        runtime.fail_export = True
    if failure == "archive":
        archive: Final = service.store.path(OLD.id) / "images.tar.gz"
        archive.write_bytes(b"x" * archive.stat().st_size)
    if failure == "schema":
        runtime.changed_schema = CURRENT.id
    runner: Final = ReleaseService(service.store, runtime, 10**30) if failure == "space" else service
    runner.run(job)
    assert runtime.running == CURRENT
    assert not any(event.startswith("apply:") for event in runtime.events)
    assert service.store.jobs()[0].status == "failed"
    assert not service.store.path(CURRENT.id).joinpath("images.pending.gz").exists()


def test_switch_health_failure_restores_previous_archive(setup: tuple[ReleaseService, Runtime, Clock]) -> None:
    service, runtime, clock = setup
    service.backup(OLD, runtime.compose())
    runtime.fail_apply = OLD.id
    service.run(queued(service, clock, action(service, "apply", version_id=OLD.id)))
    assert runtime.running == CURRENT
    assert runtime.events[-2:] == ("load:" + CURRENT.id, "apply:" + CURRENT.id)
    assert service.store.jobs()[0].status == "recovered"


@pytest.mark.parametrize("compatible", (True, False))
def test_new_deployment_backs_up_running_images_and_rejects_schema_changes(
    setup: tuple[ReleaseService, Runtime, Clock], compatible: bool
) -> None:
    service, runtime, clock = setup
    if not compatible:
        runtime.changed_schema = NEW.id
    service.run(queued(service, clock, action(service, "deploy", tag=NEW.commit)))
    assert service.store.backup(CURRENT.id) is not None
    assert runtime.events[:2] == ("pull:" + NEW.commit, "export:" + CURRENT.id)
    assert runtime.running == (NEW if compatible else CURRENT)
    assert service.store.jobs()[0].status == ("succeeded" if compatible else "failed")


def test_per_card_release_failure_keeps_new_manager_and_same_version_resumes(tmp_path: Path) -> None:
    from account_pool.release_runtime import PRODUCT_REPOSITORY

    def product(selected):
        return selected.model_copy(update={"images": tuple(
            image.model_copy(update={"repository": PRODUCT_REPOSITORY}) for image in selected.images
        )})

    class ProductRuntime(Runtime):
        def __init__(self):
            super().__init__()
            self.running = product(CURRENT)
            self.remaining = ("card-a", "card-b")
            self.fail_card = True

        def pull(self, tag):
            self.events += ("pull:" + tag,)
            return product(NEW)

        def product_configuration(self, selected, configuration):
            return configuration

        def rollout_cards(self, selected, configuration, progress):
            for card in self.remaining:
                progress("逐卡运行时升级 " + card)
                self.events += (card,)
                if self.fail_card and card == "card-b":
                    self.remaining = ("card-b",)
                    raise ReleaseError("card-b failed; gate retained")
            self.remaining = ()

    runtime = ProductRuntime()
    clock = Clock()
    service = ReleaseService(ReleaseStore(tmp_path, clock), runtime, 0)
    service.run(queued(service, clock, action(service, "deploy", tag=NEW.commit)))
    assert runtime.running == product(NEW)
    assert service.store.jobs()[0].status == "failed"
    assert "card-b" in service.store.jobs()[0].phase
    assert not any(event == "load:" + CURRENT.id for event in runtime.events)
    runtime.fail_card = False
    service.run(queued(service, clock, action(service, "deploy", tag=NEW.commit)))
    assert service.store.jobs()[0].status == "succeeded"
    assert runtime.events.count("card-a") == 1
    assert runtime.events.count("card-b") == 2
    assert runtime.events.count("apply:" + NEW.id) == 1


def test_configured_compatibility_bypass_allows_incompatible_deployment(
    setup: tuple[ReleaseService, Runtime, Clock],
) -> None:
    service, runtime, clock = setup
    bypassed = ReleaseService(service.store, runtime, 0, skip_compatibility_checks=True)
    runtime.changed_schema = NEW.id
    confirmation: Final = bypassed.prepare(action(bypassed, "deploy", tag=NEW.commit), "admin")
    assert confirmation.token and confirmation.compatibility_bypassed
    clock.now += confirmation.delay_seconds
    bypassed.run(bypassed.execute(confirmation.token, "admin"))
    assert runtime.running == NEW
    assert bypassed.store.jobs()[0].status == "succeeded"


def test_configured_compatibility_bypass_allows_unverified_rollback(
    setup: tuple[ReleaseService, Runtime, Clock],
) -> None:
    service, runtime, clock = setup
    service.backup(OLD, runtime.compose())
    bypassed = ReleaseService(service.store, runtime, 0, skip_compatibility_checks=True)
    runtime.changed_schema = OLD.id
    confirmation: Final = bypassed.prepare(action(bypassed, "apply", version_id=OLD.id), "admin")
    assert confirmation.token and confirmation.compatibility_bypassed
    assert confirmation.rollback is not None and confirmation.rollback.status == "unverified"
    clock.now += confirmation.delay_seconds
    bypassed.run(bypassed.execute(confirmation.token, "admin"))
    assert runtime.running == OLD
    assert bypassed.store.jobs()[0].status == "succeeded"


def test_notes_and_guide_persist_without_reexporting_images(setup: tuple[ReleaseService, Runtime, Clock]) -> None:
    service, runtime, clock = setup
    service.run(queued(service, clock, action(service, "note", version_id=CURRENT.id, text="可回退基线")))
    service.run(queued(service, clock, action(service, "guide", text="自己的恢复步骤")))
    service.backup(CURRENT, runtime.compose())
    refreshed: Final = ReleaseService(ReleaseStore(service.store.root, clock), runtime, 0).view()
    assert refreshed.guide == "自己的恢复步骤"
    assert refreshed.versions[0].note == "可回退基线"
    service.backup(CURRENT, b'{"services":{"litellm":{"changed":true},"account-pool":{}}}')
    assert runtime.events.count("export:" + CURRENT.id) == 1
    assert service.store.path(CURRENT.id).joinpath("compose.json").read_bytes().find(b"changed") > 0


def test_rescan_refreshes_compatibility_fingerprint_without_reexporting(
    setup: tuple[ReleaseService, Runtime, Clock],
) -> None:
    service, runtime, _ = setup
    original: Final = service.backup(OLD, runtime.compose())
    runtime.changed_schema = OLD.id
    refreshed: Final = service.backup(OLD, b"unrelated running configuration", imported=True)
    assert refreshed.schema_fingerprint == "changed"
    assert refreshed.compose_sha256 == original.compose_sha256
    assert service.store.path(OLD.id).joinpath("compose.json").read_bytes() == runtime.compose()
    assert runtime.events.count("export:" + OLD.id) == 1


def test_restart_recovers_persisted_operation(setup: tuple[ReleaseService, Runtime, Clock]) -> None:
    service, runtime, clock = setup
    service.backup(CURRENT, runtime.compose())
    job: Final = queued(service, clock, action(service, "deploy", tag=NEW.commit))
    service.store.save_job(
        job.model_copy(update={"status": "running", "phase": "替换服务并检查健康", "recovery_id": CURRENT.id})
    )
    runtime.running = NEW
    restarted: Final = ReleaseService(ReleaseStore(service.store.root, clock), runtime, 0)
    restarted.recover_interrupted()
    assert runtime.running == CURRENT
    assert restarted.store.jobs()[0].status == "recovered"


def test_manual_recovery_cannot_reuse_an_old_failure_after_later_operations(
    setup: tuple[ReleaseService, Runtime, Clock],
) -> None:
    service, runtime, clock = setup
    service.backup(CURRENT, runtime.compose())
    failure: Final = queued(service, clock, action(service, "deploy", tag=NEW.commit))
    service.store.save_job(
        failure.model_copy(update={"status": "failed", "phase": "需要人工恢复", "recovery_id": CURRENT.id})
    )
    assert service.prepare(action(service, "recover"), "admin").delay_seconds == 5
    service.run(queued(service, clock, action(service, "guide", text="updated")))
    with pytest.raises(ReleaseError, match="没有需要人工恢复"):
        service.prepare(action(service, "recover"), "admin")


def test_delete_removes_files_and_protects_current(setup: tuple[ReleaseService, Runtime, Clock]) -> None:
    service, runtime, clock = setup
    service.backup(OLD, runtime.compose())
    service.backup(CURRENT, runtime.compose())
    with pytest.raises(ReleaseError, match="当前运行"):
        service.prepare(action(service, "delete", version_id=CURRENT.id), "admin")
    service.run(queued(service, clock, action(service, "delete", version_id=OLD.id)))
    assert not service.store.path(OLD.id).exists()
    assert service.store.backup(OLD.id) is None
    assert service.store.path(CURRENT.id).is_dir()
    assert runtime.running == CURRENT


def test_image_scan_only_lists_and_selected_backup_does_not_import_other_versions(setup) -> None:
    service, runtime, clock = setup
    inventory = service.images()
    assert {item.pair.id for item in inventory.versions} == {CURRENT.id, OLD.id, NEW.id}
    assert service.store.entries() == ()
    request = ReleaseAction(action="backup_selected", version_ids=(OLD.id,), revision=0)
    service.run(queued(service, clock, request))
    assert service.store.backup(OLD.id) is not None
    assert service.store.backup(NEW.id) is None
    assert service.store.backup(CURRENT.id) is None
    assert runtime.running == CURRENT


def test_legacy_scan_backs_up_current_without_reimporting_deleted_history(setup) -> None:
    service, runtime, clock = setup
    service.backup(OLD, runtime.compose())
    service.run(queued(service, clock, action(service, "delete", version_id=OLD.id)))
    service.run(queued(service, clock, action(service, "scan")))
    assert service.store.backup(CURRENT.id) is not None
    assert service.store.backup(OLD.id) is None
    assert service.store.backup(NEW.id) is None


@pytest.mark.parametrize("operation", ("delete_backups", "delete_images"))
def test_batch_delete_protects_current_before_deleting_anything(setup, operation) -> None:
    service, runtime, _ = setup
    service.backup(OLD, runtime.compose())
    service.backup(CURRENT, runtime.compose())
    request = ReleaseAction(action=operation, version_ids=(OLD.id, CURRENT.id), revision=service.store.settings()[0])
    with pytest.raises(ReleaseError, match="当前|引用"):
        service.prepare(request, "admin")
    assert service.store.backup(OLD.id) is not None
    assert OLD in runtime.discover()


def test_batch_image_delete_requires_valid_backup_and_rechecks_container_use(setup) -> None:
    service, runtime, clock = setup
    request = ReleaseAction(action="delete_images", version_ids=(OLD.id,), revision=service.store.settings()[0])
    with pytest.raises(ReleaseError, match="备份"):
        service.prepare(request, "admin")
    service.backup(OLD, runtime.compose())
    request = request.model_copy(update={"revision": service.store.settings()[0]})
    job = queued(service, clock, request)
    runtime.used_pairs = (OLD.id,)
    service.run(job)
    assert service.store.jobs()[0].status == "failed"
    assert OLD in runtime.discover()


@pytest.mark.parametrize("service", ("litellm", "account-pool"))
def test_removal_reference_allows_project_and_backup_digest_tags(service: str) -> None:
    from account_pool.release_runtime import removal_reference_allowed

    repository: Final = {
        "litellm": "ghcr.io/vvv-345/litellm",
        "account-pool": "ghcr.io/vvv-345/account-pool-manager",
    }[service]
    digest: Final = "a" * 64
    assert removal_reference_allowed(service, f"{repository}:tag")
    assert removal_reference_allowed(service, f"{repository}@sha256:{digest}")
    assert removal_reference_allowed(service, f"litellm-backup/{service}:tag")
    assert removal_reference_allowed(service, f"litellm-backup/{service}@sha256:{digest}")
    assert not removal_reference_allowed(service, f"other/{service}:tag")
    assert not removal_reference_allowed(service, f"{repository}-other:tag")


@pytest.mark.parametrize("problem", ("corrupt", "recovery"))
def test_batch_image_delete_rejects_corruption_and_recovery_references(setup, problem) -> None:
    service, runtime, clock = setup
    service.backup(OLD, runtime.compose())
    if problem == "corrupt":
        archive = service.store.path(OLD.id) / "images.tar.gz"
        archive.write_bytes(b"x" * archive.stat().st_size)
    else:
        job = queued(service, clock, action(service, "guide", text="test"))
        service.store.save_job(job.model_copy(update={"status": "failed", "recovery_id": OLD.id}))
    with pytest.raises(ReleaseError, match="校验|恢复"):
        service.prepare(
            ReleaseAction(action="delete_images", version_ids=(OLD.id,), revision=service.store.settings()[0]), "admin"
        )
    assert OLD in runtime.discover()


def test_batch_image_delete_preserves_archives_and_batch_backup_delete_preserves_images(setup) -> None:
    service, runtime, clock = setup
    for selected in (OLD, NEW):
        service.backup(selected, runtime.compose())
    service.run(
        queued(
            service,
            clock,
            ReleaseAction(action="delete_images", version_ids=(OLD.id, NEW.id), revision=service.store.settings()[0]),
        )
    )
    assert runtime.discover() == (CURRENT,)
    assert service.store.backup(OLD.id) and service.store.backup(NEW.id)
    runtime.local_pairs = (CURRENT, OLD, NEW)
    service.run(
        queued(
            service,
            clock,
            ReleaseAction(action="delete_backups", version_ids=(OLD.id, NEW.id), revision=service.store.settings()[0]),
        )
    )
    assert service.store.backup(OLD.id) is None and service.store.backup(NEW.id) is None
    assert runtime.discover() == (CURRENT, OLD, NEW)


@pytest.mark.parametrize("operation", ("backup_selected", "delete_backups", "delete_images"))
def test_batch_actions_reject_empty_duplicate_or_mixed_targets(setup, operation) -> None:
    service, _, _ = setup
    for targets, single in (((), None), ((OLD.id, OLD.id), None), ((OLD.id,), OLD.id)):
        with pytest.raises(ReleaseError):
            service.prepare(
                ReleaseAction(action=operation, version_ids=targets, version_id=single, revision=0), "admin"
            )


def test_images_reports_dangling_summary_and_prune_action_runs(setup) -> None:
    service, runtime, clock = setup
    runtime.dangling_count = 3
    runtime.dangling_bytes = 2 * 1024 * 1024
    inventory: Final = service.images()
    assert inventory.dangling_image_count == 3
    assert inventory.dangling_image_bytes == 2 * 1024 * 1024
    assert inventory.supports_unbacked_delete is True
    assert inventory.supports_dangling_prune is True

    with pytest.raises(ReleaseError, match="未备份"):
        service.prepare(ReleaseAction(action="prune_dangling_images", allow_unbacked=True, revision=0), "admin")
    with pytest.raises(ReleaseError, match="说明"):
        service.prepare(ReleaseAction(action="prune_dangling_images", text="nope", revision=0), "admin")

    job: Final = queued(service, clock, ReleaseAction(action="prune_dangling_images", revision=0))
    service.run(job)
    finished: Final = service.store.jobs()[0]
    assert finished.status == "succeeded"
    assert "3 个悬空镜像" in finished.message
    assert "2.00 MB" in finished.message
    assert "prune_dangling_images" in runtime.events
    assert runtime.dangling_count == 0


def test_delete_images_allow_unbacked_only_deletes_unreferenced_old_images(setup) -> None:
    service, runtime, clock = setup
    with pytest.raises(ReleaseError, match="备份"):
        service.prepare(ReleaseAction(action="delete_images", version_ids=(OLD.id,), revision=0), "admin")

    with pytest.raises(ReleaseError, match="当前|引用"):
        service.prepare(
            ReleaseAction(action="delete_images", version_ids=(CURRENT.id,), allow_unbacked=True, revision=0),
            "admin",
        )

    runtime.used_pairs = (NEW.id,)
    with pytest.raises(ReleaseError, match="容器"):
        service.prepare(
            ReleaseAction(action="delete_images", version_ids=(NEW.id,), allow_unbacked=True, revision=0),
            "admin",
        )
    runtime.used_pairs = ()

    failed_job: Final = queued(service, clock, action(service, "guide", text="marker"))
    service.store.save_job(failed_job.model_copy(update={"status": "failed", "recovery_id": NEW.id}))
    with pytest.raises(ReleaseError, match="恢复"):
        service.prepare(
            ReleaseAction(
                action="delete_images",
                version_ids=(NEW.id,),
                allow_unbacked=True,
                revision=service.store.settings()[0],
            ),
            "admin",
        )

    delete_job: Final = queued(
        service,
        clock,
        ReleaseAction(
            action="delete_images",
            version_ids=(OLD.id,),
            allow_unbacked=True,
            revision=service.store.settings()[0],
        ),
    )
    service.run(delete_job)
    assert service.store.jobs()[0].status == "succeeded"
    assert OLD not in runtime.discover()
    assert CURRENT in runtime.discover()


def test_queue_rechecks_current_and_commands_use_selected_commit(setup: tuple[ReleaseService, Runtime, Clock]) -> None:
    service, runtime, clock = setup
    service.backup(OLD, runtime.compose())
    job: Final = queued(service, clock, action(service, "delete", version_id=OLD.id))
    runtime.running = NEW
    service.run(job)
    assert service.store.backup(OLD.id) is not None
    assert service.store.jobs()[0].status == "failed"
    commands: Final = service.commands(OLD.id)
    assert f"git switch -c codex/fix-{OLD.commit[:10]} {OLD.commit}" in commands.branch
    assert f"git revert --no-commit {OLD.commit}..HEAD" in commands.revert
    assert "--merges" in commands.revert and "git status --porcelain" in commands.branch


def test_worker_auth_and_lock(setup: tuple[ReleaseService, Runtime, Clock]) -> None:
    service, _, _ = setup
    with worker_lock(service.store.root), pytest.raises(OSError), worker_lock(service.store.root):
        pass
    with TestClient(release_application(service, "t" * 32)) as client:
        assert client.get("/api/releases").status_code == 401
        assert client.get("/health").status_code == 200
        response: Final = client.get("/api/releases", headers={"Authorization": "Bearer " + "t" * 32})
        assert response.status_code == 200
        assert "compose.json" not in response.text


def test_validation_rejects_paths_docker_socket_and_mixed_commits(tmp_path: Path) -> None:
    with pytest.raises(ValidationError):
        ReleaseStore(tmp_path).path("../other")
    with pytest.raises(ValidationError):
        ReleaseSettings.model_validate({"token": "t" * 32, "docker_host": "tcp://attacker:2375"})
    with pytest.raises(ReleaseError, match="不一致"):
        image_pair((OLD.images[0], CURRENT.images[1]))


def test_inspection_shows_evidence_impacts_and_only_verified_alternatives(
    setup: tuple[ReleaseService, Runtime, Clock],
) -> None:
    service, runtime, _ = setup
    service.backup(OLD, runtime.compose())
    service.backup(NEW, runtime.compose())
    runtime.changed_schema = OLD.id
    runtime.missing_feature = OLD.id
    confirmation: Final = service.prepare(action(service, "apply", version_id=OLD.id), "admin")
    assert confirmation.token == ""
    assert confirmation.rollback is not None
    assert confirmation.rollback.status == "unverified"
    assert confirmation.rollback.alternatives[0].version_id == NEW.id
    assert any("完整日志查询" in item for item in confirmation.rollback.impacts)
    assert not any(event.startswith(("load:", "apply:")) for event in runtime.events)
    assert service.store.jobs() == ()


def test_unchecked_ticket_and_post_confirmation_configuration_change_cannot_apply(
    setup: tuple[ReleaseService, Runtime, Clock],
) -> None:
    service, runtime, clock = setup
    service.backup(OLD, runtime.compose())
    unchecked: Final = service.store.prepare(
        action(service, "apply", version_id=OLD.id), "admin", CURRENT.id, CURRENT.commit
    )
    clock.now += 5
    with pytest.raises(ReleaseError, match="兼容性检查"):
        service.execute(unchecked.token, "admin")
    job: Final = queued(service, clock, action(service, "apply", version_id=OLD.id))
    runtime.configuration = '{"services":{"litellm":{},"account-pool":{"environment":{"SECRET":"do-not-display"}}}}'
    service.run(job)
    assert runtime.running == CURRENT
    assert not any(event.startswith("apply:") for event in runtime.events)
    assert "do-not-display" not in service.store.jobs()[0].model_dump_json()


@pytest.mark.parametrize("command", ([], ["--use_v2_migration_resolver", "--use_prisma_db_push"]))
def test_unsafe_startup_is_blocked_without_returning_configuration(command: list[str]) -> None:
    config: Final = json.dumps(
        {"services": {"litellm": {"command": command, "environment": {"SECRET": "do-not-display"}}, "account-pool": {}}}
    ).encode()
    checks: Final = configuration_checks(config, config)
    assert next(item for item in checks if item.key == "migration").status == "blocked"
    assert "do-not-display" not in str(checks)


def test_missing_evidence_is_never_reported_as_compatible() -> None:
    empty: Final = RollbackEvidence("", "", "", "", "", ())
    assert all(check.status == "unverified" for check in compare_evidence(empty, empty))


def test_rollback_ignores_docker_mount_order_but_preserves_actual_configuration_changes(setup) -> None:
    service, runtime, clock = setup
    original = json.loads(runtime.compose())
    original["services"]["litellm"]["volumes"] = [
        {"type": "bind", "source": "/current/config", "target": "/config", "read_only": True},
        {"type": "volume", "source": "logs", "target": "/logs", "read_only": False},
    ]
    original["services"]["litellm"]["ports"] = [
        {"target": 4000, "published": "4000", "host_ip": "127.0.0.1"},
        {"target": 4001, "published": "4001", "host_ip": "127.0.0.1"},
    ]
    runtime.configuration = json.dumps(original)
    service.backup(OLD, runtime.running_compose())
    confirmation = service.prepare(action(service, "apply", version_id=OLD.id), "admin")
    reordered = json.loads(runtime.configuration)
    reordered["services"]["litellm"]["volumes"].reverse()
    reordered["services"]["litellm"]["ports"].reverse()
    runtime.configuration = json.dumps(reordered, sort_keys=True, indent=2)
    before = json.dumps(original).encode()
    after = runtime.running_compose()
    assert all(check.status == "compatible" for check in configuration_checks(before, after))
    evidence = runtime.evidence(CURRENT)
    assert evidence_state(evidence, before, "backup") == evidence_state(evidence, after, "backup")
    clock.now += 5
    service.run(service.execute(confirmation.token, "admin"))
    assert runtime.running == OLD
    assert service.store.jobs()[0].status == "succeeded"
    for field, value in (("source", "another-volume"), ("read_only", True)):
        changed = json.loads(after)
        changed["services"]["litellm"]["volumes"][0][field] = value
        assert evidence_state(evidence, after, "backup") != evidence_state(
            evidence, json.dumps(changed).encode(), "backup"
        )
    changed_command = json.loads(after)
    changed_command["services"]["litellm"]["command"].append("--skip_db")
    assert evidence_state(evidence, after, "backup") != evidence_state(
        evidence, json.dumps(changed_command).encode(), "backup"
    )


def test_old_backup_fingerprint_is_not_an_execution_gate(setup) -> None:
    service, runtime, clock = setup
    original = service.backup(OLD, runtime.compose())
    legacy = original.model_copy(update={"schema_fingerprint": "old-path-dependent-fingerprint"})
    service.store.save_backup(legacy)
    service.run(queued(service, clock, action(service, "apply", version_id=OLD.id)))
    assert runtime.running == OLD
    assert service.store.jobs()[0].status == "succeeded"
    assert service.store.backup(OLD.id) == legacy


def test_inspection_imports_missing_image_from_verified_backup_without_starting_it(setup) -> None:
    service, runtime, _ = setup
    service.backup(OLD, runtime.compose())
    runtime.missing_image = OLD.id
    confirmation = service.prepare(action(service, "apply", version_id=OLD.id), "admin")
    assert confirmation.rollback.status == "compatible"
    assert runtime.running == CURRENT
    assert runtime.events == ("export:" + OLD.id, "load:" + OLD.id)


@pytest.mark.parametrize("fail_start", [False, True])
def test_forced_rollback_requires_explicit_bound_confirmation_and_preserves_current_configuration(
    setup, fail_start
) -> None:
    service, runtime, clock = setup
    service.backup(OLD, runtime.compose())
    runtime.changed_schema = OLD.id
    runtime.configuration = json.dumps(
        {
            "services": {
                "litellm": {
                    "command": ["--use_v2_migration_resolver"],
                    "entrypoint": ["docker/prod_entrypoint.sh"],
                    "environment": {"DATABASE_URL": "current-private-value"},
                },
                "account-pool": {},
            }
        }
    )
    ordinary = service.prepare(action(service, "apply", version_id=OLD.id), "admin")
    assert ordinary.token == "" and ordinary.rollback.force_allowed
    with pytest.raises(ReleaseError, match="确认版本"):
        service.prepare(action(service, "apply", version_id=OLD.id, force=True), "admin")
    forced = action(service, "apply", version_id=OLD.id, force=True, force_acknowledgement=OLD.commit)
    confirmation = service.prepare(forced, "admin")
    assert confirmation.delay_seconds == 10 and confirmation.token
    assert "current-private-value" not in confirmation.model_dump_json()
    with pytest.raises(ReleaseError, match="倒计时"):
        service.execute(confirmation.token, "admin")
    clock.now += 10
    runtime.fail_apply = OLD.id if fail_start else None
    service.run(service.execute(confirmation.token, "admin"))
    assert runtime.running == (CURRENT if fail_start else OLD)
    assert service.store.jobs()[0].status == ("recovered" if fail_start else "succeeded")
    assert service.store.backup(CURRENT.id) is not None


@pytest.mark.parametrize("failure", ["archive", "startup", "configuration_after_confirm"])
def test_forced_rollback_never_bypasses_integrity_startup_or_stale_state(setup, failure) -> None:
    service, runtime, clock = setup
    service.backup(OLD, runtime.compose())
    runtime.changed_schema = OLD.id
    request = action(service, "apply", version_id=OLD.id, force=True, force_acknowledgement=OLD.commit)
    if failure == "archive":
        service.store.path(OLD.id).joinpath("images.tar.gz").write_bytes(b"broken")
    elif failure == "startup":
        runtime.configuration = (
            runtime.compose().decode().replace("--use_v2_migration_resolver", "--use_prisma_db_push")
        )
    if failure != "configuration_after_confirm":
        with pytest.raises(ReleaseError):
            service.prepare(request, "admin")
    else:
        job = queued(service, clock, request)
        runtime.configuration = (
            runtime.compose()
            .decode()
            .replace('"account-pool": {}', '"account-pool": {"environment": {"NEW": "value"}}')
        )
        service.run(job)
        assert service.store.jobs()[0].status == "failed"
    assert runtime.running == CURRENT
    assert not any(event.startswith("apply:") for event in runtime.events)


def test_unsafe_manager_startup_is_blocked_and_cannot_be_forced(setup):
    service, runtime, clock = setup
    service.backup(OLD, runtime.compose())
    runtime.unsafe_startup = OLD.id
    confirmation = service.prepare(action(service, "apply", version_id=OLD.id), "admin")
    assert confirmation.rollback.status == "blocked"
    assert confirmation.rollback.force_allowed is False
    assert confirmation.token == ""
    with pytest.raises(ReleaseError):
        service.prepare(action(service, "apply", version_id=OLD.id, force=True,
                               force_acknowledgement=OLD.commit), "admin")
    assert not any(event.startswith("apply:") for event in runtime.events)


def test_skip_compatibility_cannot_execute_unsafe_manager_startup(setup):
    service, runtime, clock = setup
    service.backup(OLD, runtime.compose())
    bypassed = ReleaseService(service.store, runtime, 0, skip_compatibility_checks=True)
    job = queued(bypassed, clock, action(bypassed, "apply", version_id=OLD.id))
    runtime.unsafe_startup = OLD.id
    bypassed.run(job)
    assert service.store.jobs()[0].status == "failed"
    assert not any(event.startswith("apply:") for event in runtime.events)


@pytest.mark.parametrize("fail", [False, True])
def test_selected_card_update_uses_confirmed_job_without_deploying_or_backing_up_product(setup, monkeypatch, fail):
    from uuid import UUID
    service, runtime, clock = setup
    ids = (UUID(int=1), UUID(int=2))
    calls = []
    monkeypatch.setattr(runtime, "pull", lambda tag: runtime.running)
    def rollout(pair, configuration, progress, *, card_ids=None):
        assert pair == CURRENT and card_ids == ids
        calls.append(card_ids)
        progress("selected card")
        if fail:
            raise ReleaseError("card failed; gate retained")
    monkeypatch.setattr(runtime, "rollout_cards", rollout, raising=False)
    job = queued(service, clock, ReleaseAction(action="upgrade_cards", card_ids=ids, revision=0))
    service.run(job)
    saved = service.store.jobs()[0]
    assert saved.status == ("failed" if fail else "succeeded")
    assert calls == [ids]
    assert runtime.events == ()
    assert runtime.running == CURRENT


@pytest.mark.parametrize("operation,ids", [("upgrade_cards", None), ("scan", ("00000000-0000-0000-0000-000000000001",)),
    ("upgrade_cards", ("00000000-0000-0000-0000-000000000001",) * 2)])
def test_card_update_rejects_missing_unrelated_or_duplicate_selection(setup, operation, ids):
    service, _, _ = setup
    with pytest.raises(ReleaseError):
        service.prepare(ReleaseAction(action=operation, card_ids=ids, revision=0), "admin")
