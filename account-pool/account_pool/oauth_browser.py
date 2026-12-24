"""定义受控 OAuth 浏览器会话、一次性票据及其持久化端口。"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import secrets
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Final, Literal, Protocol
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator

from account_pool.config import validate_proxy_profile_url
from account_pool.domain import OAuthCallback, utc_now
from account_pool.shared.result import Failure, FailureCode, Result, Success

BROWSER_LOCALE_PATTERN: Final = r"^[a-z]{2,3}-[A-Z]{2}$"
OAUTH_BROWSER_NAVIGATION_TIMEOUT_SECONDS: Final = 60
OAUTH_BROWSER_WAIT_TIMEOUT_SECONDS: Final = 120
OAUTH_BROWSER_COMMAND_TIMEOUT_SECONDS: Final = 150


def oauth_browser_control_host(session_id: UUID) -> str:
    return f"oauth-control-{session_id.hex}"


class OAuthBrowserSessionStatus(StrEnum):
    STARTING = "starting"
    ACTIVE = "active"
    CALLBACK_PENDING = "callback_pending"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    FAILED = "failed"
    EXPIRED = "expired"


class OAuthBrowserCallback(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    code: str | None = Field(default=None, max_length=8192)
    state: str = Field(min_length=16, max_length=512)
    error: str | None = Field(default=None, max_length=512)
    error_description: str | None = Field(default=None, max_length=2048)

    @model_validator(mode="after")
    def require_result(self) -> OAuthBrowserCallback:
        has_code: Final = self.code is not None and bool(self.code.strip())
        has_error: Final = any(
            value is not None and bool(value.strip()) for value in (self.error, self.error_description)
        )
        if has_code == has_error:
            raise ValueError("OAuth callback must contain either a code or an error")
        return self

    def to_callback(self) -> OAuthCallback:
        return OAuthCallback(
            state=self.state,
            code=self.code,
            error=self.error,
            error_description=self.error_description,
        )


class OAuthBrowserSession(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    id: UUID
    environment_id: UUID
    status: OAuthBrowserSessionStatus
    proxy_profile_id: str = Field(min_length=1, max_length=120)
    proxy_url_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    ticket_digest: str = Field(pattern=r"^[a-f0-9]{64}$", repr=False)
    callback_token_digest: str = Field(pattern=r"^[a-f0-9]{64}$", repr=False)
    ticket_consumed_at: datetime | None = None
    cleanup_pending: bool = Field(default=True, repr=False)
    created_at: datetime
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class OAuthBrowserSessionGrant:
    session: OAuthBrowserSession
    ticket: str = field(repr=False)
    callback_token: str = field(repr=False)


class OAuthBrowserAutomation(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    fingerprint_json: str = Field(min_length=2, max_length=65_536, repr=False)
    worker_token: str = Field(min_length=32, max_length=128, repr=False)
    expires_at: datetime
    human_timeout_seconds: int = Field(default=300, ge=30, le=300)
    login_script_package: str | None = Field(default=None, max_length=120_000, repr=False)
    purpose: Literal["oauth", "email_rebind"] = "oauth"
    supplier: Literal["openai_codex", "google_antigravity"] = "openai_codex"


class OAuthBrowserSessionRepository(Protocol):
    async def create_if_absent(self, session: OAuthBrowserSession) -> bool: ...

    async def get(self, session_id: UUID) -> OAuthBrowserSession | None: ...

    async def renew_ticket(self, session_id: UUID, ticket_digest: str, now: datetime) -> OAuthBrowserSession | None: ...

    async def consume_ticket(
        self,
        session_id: UUID,
        ticket_digest: str,
        now: datetime,
    ) -> OAuthBrowserSession | None: ...

    async def validate_ticket(
        self,
        session_id: UUID,
        ticket_digest: str,
        now: datetime,
    ) -> OAuthBrowserSession | None: ...

    async def claim_callback(
        self,
        session_id: UUID,
        callback_token_digest: str,
        now: datetime,
    ) -> OAuthBrowserSession | None: ...

    async def transition(
        self,
        session_id: UUID,
        expected: tuple[OAuthBrowserSessionStatus, ...],
        target: OAuthBrowserSessionStatus,
    ) -> OAuthBrowserSession | None: ...

    async def expire_due(self, now: datetime) -> tuple[OAuthBrowserSession, ...]: ...

    async def list_cleanup_due(self, now: datetime) -> tuple[OAuthBrowserSession, ...]: ...

    async def mark_cleaned(self, session_id: UUID) -> bool: ...

    async def list_for_environment(self, environment_id: UUID) -> tuple[OAuthBrowserSession, ...]: ...


class OAuthBrowserRuntime(Protocol):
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
    ) -> None: ...

    async def remove_oauth_browser(self, session_id: UUID) -> None: ...


class OAuthBrowserSessionService:
    def __init__(
        self,
        repository: OAuthBrowserSessionRepository,
        *,
        fingerprint_key: bytes,
        ttl: timedelta = timedelta(minutes=10),
        clock: Callable[[], datetime] = utc_now,
        token_factory: Callable[[], str] = lambda: secrets.token_urlsafe(32),
        session_id_factory: Callable[[], UUID] = uuid4,
        max_active_sessions: int = 8,
    ) -> None:
        self._repository: Final = repository
        self._fingerprint_key: Final = fingerprint_key
        self._ttl: Final = ttl
        self._clock: Final = clock
        self._token_factory: Final = token_factory
        self._session_id_factory: Final = session_id_factory
        self._max_active_sessions: Final = max(1, max_active_sessions)

    async def get(self, session_id: UUID) -> OAuthBrowserSession | None:
        return await self._repository.get(session_id)

    async def list_for_environment(self, environment_id: UUID) -> tuple[OAuthBrowserSession, ...]:
        return await self._repository.list_for_environment(environment_id)

    async def renew_ticket(self, session_id: UUID) -> tuple[OAuthBrowserSession, str] | None:
        token: Final = self._token_factory()
        session: Final = await self._repository.renew_ticket(session_id, _digest(token), self._clock())
        return None if session is None else (session, token)

    async def start(
        self,
        environment_id: UUID,
        proxy_profile_id: str,
        proxy_url: str,
    ) -> Result[OAuthBrowserSessionGrant]:
        now: Final = self._clock()
        try:
            normalized_proxy_url: Final = validate_proxy_profile_url(proxy_url)
        except ValueError:
            return Failure(FailureCode.INVALID, "proxy profile URL is invalid")
        normalized_proxy_profile_id: Final = proxy_profile_id.strip()
        if not normalized_proxy_profile_id:
            return Failure(FailureCode.INVALID, "proxy profile is required")
        count_active: Final = getattr(self._repository, "count_active", None)
        if callable(count_active) and await count_active(now) >= self._max_active_sessions:
            return Failure(FailureCode.CONFLICT, "当前并发 OAuth 浏览器会话已达上限，请等待已有会话完成后重试")
        ticket: Final = self._token_factory()
        callback_token: Final = self._token_factory()
        session: Final = OAuthBrowserSession(
            id=self._session_id_factory(),
            environment_id=environment_id,
            status=OAuthBrowserSessionStatus.STARTING,
            proxy_profile_id=normalized_proxy_profile_id,
            proxy_url_fingerprint=hmac.new(
                self._fingerprint_key,
                normalized_proxy_url.encode("utf-8"),
                hashlib.sha256,
            ).hexdigest(),
            ticket_digest=_digest(ticket),
            callback_token_digest=_digest(callback_token),
            created_at=now,
            expires_at=now + self._ttl,
        )
        if not await self._repository.create_if_absent(session):
            return Failure(FailureCode.CONFLICT, "an OAuth browser session is already active")
        return Success(OAuthBrowserSessionGrant(session, ticket, callback_token))

    async def activate(self, session_id: UUID) -> OAuthBrowserSession | None:
        return await self._repository.transition(
            session_id,
            (OAuthBrowserSessionStatus.STARTING,),
            OAuthBrowserSessionStatus.ACTIVE,
        )

    async def consume_ticket(
        self,
        session_id: UUID,
        ticket: str,
        *,
        now: datetime | None = None,
    ) -> OAuthBrowserSession | None:
        return await self._repository.consume_ticket(session_id, _digest(ticket), now or self._clock())

    async def validate_ticket(
        self,
        session_id: UUID,
        ticket: str,
        *,
        now: datetime | None = None,
    ) -> OAuthBrowserSession | None:
        return await self._repository.validate_ticket(session_id, _digest(ticket), now or self._clock())

    async def claim_callback(
        self,
        session_id: UUID,
        callback_token: str,
        *,
        now: datetime | None = None,
    ) -> OAuthBrowserSession | None:
        return await self._repository.claim_callback(session_id, _digest(callback_token), now or self._clock())

    async def transition(
        self,
        session_id: UUID,
        target: OAuthBrowserSessionStatus,
    ) -> OAuthBrowserSession | None:
        if target in {OAuthBrowserSessionStatus.STARTING, OAuthBrowserSessionStatus.ACTIVE}:
            return None
        return await self._repository.transition(
            session_id,
            (OAuthBrowserSessionStatus.STARTING, OAuthBrowserSessionStatus.ACTIVE),
            target,
        )

    async def finish_callback(
        self,
        session_id: UUID,
        target: OAuthBrowserSessionStatus,
    ) -> OAuthBrowserSession | None:
        if target not in {
            OAuthBrowserSessionStatus.COMPLETED,
            OAuthBrowserSessionStatus.FAILED,
        }:
            return None
        return await self._repository.transition(
            session_id,
            (OAuthBrowserSessionStatus.CALLBACK_PENDING,),
            target,
        )

    async def expire_due(self, *, now: datetime | None = None) -> tuple[OAuthBrowserSession, ...]:
        return await self._repository.expire_due(now or self._clock())

    async def list_cleanup_due(self, *, now: datetime | None = None) -> tuple[OAuthBrowserSession, ...]:
        return await self._repository.list_cleanup_due(now or self._clock())

    async def mark_cleaned(self, session_id: UUID) -> bool:
        return await self._repository.mark_cleaned(session_id)

    async def cleanup_environment(self, environment_id: UUID, runtime: OAuthBrowserRuntime) -> None:
        # 调用方持有环境归属锁；先撤销票据再清运行资源，失败时保留会话记录供重试。
        for session in await self._repository.list_for_environment(environment_id):
            await self._repository.transition(
                session.id, (OAuthBrowserSessionStatus.STARTING, OAuthBrowserSessionStatus.ACTIVE,
                             OAuthBrowserSessionStatus.CALLBACK_PENDING), OAuthBrowserSessionStatus.CANCELLED,
            )
            await runtime.remove_oauth_browser(session.id)
            await self._repository.mark_cleaned(session.id)

    def proxy_binding_matches(self, session: OAuthBrowserSession, proxy_profile_id: str, proxy_url: str) -> bool:
        try:
            normalized_proxy_url: Final = validate_proxy_profile_url(proxy_url)
        except ValueError:
            return False
        if session.proxy_profile_id != proxy_profile_id:
            return False
        expected: Final = hmac.new(
            self._fingerprint_key,
            normalized_proxy_url.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        return hmac.compare_digest(session.proxy_url_fingerprint, expected)

    @staticmethod
    def callback_token_matches(session: OAuthBrowserSession, token: str) -> bool:
        return hmac.compare_digest(session.callback_token_digest, _digest(token))

    @staticmethod
    def ticket_matches(session: OAuthBrowserSession, ticket: str) -> bool:
        return hmac.compare_digest(session.ticket_digest, _digest(ticket))


async def cleanup_oauth_browser_sessions(
    sessions: OAuthBrowserSessionService,
    runtime: OAuthBrowserRuntime,
    *,
    now: datetime | None = None,
) -> tuple[UUID, ...]:
    current_time: Final = now or utc_now()
    await sessions.expire_due(now=current_time)
    due: Final = await sessions.list_cleanup_due(now=current_time)

    async def cleanup(session: OAuthBrowserSession) -> UUID | None:
        try:
            await runtime.remove_oauth_browser(session.id)
        except Exception:
            return None
        return session.id if await sessions.mark_cleaned(session.id) else None

    results: Final = await asyncio.gather(*(cleanup(session) for session in due))
    return tuple(session_id for session_id in results if session_id is not None)


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()
