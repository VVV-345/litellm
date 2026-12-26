"""本模块串行执行备份、恢复和清理，先持久化恢复点再替换业务服务。"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import time
from collections.abc import Callable
from pathlib import Path
from typing import Final, Protocol
from uuid import UUID

from account_pool.release_compatibility import (
    RollbackEvidence,
    canonical_configuration,
    compare_evidence,
    configuration_checks,
    evidence_state,
)
from account_pool.release_database import ReleaseDatabase
from account_pool.release_models import (
    DatabaseSnapshot,
    LocalReleaseVersion,
    ReleaseAction,
    ReleaseBackup,
    ReleaseCandidate,
    ReleaseCommands,
    ReleaseConfirmation,
    ReleaseImageView,
    ReleaseJob,
    ReleasePair,
    ReleaseVersion,
    ReleaseView,
    RollbackAlternative,
    RollbackCheck,
    RollbackInspection,
    RuntimeCardsView,
)
from account_pool.release_runtime import PRODUCT_REPOSITORY
from account_pool.release_store import (
    DEFAULT_GUIDE,
    ReleaseDownloadError,
    ReleaseError,
    ReleaseStore,
    file_hash,
    write_private,
)


class ReleaseRuntime(Protocol):
    def run(self, *args: str, timeout: int = 120) -> bytes: ...
    def current(self) -> ReleasePair: ...
    def discover(self) -> tuple[ReleasePair, ...]: ...
    def image_users(self, pair: ReleasePair) -> tuple[str, ...]: ...
    def remove_images(self, pair: ReleasePair) -> None: ...
    def dangling_images_summary(self) -> tuple[int, int]: ...
    def prune_dangling_images(self) -> tuple[int, int]: ...
    def compose(self) -> bytes: ...
    def product_configuration(self, pair: ReleasePair, configuration: bytes) -> bytes: ...
    def manager_startup_check(self, pair: ReleasePair) -> RollbackCheck: ...
    def running_compose(self) -> bytes: ...
    def export(self, pair: ReleasePair, destination: Path) -> None: ...
    def fingerprint(self, pair: ReleasePair) -> str: ...
    def is_oauth_browser_schema_upgrade(self, current: ReleasePair, target: ReleasePair) -> bool: ...

    def is_forward_compatible_upgrade(self, current: ReleasePair, target: ReleasePair) -> bool: ...

    def is_additive_manager_schema_upgrade(self, current: ReleasePair, target: ReleasePair) -> bool: ...
    def evidence(self, pair: ReleasePair) -> RollbackEvidence: ...
    def load(self, pair: ReleasePair, archive: Path) -> None: ...
    def preflight_apply(self, pair: ReleasePair) -> None: ...
    def apply(self, pair: ReleasePair, configuration: bytes) -> None: ...
    def pull(self, tag: str) -> ReleasePair: ...
    def pull_candidate(self, candidate: ReleaseCandidate) -> ReleasePair: ...
    def check_health(self, pair: ReleasePair) -> None: ...
    def rollout_cards(
        self, pair: ReleasePair, configuration: bytes, progress: Callable[[str], None],
        *, card_ids: tuple[UUID, ...] | None = None,
    ) -> None: ...
    def runtime_cards(self) -> RuntimeCardsView: ...


def _format_bytes(value: int) -> str:
    size: Final = max(0, value)
    if size >= 1024**3:
        return f"{size / 1024**3:.2f} GB"
    if size >= 1024**2:
        return f"{size / 1024**2:.2f} MB"
    if size >= 1024:
        return f"{size / 1024:.1f} KB"
    return f"{size} B"


class ReleaseService:
    def __init__(
        self,
        store: ReleaseStore,
        runtime: ReleaseRuntime,
        reserve_bytes: int = 1024**3,
        database: ReleaseDatabase | None = None,
        skip_compatibility_checks: bool = False,
    ) -> None:
        self.store: Final = store
        self.runtime: Final = runtime
        self.reserve_bytes: Final = reserve_bytes
        self.database: Final = database
        self.skip_compatibility_checks: Final = skip_compatibility_checks

    def view(self) -> ReleaseView:
        current: Final = self.current_or_none()
        problems: Final = () if current else ("无法识别当前运行的配套版本，请检查容器状态与部署项目名",)
        return self._view(current, problems)

    def images(self) -> ReleaseImageView:
        current: Final = self.runtime.current()
        pairs: Final = {pair.id: pair for pair in (current, *self.runtime.discover())}
        dangling_count, dangling_bytes = self.runtime.dangling_images_summary()
        return ReleaseImageView(
            revision=self.store.settings()[0],
            versions=tuple(
                LocalReleaseVersion(
                    pair=pair,
                    current=pair.id == current.id,
                    backed_up=backup is not None and self.available(backup),
                    image_users=self.runtime.image_users(pair),
                    protected_reason="被故障恢复任务引用" if self._recovery_protected(pair.id) else None,
                )
                for pair in pairs.values()
                for backup in (self.store.backup(pair.id),)
            ),
            dangling_image_count=dangling_count,
            dangling_image_bytes=dangling_bytes,
            supports_unbacked_delete=True,
            supports_dangling_prune=True,
        )

    def _recovery_protected(self, version_id: str) -> bool:
        return any(
            item.recovery_id == version_id and item.status in ("failed", "running", "interrupted")
            for item in self.store.jobs()
        )

    def _batch_targets(self, action: ReleaseAction, current: ReleasePair) -> tuple[ReleasePair, ...]:
        if not action.version_ids or len(set(action.version_ids)) != len(action.version_ids) or action.version_id:
            raise ReleaseError("请选择不重复的版本，批量操作不能混用单个版本")
        candidates: Final = (
            tuple(backup.pair for _, backup, _ in self.store.entries() if backup)
            if action.action == "delete_backups"
            else (current, *self.runtime.discover())
        )
        known: Final = {pair.id: pair for pair in candidates}
        if any(identifier not in known for identifier in action.version_ids):
            raise ReleaseError("所选版本已变化，请重新扫描")
        selected: Final = tuple(known[identifier] for identifier in action.version_ids)
        for pair in selected:
            if action.action == "backup_selected":
                continue
            if pair.id == current.id or self._recovery_protected(pair.id):
                raise ReleaseError("当前版本或故障恢复引用的版本不能删除")
            if action.action == "delete_images":
                if self.runtime.image_users(pair):
                    raise ReleaseError("镜像被容器引用，不能删除")
                if not action.allow_unbacked:
                    if (backup := self.store.backup(pair.id)) is None:
                        raise ReleaseError("请先备份所选镜像，再删除本机镜像")
                    self.verify(backup)
        return selected

    def current_or_none(self) -> ReleasePair | None:
        try:
            return self.runtime.current()
        except (ReleaseError, ValueError):
            return None

    def _view(self, current: ReleasePair | None, problems: tuple[str, ...]) -> ReleaseView:
        revision, guide = self.store.settings()
        entries: Final = self.store.entries()
        versions: Final = tuple(
            ReleaseVersion(
                pair=backup.pair,
                note=note,
                current=current is not None and backup.pair.id == current.id,
                backup=backup,
                available=self.available(backup),
                problem=None if self.available(backup) else "备份文件缺失或大小不符，请重新扫描备份",
            )
            for _, backup, note in entries
            if backup is not None
        )
        current_entry: Final = (
            (
                ReleaseVersion(
                    pair=current,
                    current=True,
                    note=next((note for identifier, _, note in entries if identifier == current.id), ""),
                ),
            )
            if current is not None and not any(version.current for version in versions)
            else ()
        )
        jobs: Final = self.store.jobs()
        return ReleaseView(
            current=current,
            versions=current_entry + versions,
            guide=guide,
            default_guide=DEFAULT_GUIDE,
            revision=revision,
            location=str(self.store.root / "backups"),
            free_bytes=shutil.disk_usage(self.store.root).free,
            job=jobs[0] if jobs else None,
            problems=problems,
            database_backups_enabled=self.database is not None,
        )

    def available(self, backup: ReleaseBackup) -> bool:
        directory: Final = self.store.path(backup.pair.id)
        archive: Final = directory / "images.tar.gz"
        config: Final = directory / "compose.json"
        return (
            archive.is_file()
            and not archive.is_symlink()
            and archive.stat().st_size == backup.archive_bytes
            and config.is_file()
            and not config.is_symlink()
        )

    def verify(self, backup: ReleaseBackup) -> Path:
        directory: Final = self.store.path(backup.pair.id)
        if not self.available(backup):
            raise ReleaseError("备份文件缺失或大小不符，未切换版本")
        if (
            file_hash(directory / "images.tar.gz") != backup.archive_sha256
            or file_hash(directory / "compose.json") != backup.compose_sha256
        ):
            raise ReleaseError("备份校验失败，文件可能损坏，未切换版本")
        return directory

    def prepare(self, action: ReleaseAction, actor: str) -> ReleaseConfirmation:
        batch: Final = action.action in ("backup_selected", "delete_backups", "delete_images")
        if (action.action == "upgrade_cards") != (action.card_ids is not None):
            raise ReleaseError("逐卡升级必须指定卡片，其他操作不接受卡片编号")
        if action.card_ids is not None and len(frozenset(action.card_ids)) != len(action.card_ids):
            raise ReleaseError("逐卡升级不能包含重复卡片")
        if action.version_ids and not batch:
            raise ReleaseError("此操作不接受批量版本")
        if action.candidate is not None and (action.action != "deploy" or action.tag != action.candidate.commit):
            raise ReleaseError("固定镜像信息只能用于对应版本部署")
        if action.action != "apply" and (action.force or action.force_acknowledgement):
            raise ReleaseError("只有程序回退支持强制确认")
        if not action.force and action.force_acknowledgement:
            raise ReleaseError("普通回退不接受强制确认内容")
        if action.allow_unbacked and action.action != "delete_images":
            raise ReleaseError("只有删除本机镜像支持允许删除未备份镜像")
        if action.action != "restore_data" and action.snapshot_id is not None:
            raise ReleaseError("只有数据库恢复接受快照编号")
        view: Final = self.view()
        if view.job and view.job.status in ("queued", "running"):
            raise ReleaseError("已有任务正在执行，请等待完成")
        if (
            view.job
            and view.job.phase == "需要人工恢复"
            and action.action != "recover"
            and (self.database is not None or view.job.database_recovery is not None)
        ):
            raise ReleaseError("上次恢复尚未完成，请先使用服务器 recover 入口，保留现场和恢复点")
        if view.revision != action.revision:
            raise ReleaseError("页面数据已更新，请刷新后重试")
        if action.action == "upgrade_cards" and (view.current is None or action.text):
            raise ReleaseError("逐卡升级需要可识别的当前版本，不接受额外说明")
        if batch:
            if view.current is None:
                raise ReleaseError("无法识别当前运行版本")
            self._batch_targets(action, view.current)
            if action.text:
                raise ReleaseError("此操作不接受说明内容")
        if action.action in ("apply", "delete", "note", "restore_data"):
            selected: Final = next((version for version in view.versions if version.pair.id == action.version_id), None)
            if selected is None:
                raise ReleaseError("版本不存在")
            if action.action in ("apply", "delete", "restore_data") and selected.current:
                raise ReleaseError("当前运行版本不能重复应用或删除")
            if action.action in ("apply", "delete", "restore_data") and view.current is None:
                raise ReleaseError("无法识别当前版本，暂停应用和删除")
            if action.action == "apply" and not selected.available:
                raise ReleaseError("该版本没有完整的镜像备份")
        if action.action == "deploy" and (not action.tag or view.current is None):
            raise ReleaseError("请指定新版本 commit 标签并检查当前运行状态")
        if action.action == "recover" and not (
            view.job and view.job.status == "failed" and view.job.phase == "需要人工恢复" and view.job.recovery_id
        ):
            raise ReleaseError("没有需要人工恢复的失败任务")
        if action.action in ("apply", "delete", "scan", "deploy", "recover", "restore_data", "prune_dangling_images") and action.text:
            raise ReleaseError("此操作不接受说明内容")
        if action.action not in ("apply", "delete", "note", "restore_data") and action.version_id is not None:
            raise ReleaseError("此操作不接受目标版本")
        if action.action != "deploy" and action.tag is not None:
            raise ReleaseError("此操作不接受镜像标签")
        if action.action == "note" and len(action.text) > 500:
            raise ReleaseError("版本备注最多 500 字")
        if action.action == "restore_data":
            snapshot, state = self.inspect_data_restore(action)
            if self.runtime.current().id != view.current.id or self.store.settings()[0] != action.revision:
                raise ReleaseError("检查期间版本或快照发生变化，请重新确认")
            data_prepared: Final = self.store.prepare(
                action,
                actor,
                view.current.id if view.current else None,
                view.current.commit if view.current else None,
                state,
            )
            return data_prepared.model_copy(update={"database_snapshot": snapshot})
        if action.action == "apply" and view.current is not None:
            if self.skip_compatibility_checks:
                selected: Final = next(version for version in view.versions if version.pair.id == action.version_id)
                report: Final = RollbackInspection(
                    current_commit=view.current.commit,
                    target_commit=selected.pair.commit,
                    status="unverified",
                    checks=(),
                    impacts=("已按发布器配置跳过兼容性检查，仅保留备份、确认、健康检查和失败恢复。",),
                )
                prepared: Final = self.store.prepare(
                    action,
                    actor,
                    view.current.id,
                    view.current.commit,
                    "compatibility-bypassed",
                )
                return prepared.model_copy(update={"rollback": report, "compatibility_bypassed": True})
            report, state = self.inspect_rollback(view.current, action.version_id or "", alternatives=True)
            if self.runtime.current().id != view.current.id or self.store.settings()[0] != action.revision:
                raise ReleaseError("检查期间版本或备份发生变化，请重新检查")
            if action.force and (not report.force_allowed or action.force_acknowledgement != report.target_commit):
                raise ReleaseError("强制回退条件不满足，或确认版本不一致；请重新检查")
            if report.status != "compatible" and not action.force:
                return ReleaseConfirmation(
                    token="", action=action, delay_seconds=5, current_commit=view.current.commit, rollback=report
                )
            prepared: Final = self.store.prepare(action, actor, view.current.id, view.current.commit, state)
            return prepared.model_copy(update={"rollback": report})
        prepared: Final = self.store.prepare(
            action, actor, view.current.id if view.current else None, view.current.commit if view.current else None
        )
        return prepared.model_copy(
            update={"compatibility_bypassed": self.skip_compatibility_checks and action.action == "deploy"}
        )

    def inspect_rollback(
        self,
        current: ReleasePair,
        version_id: str,
        *,
        alternatives: bool = False,
    ) -> tuple[RollbackInspection, str]:
        saved: Final = self.store.backup(version_id)
        if saved is None:
            raise ReleaseError("目标备份不存在")
        configuration: Final = self.runtime.running_compose()
        try:
            evidence: Final = self.runtime.evidence(current)
        except (ReleaseError, ValueError):
            return RollbackInspection(
                current_commit=current.commit,
                target_commit=saved.pair.commit,
                status="unverified",
                checks=(
                    RollbackCheck(
                        key="current",
                        title="当前版本检查依据",
                        status="unverified",
                        detail="无法读取当前镜像的结构与读写代码，请检查部署服务后重试。",
                    ),
                ),
                impacts=("当前版本检查未完成，暂时无法比较功能影响。",),
            ), ""
        checks, impacts, state = self._inspect_backup(saved, evidence, configuration)
        status: Final = (
            "blocked"
            if any(item.status == "blocked" for item in checks)
            else ("unverified" if any(item.status == "unverified" for item in checks) else "compatible")
        )
        candidates: Final = (
            tuple(
                (backup, note)
                for _, backup, note in self.store.entries()
                if backup and backup.pair.id not in (current.id, version_id) and self.available(backup)
            )
            if alternatives
            else ()
        )
        # 每次最多核对五个近期备份，未检查的版本不列为推荐，避免拖住管理接口。
        recommendations: Final = tuple(
            RollbackAlternative(version_id=backup.pair.id, commit=backup.pair.commit, note=note)
            for backup, note in candidates[:5]
            for candidate_checks, _, _ in (self._inspect_backup(backup, evidence, configuration),)
            if all(item.status == "compatible" for item in candidate_checks)
        )
        return RollbackInspection(
            current_commit=current.commit,
            target_commit=saved.pair.commit,
            status=status,
            force_allowed=bool(state) and status == "unverified" and all(item.status != "blocked" for item in checks),
            checks=checks,
            impacts=impacts,
            alternatives=recommendations,
            alternatives_checked=min(5, len(candidates)),
            alternatives_total=len(candidates),
        ), state

    def _inspect_backup(
        self,
        saved: ReleaseBackup,
        current: RollbackEvidence,
        configuration: bytes,
    ) -> tuple[tuple[RollbackCheck, ...], tuple[str, ...], str]:
        try:
            directory: Final = self.verify(saved)
        except ReleaseError as error:
            return (
                (RollbackCheck(key="backup", title="镜像备份完整性", status="blocked", detail=str(error)),),
                ("备份无法读取，尚不能确认目标版本的功能差异。",),
                "",
            )
        try:
            try:
                target: Final = self.runtime.evidence(saved.pair)
            except (ReleaseError, ValueError):
                self.runtime.load(saved.pair, directory / "images.tar.gz")
                return self._inspect_loaded_backup(saved, current, configuration, directory)
            return self._inspect_loaded_backup(saved, current, configuration, directory, target)
        except (ReleaseError, ValueError, KeyError):
            return (
                (
                    RollbackCheck(
                        key="evidence",
                        title="镜像兼容性证据",
                        status="unverified",
                        detail="目标镜像检查依据无法读取，不能强制跳过备份和启动检查。",
                    ),
                ),
                ("目标镜像缺少可读取的检查依据，无法确认具体功能影响。",),
                "",
            )

    def _inspect_loaded_backup(
        self,
        saved: ReleaseBackup,
        current: RollbackEvidence,
        configuration: bytes,
        directory: Path,
        evidence: RollbackEvidence | None = None,
    ) -> tuple[tuple[RollbackCheck, ...], tuple[str, ...], str]:
        try:
            target: Final = evidence if evidence is not None else self.runtime.evidence(saved.pair)
            target_config: Final = (directory / "compose.json").read_bytes()
            checks: Final = (
                RollbackCheck(
                    key="backup",
                    title="镜像备份完整性",
                    status="compatible",
                    detail="两份镜像归档与部署配置的校验和通过。",
                ),
                *compare_evidence(current, target),
                *configuration_checks(configuration, target_config),
                self.runtime.manager_startup_check(saved.pair),
                RollbackCheck(
                    key="fingerprint",
                    title="备份结构记录",
                    status="compatible",
                    detail="已从目标镜像重新提取检查依据；旧备份的历史指纹仅作记录，不覆盖原备份。",
                ),
            )
            missing: Final = tuple(
                f"{feature}：目标镜像未检测到对应实现，回退后该功能可能不可用。"
                for feature in current.features
                if feature not in target.features
            )
            impacts: Final = missing + (
                "功能检查覆盖密钥显示、完整日志、请求耗时、卡片路由与版本管理接口；其他历史行为差异尚未验证。",
                "回退时会短暂中断请求，健康检查失败会尝试恢复原运行版本。",
                "仅替换程序镜像，继续使用当前部署配置、数据库、认证文件和日志，不恢复数据快照。",
            )
            return (
                checks,
                impacts,
                evidence_state(current, configuration, evidence_state(target, target_config, saved.archive_sha256)),
            )
        except (ReleaseError, ValueError, KeyError):
            return (
                (
                    RollbackCheck(
                        key="evidence",
                        title="镜像兼容性证据",
                        status="unverified",
                        detail="本机目标镜像或结构文件无法读取，请先扫描备份并确认镜像可用。",
                    ),
                ),
                ("目标镜像缺少可读取的检查依据，无法确认具体功能影响。",),
                "",
            )

    def execute(self, token: str, actor: str, acknowledgement: str = "") -> ReleaseJob:
        view: Final = self.view()
        return self.store.consume(token, actor, view.current.id if view.current else None, acknowledgement)

    def inspect_data_restore(self, action: ReleaseAction) -> tuple[DatabaseSnapshot, str]:
        saved: Final = self.store.backup(action.version_id or "")
        if self.database is None or saved is None or saved.database_snapshot is None:
            raise ReleaseError("没有启用数据库备份或目标版本没有对应快照，不能恢复历史数据")
        snapshot: Final = saved.database_snapshot
        if (
            saved.configuration_source != "running"
            or snapshot.version_id != saved.pair.id
            or action.snapshot_id != snapshot.id
        ):
            raise ReleaseError("快照不属于目标运行版本或已更新，请重新确认")
        directory: Final = self.verify(saved)
        self.database.verify(directory, snapshot)
        try:
            self.runtime.evidence(saved.pair)
        except (ReleaseError, ValueError):
            self.runtime.load(saved.pair, directory / "images.tar.gz")
        configuration: Final = self.runtime.running_compose()
        if any(
            item.status != "compatible"
            for item in configuration_checks(configuration, (directory / "compose.json").read_bytes())
        ):
            raise ReleaseError("部署配置、加密密钥或数据位置已变化，不能自动恢复数据库")
        contracts: Final = compare_evidence(
            self.runtime.evidence(self.runtime.current()), self.runtime.evidence(saved.pair)
        )
        if any(item.status != "compatible" for item in contracts if item.key in ("credentials", "logs")):
            raise ReleaseError("认证文件或外部日志的读写协议存在差异，数据库快照不能覆盖这些变化")
        state: Final = hashlib.sha256(
            saved.model_dump_json().encode()
            + json.dumps(canonical_configuration(configuration), sort_keys=True).encode()
        ).hexdigest()
        return snapshot, state

    def capture_database(self, saved: ReleaseBackup) -> ReleaseBackup:
        if self.database is None:
            return saved
        if saved.configuration_source != "running" or self.runtime.current().id != saved.pair.id:
            raise ReleaseError("只能为当前运行版本创建数据库快照，不能给历史镜像补造快照")
        directory: Final = self.verify(saved)
        snapshot: Final = self.database.capture(directory, saved.pair.id)
        if self.runtime.current().id != saved.pair.id:
            raise ReleaseError("数据库备份期间运行版本改变，未替换快照记录")
        updated: Final = saved.model_copy(update={"database_snapshot": snapshot})
        write_private(directory / "manifest.json", updated.model_dump_json().encode())
        self.store.save_backup(updated)
        # 数据库一直变化，不能沿用镜像的去重规则；先发布新记录，再清理未被恢复任务引用的旧文件。
        retained: Final = {item.filename for item in snapshot.files} | {
            item.filename
            for job in self.store.jobs()
            if job.database_recovery and job.status not in ("succeeded", "recovered")
            for item in job.database_recovery.files
        }
        for path in directory.iterdir():
            if (
                re.fullmatch(r"database-[a-f0-9]{32}-(db|account-pool-db)\.dump", path.name)
                and path.name not in retained
            ):
                if not path.is_symlink() and path.is_file():
                    path.unlink()
        return updated

    def backup(self, pair: ReleasePair, configuration: bytes, *, imported: bool = False) -> ReleaseBackup:
        existing: Final = self.store.backup(pair.id)
        if existing:
            try:
                self.verify(existing)
                refreshed_fingerprint: Final = self.runtime.fingerprint(pair)
                if (
                    imported or hashlib.sha256(configuration).hexdigest() == existing.compose_sha256
                ) and refreshed_fingerprint == existing.schema_fingerprint:
                    return existing
                # 同一镜像的配置可能已修改，只更新运行配置，不重复导出大归档。
                refreshed: Final = existing.model_copy(
                    update={
                        "compose_sha256": existing.compose_sha256
                        if imported
                        else hashlib.sha256(configuration).hexdigest(),
                        "configuration_source": existing.configuration_source if imported else "running",
                        "schema_fingerprint": refreshed_fingerprint,
                    }
                )
                if not imported:
                    write_private(self.store.path(pair.id) / "compose.json", configuration)
                write_private(self.store.path(pair.id) / "manifest.json", refreshed.model_dump_json().encode())
                self.store.save_backup(refreshed)
                return refreshed
            except ReleaseError:
                pass
        required: Final = sum(image.size for image in pair.images) + self.reserve_bytes
        if shutil.disk_usage(self.store.root).free < required:
            raise ReleaseError("可用空间不足，备份已停止，当前运行版本保持不变")
        directory: Final = self.store.path(pair.id)
        directory.mkdir(exist_ok=True, mode=0o700)
        pending: Final = directory / "images.pending.gz"
        try:
            fingerprint: Final = self.runtime.fingerprint(pair)
            self.runtime.export(pair, pending)
            if not pending.is_file() or pending.stat().st_size == 0:
                raise ReleaseError("镜像归档为空，备份失败")
            archive_hash: Final = file_hash(pending)
            pending.replace(directory / "images.tar.gz")
            write_private(directory / "compose.json", configuration)
            record: Final = ReleaseBackup(
                pair=pair,
                created_at=time.time(),
                archive_bytes=(directory / "images.tar.gz").stat().st_size,
                archive_sha256=archive_hash,
                compose_sha256=file_hash(directory / "compose.json"),
                schema_fingerprint=fingerprint,
                configuration_source="imported_current" if imported else "running",
            )
            write_private(directory / "manifest.json", record.model_dump_json().encode())
            self.store.save_backup(record)
            return record
        finally:
            pending.unlink(missing_ok=True)

    def phase(self, job: ReleaseJob, phase: str, recovery_id: str | None = None) -> ReleaseJob:
        updated: Final = job.model_copy(
            update={"phase": phase, "updated_at": time.time(), "recovery_id": recovery_id or job.recovery_id}
        )
        self.store.save_job(updated)
        return updated

    def restore(self, backup: ReleaseBackup) -> None:
        self._restore_recovery(backup, None)

    def run(self, job: ReleaseJob) -> None:
        active: Final = self.store.start_job(job)
        if active is None:
            return
        try:
            self._perform(active)
        except Exception as error:  # noqa: BLE001  # 保存故障状态并尝试恢复，不能让后台任务静默消失。
            latest: Final = next(item for item in self.store.jobs() if item.id == active.id)
            safe: Final = (
                str(error)
                if isinstance(error, ReleaseError)
                else "执行失败，请检查部署管理服务；未显示可能包含凭据的底层错误"
            )
            if latest.recovery_id and latest.phase in ("替换服务并检查健康", "恢复原运行版本", "恢复数据库"):
                self._recover(latest, safe)
            elif latest.phase == "暂停业务并备份数据库":
                self._resume_database_backup(latest, safe)
            else:
                self.store.save_job(
                    latest.model_copy(
                        update={
                            "status": "failed",
                            "message": safe,
                            "updated_at": time.time(),
                            "retryable": isinstance(error, ReleaseDownloadError),
                        }
                    )
                )
            return
        completed: Final = next(item for item in self.store.jobs() if item.id == active.id)
        self.store.save_job(
            completed.model_copy(update={"status": "succeeded", "phase": "完成", "updated_at": time.time()})
        )

    def _backup_current(self, job: ReleaseJob, current: ReleasePair) -> None:
        self.phase(job, "备份当前运行版本")
        saved_current: Final = self.backup(current, self.runtime.running_compose())
        if self.database is not None:
            self.database.preflight()
            self.phase(job, "暂停业务并备份数据库", saved_current.pair.id)
            self.database.stop()
            self.capture_database(saved_current)
            self.database.start()
            self.runtime.check_health(current)
            self.phase(job, "数据库备份完成")

    def _delete_backup(self, job: ReleaseJob, current: ReleasePair, version_id: str | None) -> None:
        if not version_id or version_id == current.id:
            raise ReleaseError("当前运行版本不能删除")
        if any(
            item.recovery_id == version_id and item.status in ("failed", "running", "interrupted")
            for item in self.store.jobs()
        ):
            raise ReleaseError("该版本仍被故障恢复任务引用，不能删除")
        self.phase(job, "删除镜像备份文件")
        directory: Final = self.store.path(version_id)
        if directory.exists():
            # 只删除受控备份目录的固定文件，不递归跟随路径或符号链接。
            expected: Final = {"images.tar.gz", "images.pending.gz", "compose.json", "manifest.json"}
            if any(
                (
                    path.name not in expected
                    and not re.fullmatch(r"database-[a-f0-9]{32}-(db|account-pool-db)\.dump", path.name)
                )
                or path.is_dir()
                or path.is_symlink()
                for path in directory.iterdir()
            ):
                raise ReleaseError("备份目录包含异常文件，停止删除")
            for path in directory.iterdir():
                path.unlink()
            directory.rmdir()
        self.store.remove(version_id)

    def _perform(self, job: ReleaseJob) -> None:
        if job.automatic and self.database is None:
            raise ReleaseError("自动部署需要数据库备份，未替换服务")
        action: Final = job.action
        if action.action in ("note", "guide"):
            self.store.edit(action)
            return
        if action.action == "recover":
            observed: Final = self.current_or_none()
            if (observed.id if observed else None) != job.expected_current_id:
                raise ReleaseError("确认后运行版本已变化，请重新操作")
            failed: Final = next((item for item in self.store.jobs() if item.id != job.id), None)
            saved_recovery: Final = (
                self.store.backup(failed.recovery_id)
                if failed and failed.status == "failed" and failed.phase == "需要人工恢复" and failed.recovery_id
                else None
            )
            if saved_recovery is None:
                raise ReleaseError("没有可用的恢复点")
            recovery_job: Final = job.model_copy(
                update={"database_recovery": failed.database_recovery if failed else None}
            )
            self.store.save_job(recovery_job)
            self.phase(recovery_job, "恢复原运行版本", saved_recovery.pair.id)
            self._restore_recovery(saved_recovery, recovery_job.database_recovery)
            return
        if action.action == "prune_dangling_images":
            observed_current: Final = self.current_or_none()
            if (observed_current.id if observed_current else None) != job.expected_current_id:
                raise ReleaseError("确认后运行版本已变化，请重新操作")
            self.phase(job, "清理悬空 Docker 镜像")
            removed_count, freed_bytes = self.runtime.prune_dangling_images()
            self.store.touch()
            summary: Final = (
                f"已清理 {removed_count} 个悬空镜像，释放 {_format_bytes(freed_bytes)}"
                if removed_count > 0
                else "未发现可清理的悬空镜像"
            )
            latest_job: Final = next(item for item in self.store.jobs() if item.id == job.id)
            self.store.save_job(latest_job.model_copy(update={"message": summary, "updated_at": time.time()}))
            return
        current: Final = self.runtime.current()
        if current.id != job.expected_current_id:
            raise ReleaseError("确认后运行版本已变化，请重新操作")
        if action.action == "upgrade_cards":
            self.phase(job, "预检当前版本的 CPA 镜像")
            card_target: Final = self.runtime.pull(current.commit)
            if card_target.id != current.id:
                raise ReleaseError("当前版本镜像身份已变化，停止逐卡升级")

            def card_progress(phase: str) -> None:
                self.phase(job, phase)

            self.runtime.rollout_cards(
                current, self.runtime.running_compose(), card_progress,
                card_ids=action.card_ids,
            )
            return
        if action.action in ("backup_selected", "delete_backups", "delete_images"):
            targets: Final = self._batch_targets(action, current)
            for pair in targets:
                if self.runtime.current().id != current.id:
                    raise ReleaseError("批量操作期间运行版本已变化，请重新扫描")
                if action.action == "backup_selected":
                    self.phase(job, f"备份选中镜像 {pair.commit[:10]}")
                    if pair.id == current.id:
                        self._backup_current(job, current)
                    else:
                        self.backup(pair, self.runtime.running_compose(), imported=True)
                elif action.action == "delete_backups":
                    self._delete_backup(job, current, pair.id)
                else:
                    label: Final = (
                        f"删除未备份本机镜像 {pair.commit[:10]}"
                        if action.allow_unbacked and self.store.backup(pair.id) is None
                        else f"删除本机镜像 {pair.commit[:10]}，保留归档"
                    )
                    self.phase(job, label)
                    self.runtime.remove_images(pair)
                    self.store.touch()
            return
        if action.action == "scan":
            self._backup_current(job, current)
            return
        if action.action == "delete":
            self._delete_backup(job, current, action.version_id)
            return
        recovery_startup: Final = self.runtime.manager_startup_check(current)
        if recovery_startup.status != "compatible":
            raise ReleaseError("当前 Manager 不能作为安全恢复目标；请先准备并核验安全恢复版本。" + recovery_startup.detail)
        target, configuration = self._target(job, current)
        self.runtime.preflight_apply(target)
        startup: Final = self.runtime.manager_startup_check(target)
        if startup.status != "compatible":
            raise ReleaseError(startup.detail)
        if target.id == current.id:
            if action.action == "deploy" and all(image.repository == PRODUCT_REPOSITORY for image in target.images):
                self._rollout_cards(job, target, configuration)
                return
            raise ReleaseError("目标版本已在运行")
        self.phase(job, "备份当前运行版本")
        recovery: Final = self.backup(current, self.runtime.running_compose())
        # 仅已审阅、旧版可忽略的会话表新增允许带备份升级；失败仍只退镜像，不回放业务数据。
        compatibility: Final = (
            (False, False, False, False)
            if self.skip_compatibility_checks
            else (
                self.runtime.fingerprint(target) != recovery.schema_fingerprint,
                self.database is not None and self.runtime.is_forward_compatible_upgrade(current, target),
                self.database is not None and self.runtime.is_oauth_browser_schema_upgrade(current, target),
                self.database is not None and self.runtime.is_additive_manager_schema_upgrade(current, target),
            )
        )
        schema_changed, forward_compatible, oauth_schema_upgrade, additive_manager_upgrade = compatibility
        if (
            not self.skip_compatibility_checks
            and action.action == "deploy"
            and schema_changed
            and not (forward_compatible or oauth_schema_upgrade or additive_manager_upgrade)
        ):
            raise ReleaseError("版本间数据库结构或持久化配置格式不同，已备份当前版本；请先完成数据兼容处理")
        if self.runtime.current().id != current.id:
            raise ReleaseError("备份期间运行版本已被外部操作更改，停止替换")
        if action.action == "apply" and not self.skip_compatibility_checks:
            self._require_rollback_check(job, current)
        if self.database is not None:
            self.database.preflight()
            self.phase(job, "暂停业务并备份数据库", recovery.pair.id)
            self.database.stop()
            fresh: Final = self.capture_database(recovery)
            database_job: Final = job.model_copy(
                update={"database_recovery": fresh.database_snapshot if action.action == "restore_data" else None}
            )
            self.store.save_job(
                database_job.model_copy(update={"phase": "暂停业务并备份数据库", "recovery_id": recovery.pair.id})
            )
        else:
            database_job = job
        if action.action == "restore_data":
            snapshot, state = self.inspect_data_restore(action)
            if state != job.rollback_state or self.database is None:
                raise ReleaseError("数据库恢复依据已变化，请重新确认")
            self.phase(database_job, "恢复数据库", recovery.pair.id)
            self.database.restore(self.store.path(snapshot.version_id), snapshot)
        self.phase(database_job, "替换服务并检查健康", recovery.pair.id)
        self.runtime.apply(target, configuration)
        if action.action == "deploy" and all(image.repository == PRODUCT_REPOSITORY for image in target.images):
            self._rollout_cards(database_job, target, configuration)

    def _rollout_cards(self, job: ReleaseJob, target: ReleasePair, configuration: bytes) -> None:
        self.phase(job, "逐卡运行时升级")

        def progress(phase: str) -> None:
            self.phase(job, phase)

        # 此阶段失败不回退 Manager，旧版可能不认识仍然生效的维护门禁。
        self.runtime.rollout_cards(target, configuration, progress)

    def _target(self, job: ReleaseJob, current: ReleasePair) -> tuple[ReleasePair, bytes]:
        action: Final = job.action
        if action.action == "deploy":
            self.phase(job, "拉取新版本镜像并预检配套组件")
            target: Final = (
                self.runtime.pull_candidate(action.candidate)
                if action.candidate
                else self.runtime.pull(action.tag or "")
            )
            configuration: Final = self.runtime.compose()
            return target, (
                self.runtime.product_configuration(target, configuration)
                if all(image.repository == PRODUCT_REPOSITORY for image in target.images)
                else configuration
            )
        saved: Final = self.store.backup(action.version_id or "")
        if saved is None:
            raise ReleaseError("目标备份不存在")
        if action.action == "restore_data":
            _, state = self.inspect_data_restore(action)
            if state != job.rollback_state:
                raise ReleaseError("快照或配置已变化，请重新确认")
        elif not self.skip_compatibility_checks:
            self._require_rollback_check(job, current)
        self.phase(job, "校验并导入备份镜像")
        directory: Final = self.verify(saved)
        self.runtime.load(saved.pair, directory / "images.tar.gz")
        return saved.pair, self.runtime.running_compose()

    def _require_rollback_check(self, job: ReleaseJob, current: ReleasePair) -> None:
        if self.skip_compatibility_checks:
            return
        report, state = self.inspect_rollback(current, job.action.version_id or "")
        accepted: Final = (
            report.force_allowed and job.action.force_acknowledgement == report.target_commit
            if job.action.force
            else report.status == "compatible"
        )
        if not accepted or not state or state != job.rollback_state:
            raise ReleaseError("回退检查未通过或配置已变化，请重新检查并确认；未替换服务")

    def _recover(self, job: ReleaseJob, message: str) -> None:
        self.phase(job, "恢复原运行版本")
        backup: Final = self.store.backup(job.recovery_id or "")
        try:
            if backup is None:
                raise ReleaseError("恢复点不存在")
            self._restore_recovery(backup, job.database_recovery)
        except Exception as error:  # noqa: BLE001  # 自动恢复失败后保留恢复点，交由服务器命令继续处理。
            detail: Final = (
                str(error) if isinstance(error, ReleaseError) else "恢复执行失败，未显示可能包含凭据的底层错误"
            )
            self.store.save_job(
                job.model_copy(
                    update={
                        "status": "failed",
                        "phase": "需要人工恢复",
                        "message": message + "；自动恢复失败：" + detail + "；请使用服务器恢复入口",
                        "updated_at": time.time(),
                    }
                )
            )
            return
        prior_recoveries: Final = sum(
            1
            for existing in self.store.jobs()
            if existing.id != job.id
            and existing.automatic
            and existing.status == "recovered"
            and (
                existing.action.candidate == job.action.candidate
                if existing.action.candidate is not None and job.action.candidate is not None
                else existing.action.tag is not None and existing.action.tag == job.action.tag
            )
        )
        self.store.save_job(
            job.model_copy(
                update={
                    "status": "recovered",
                    "phase": "已恢复原版本",
                    "message": message,
                    "updated_at": time.time(),
                    "retryable": job.automatic and prior_recoveries == 0,
                }
            )
        )

    def recover_interrupted(self) -> None:
        for job in self.store.jobs():
            if job.status != "running":
                continue
            if job.phase == "暂停业务并备份数据库":
                self._resume_database_backup(job, "备份中断，数据库未被恢复")
            elif job.recovery_id and job.phase in ("替换服务并检查健康", "恢复原运行版本", "恢复数据库"):
                self._recover(job, "部署管理服务重启，尝试恢复操作前版本")
            else:
                self.store.save_job(
                    job.model_copy(
                        update={"status": "interrupted", "message": "任务被中断，请重新操作", "updated_at": time.time()}
                    )
                )

    def _restore_recovery(self, backup: ReleaseBackup, snapshot: DatabaseSnapshot | None) -> None:
        self.runtime.preflight_apply(backup.pair)
        directory: Final = self.verify(backup)
        configuration: Final = (directory / "compose.json").read_bytes()
        self.runtime.load(backup.pair, directory / "images.tar.gz")
        startup: Final = self.runtime.manager_startup_check(backup.pair)
        if startup.status != "compatible":
            raise ReleaseError(startup.detail)
        if snapshot is not None:
            if self.database is None:
                raise ReleaseError("恢复需要重新启用数据库备份配置")
            self.database.verify(self.store.path(snapshot.version_id), snapshot)
            self.database.stop()
            self.database.restore(self.store.path(snapshot.version_id), snapshot)
        self.runtime.apply(backup.pair, configuration)

    def _resume_database_backup(self, job: ReleaseJob, message: str) -> None:
        try:
            if self.database is None:
                raise ReleaseError("数据库备份配置已关闭")
            self.database.stop()
            self.database.start()
            self.runtime.check_health(self.runtime.current())
        except Exception:  # noqa: BLE001  # 备份阶段未改数据库，不能误用旧快照恢复。
            self.store.save_job(
                job.model_copy(update={"status": "failed", "phase": "需要人工恢复", "message": message})
            )
            return
        self.store.save_job(
            job.model_copy(update={"status": "failed", "phase": "备份失败，已启动原服务", "message": message})
        )

    def commands(self, version_id: str) -> ReleaseCommands:
        selected: Final = next((version for version in self.view().versions if version.pair.id == version_id), None)
        if selected is None:
            raise ReleaseError("版本不存在", 404)
        commit: Final = selected.pair.commit
        prefix: Final = "# 在项目仓库中执行（PowerShell）\ngit rev-parse --show-toplevel\nif ($LASTEXITCODE -ne 0) { throw '请先进入项目仓库' }\nif (git status --porcelain) { throw '请先提交或 git stash 保存修改' }\n"
        branch: Final = prefix + f"git switch -c codex/fix-{commit[:10]} {commit}\n"
        revert: Final = prefix + (
            f"if ((git rev-parse HEAD) -eq '{commit}') {{ throw '代码已在目标版本，无需撤销' }}\n"
            f"git merge-base --is-ancestor {commit} HEAD\nif ($LASTEXITCODE -ne 0) {{ throw '目标版本不是当前分支祖先，请新建修复分支' }}\n"
            f"if (git rev-list --merges {commit}..HEAD) {{ throw '范围包含合并提交，请使用创建修复分支' }}\n"
            f"git log --oneline {commit}..HEAD\n"
            "if ((Read-Host '将撤销以上提交，输入 REVERT 继续') -cne 'REVERT') { throw '已取消' }\n"
            f"git revert --no-commit {commit}..HEAD\n"
            "if ($LASTEXITCODE -ne 0) { throw '撤销有冲突，请解决后继续，或执行 git revert --abort' }\n"
            f"git commit -m 'revert: 恢复到版本 {commit[:10]} 的代码'\n"
        )
        return ReleaseCommands(branch=branch, revert=revert)
