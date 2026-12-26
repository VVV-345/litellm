"""本模块定义项目镜像备份与确认协议，不包含部署凭据或完整 Compose 内容。"""

from __future__ import annotations

from typing import Annotated, Literal, TypeAlias
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

ReleaseId: TypeAlias = Annotated[str, Field(pattern=r"^[a-f0-9]{24}$")]
Commit: TypeAlias = Annotated[str, Field(pattern=r"^[a-f0-9]{40}$")]
ImageId: TypeAlias = Annotated[str, Field(pattern=r"^sha256:[a-f0-9]{64}$")]


class ReleaseImage(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    service: Literal["litellm", "account-pool"]
    image_id: ImageId
    repository: str
    revision: Commit
    size: int = Field(ge=0)
    digests: tuple[str, ...] = ()


class ReleasePair(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    id: ReleaseId
    commit: Commit
    images: tuple[ReleaseImage, ReleaseImage]


class RemoteReleaseImage(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    service: Literal["litellm", "account-pool"]
    digest: ImageId
    image_id: ImageId


class ReleaseCandidate(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    commit: Commit
    images: tuple[RemoteReleaseImage, RemoteReleaseImage]


class AutoUpdateSettings(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    enabled: bool = Field(strict=True)
    interval_minutes: int = Field(default=5, ge=5, le=1440, strict=True)
    revision: int = Field(ge=0)
    acknowledge_downtime: bool = False


class AutoUpdateState(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    enabled: bool = False
    interval_minutes: int = Field(default=5, ge=5, le=1440)
    revision: int = 0
    status: Literal[
        "disabled", "waiting", "checking", "current", "available", "queued", "deploying", "paused", "error"
    ] = "disabled"
    message: str = ""
    last_checked_at: float | None = None
    next_check_at: float | None = None
    candidate_commit: Commit | None = None
    last_job_id: str | None = None
    check_requested: bool = False
    authorized_by: str = ""


class AutoUpdateView(AutoUpdateState):
    branch: Literal["CLIProxyAPI分支"] = "CLIProxyAPI分支"
    current_commit: Commit | None = None
    database_backups_enabled: bool = False


class ReleaseBackup(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    pair: ReleasePair
    created_at: float
    archive_bytes: int
    archive_sha256: str
    compose_sha256: str
    schema_fingerprint: str
    configuration_source: Literal["running", "imported_current"]
    database_snapshot: DatabaseSnapshot | None = None


class DatabaseDump(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    service: Literal["db", "account-pool-db"]
    database: str = Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")
    major: int = Field(ge=10)
    filename: str = Field(pattern=r"^database-[a-f0-9]{32}-(db|account-pool-db)\.dump$")
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    size: int = Field(gt=0)


class DatabaseSnapshot(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    id: str = Field(pattern=r"^[a-f0-9]{32}$")
    created_at: float
    version_id: ReleaseId
    files: tuple[DatabaseDump, DatabaseDump]


class ReleaseVersion(BaseModel):
    pair: ReleasePair
    note: str = ""
    current: bool = False
    backup: ReleaseBackup | None = None
    available: bool = False
    problem: str | None = None


class LocalReleaseVersion(BaseModel):
    pair: ReleasePair
    current: bool = False
    backed_up: bool = False
    image_users: tuple[str, ...] = ()
    protected_reason: str | None = None


class ReleaseImageView(BaseModel):
    versions: tuple[LocalReleaseVersion, ...]
    revision: int
    dangling_image_count: int = Field(default=0, ge=0)
    dangling_image_bytes: int = Field(default=0, ge=0)
    supports_unbacked_delete: bool = False
    supports_dangling_prune: bool = False


class ReleaseAction(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    action: Literal[
        "apply",
        "delete",
        "note",
        "guide",
        "scan",
        "deploy",
        "recover",
        "restore_data",
        "backup_selected",
        "delete_backups",
        "delete_images",
        "prune_dangling_images",
        "upgrade_cards",
    ]
    card_ids: tuple[UUID, ...] | None = Field(default=None, min_length=1, max_length=100)
    version_id: ReleaseId | None = None
    version_ids: tuple[ReleaseId, ...] | None = Field(default=None, max_length=100)
    text: str = Field(default="", max_length=12000)
    tag: Annotated[str, Field(pattern=r"^[a-f0-9]{10,40}$")] | None = None
    revision: int = Field(ge=0)
    force: bool = False
    force_acknowledgement: str = Field(default="", max_length=40)
    allow_unbacked: bool = False
    snapshot_id: Annotated[str, Field(pattern=r"^[a-f0-9]{32}$")] | None = None
    candidate: ReleaseCandidate | None = None


class ReleaseConfirmation(BaseModel):
    token: str
    action: ReleaseAction
    delay_seconds: int
    expires_in_seconds: int = 300
    current_commit: str | None
    rollback: RollbackInspection | None = None
    database_snapshot: DatabaseSnapshot | None = None
    compatibility_bypassed: bool = False


class RollbackCheck(BaseModel):
    key: str
    title: str
    status: Literal["compatible", "blocked", "unverified"]
    detail: str


class RollbackAlternative(BaseModel):
    version_id: ReleaseId
    commit: Commit
    note: str = ""


class RollbackInspection(BaseModel):
    current_commit: Commit
    target_commit: Commit
    status: Literal["compatible", "blocked", "unverified"]
    force_allowed: bool = False
    checks: tuple[RollbackCheck, ...]
    impacts: tuple[str, ...]
    alternatives: tuple[RollbackAlternative, ...] = ()
    alternatives_checked: int = 0
    alternatives_total: int = 0
    scope: str = "核对镜像中的结构定义、关键读写代码与部署配置，不连接业务数据库执行迁移，也不代表上游调用测试通过。"


class ReleaseExecute(BaseModel):
    token: Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
    acknowledgement: str = Field(default="", max_length=64)


class ReleaseJob(BaseModel):
    id: str
    action: ReleaseAction
    status: Literal["queued", "running", "succeeded", "failed", "recovered", "interrupted"]
    phase: str
    message: str = ""
    created_at: float
    updated_at: float
    recovery_id: ReleaseId | None = None
    expected_current_id: ReleaseId | None = None
    rollback_state: str | None = None
    database_recovery: DatabaseSnapshot | None = None
    automatic: bool = False
    retryable: bool = False


class ReleaseView(BaseModel):
    current: ReleasePair | None
    versions: tuple[ReleaseVersion, ...]
    guide: str
    default_guide: str
    revision: int
    location: str
    free_bytes: int
    job: ReleaseJob | None = None
    problems: tuple[str, ...] = ()
    database_backups_enabled: bool = False


class ReleaseCommands(BaseModel):
    branch: str
    revert: str


class RuntimeCardView(BaseModel):
    environment_id: UUID
    name: str
    current_image_id: str | None = None
    target_image_id: str | None = None
    status: Literal["current", "update_available", "unknown", "maintenance"]
    phase: str | None = None


class RuntimeCardsView(BaseModel):
    default_image: str
    cards: tuple[RuntimeCardView, ...]
