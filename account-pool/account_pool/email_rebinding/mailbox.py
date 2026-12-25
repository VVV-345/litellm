"""只读收取本次验证码，轮换的邮箱 RT 先加密保存，不使用任意用户 URL。"""

from __future__ import annotations

import asyncio
import email
import imaplib
import io
import re
import ssl
from collections.abc import Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.message import Message
from email.utils import parseaddr, parsedate_to_datetime
from types import MappingProxyType
from typing import Final

import httpx
from pydantic import BaseModel, Field

from account_pool.domain import SupplierKind, utc_now
from account_pool.email_rebinding.imports import IMAP_HOSTS
from account_pool.email_rebinding.models import MailboxSecret
from account_pool.email_rebinding.suppliers import sender_domains_for_supplier


class MailboxUnavailable(RuntimeError):
    pass


def verification_code(
    sender: str,
    subject: str,
    body: str,
    received: datetime,
    since: datetime,
    *,
    supplier: SupplierKind = SupplierKind.OPENAI_CODEX,
) -> str | None:
    allowed_domains: Final = sender_domains_for_supplier(supplier)
    if not allowed_domains:
        return None
    domain: Final = parseaddr(sender)[1].rsplit("@", 1)[-1].casefold()
    domain_allowed: Final = any(
        domain == allowed or domain.endswith(f".{allowed}") for allowed in allowed_domains
    )
    if not domain_allowed or received < since:
        return None
    without_blocks: Final = re.sub(r"<(style|script)\b[^>]*>[\s\S]*?</\1>", " ", body, flags=re.IGNORECASE)
    without_hex_colors: Final = re.sub(r"#[0-9a-fA-F]{6}\b", " ", without_blocks)
    text: Final = re.sub(r"<[^>]+>", " ", subject + " " + without_hex_colors)
    codes: Final = frozenset(re.findall(r"(?<![0-9])[0-9]{6}(?![0-9])", text))
    return next(iter(codes)) if len(codes) == 1 else None


class TokenResponse(BaseModel):
    access_token: str = Field(min_length=1, max_length=16384, repr=False)
    refresh_token: str | None = Field(default=None, min_length=1, max_length=16384, repr=False)
    expires_in: int = Field(default=300, ge=1, le=86400)


class MailAddress(BaseModel):
    address: str = ""


class MailSender(BaseModel):
    emailAddress: MailAddress


class MailBody(BaseModel):
    content: str = Field(default="", max_length=262144, repr=False)


class GraphMessage(BaseModel):
    sender: MailSender = Field(alias="from")
    receivedDateTime: datetime
    subject: str = Field(default="", max_length=2000, repr=False)
    body: MailBody


class GraphMessages(BaseModel):
    value: tuple[GraphMessage, ...] = Field(default=(), max_length=20)


class _LimitedIMAPSSL(imaplib.IMAP4_SSL):
    """在标准库读取 literal 前限长，防止服务端忽略部分 FETCH 后占用大量内存。"""

    def read(self, size: int) -> bytes:
        if size > 262145:
            self.state = "LOGOUT"
            self.shutdown()
            raise MailboxUnavailable("邮箱邮件超过大小限制，请手工填码")
        return super().read(size)


async def _limited_body(response: httpx.Response, limit: int) -> bytes:
    if response.headers.get("content-encoding", "identity").casefold() != "identity":
        raise MailboxUnavailable("邮箱返回了不支持的压缩响应，请手工填码")
    body: Final = io.BytesIO()
    async for chunk in response.aiter_bytes(chunk_size=16384):
        if body.tell() + len(chunk) > limit:
            raise MailboxUnavailable("邮箱响应超过大小限制，请手工填码")
        body.write(chunk)
    return body.getvalue()


@dataclass(frozen=True, slots=True)
class MailboxReader:
    http: httpx.AsyncClient
    threads: ThreadPoolExecutor = field(
        default_factory=lambda: ThreadPoolExecutor(max_workers=1, thread_name_prefix="pool-mailbox")
    )

    async def poll(
        self,
        secret: MailboxSecret,
        since: datetime,
        persist: Callable[[MailboxSecret], Awaitable[None]],
        *,
        supplier: SupplierKind = SupplierKind.OPENAI_CODEX,
    ) -> str | None:
        if secret.method == "manual":
            return None
        try:
            if secret.method == "imap":
                return await asyncio.get_running_loop().run_in_executor(
                    self.threads, self._imap, secret, since, supplier
                )
            return await self._microsoft(secret, since, persist, supplier=supplier)
        except MailboxUnavailable:
            raise
        except Exception:
            raise MailboxUnavailable("邮箱收信失败，请检查授权、应用密码或改为手工填码") from None

    async def _microsoft(
        self,
        secret: MailboxSecret,
        since: datetime,
        persist: Callable[[MailboxSecret], Awaitable[None]],
        *,
        supplier: SupplierKind = SupplierKind.OPENAI_CODEX,
    ) -> str | None:
        current: Final = await self._refresh(secret, persist)
        async with self.http.stream(
            "GET", "https://graph.microsoft.com/v1.0/me/mailFolders/inbox/messages",
            headers={
                "Authorization": "Bearer " + current.access_token,
                "Prefer": 'outlook.body-content-type="text"', "Accept-Encoding": "identity",
            },
            params={
                "$top": "20",
                "$select": "from,receivedDateTime,subject,body",
                "$orderby": "receivedDateTime desc",
                "$filter": "receivedDateTime ge " + since.astimezone(timezone.utc).isoformat(),
            },
            timeout=15, follow_redirects=False,
        ) as response:
            if response.status_code != 200:
                raise MailboxUnavailable("邮箱收件箱读取失败；需 Mail.Read 收信授权，也可手工填码")
            payload: Final = await _limited_body(response, 1048576)
        messages: Final = GraphMessages.model_validate_json(payload)
        return next(
            (
                code
                for message in messages.value
                if (
                    code := verification_code(
                        message.sender.emailAddress.address,
                        message.subject,
                        message.body.content,
                        message.receivedDateTime,
                        since,
                        supplier=supplier,
                    )
                )
                is not None
            ),
            None,
        )

    async def _refresh(
        self,
        secret: MailboxSecret,
        persist: Callable[[MailboxSecret], Awaitable[None]],
    ) -> MailboxSecret:
        if secret.access_token and secret.access_expires_at and secret.access_expires_at > utc_now():
            return secret
        if secret.refresh_pending:
            raise MailboxUnavailable("邮箱刷新结果未确认，请手工填码，不能重放旧刷新令牌")
        if not secret.client_id or not secret.refresh_token:
            raise MailboxUnavailable("缺少邮箱客户端 ID 或收信刷新令牌，请手工填码")
        await persist(secret.model_copy(update={"refresh_pending": True}))
        async with self.http.stream(
            "POST", "https://login.microsoftonline.com/consumers/oauth2/v2.0/token",
            headers=MappingProxyType({"Accept-Encoding": "identity"}),
            data={
                "client_id": secret.client_id,
                "refresh_token": secret.refresh_token,
                "grant_type": "refresh_token",
                "scope": "https://graph.microsoft.com/Mail.Read offline_access",
            },
            timeout=15, follow_redirects=False,
        ) as response:
            if response.status_code != 200:
                raise MailboxUnavailable("邮箱 OAuth 刷新失败，请核对收信权限或手工填码")
            payload: Final = await _limited_body(response, 65536)
        pair: Final = TokenResponse.model_validate_json(payload)
        current: Final = secret.model_copy(
            update={
                "refresh_pending": False,
                "access_token": pair.access_token,
                "refresh_token": pair.refresh_token or secret.refresh_token,
                "access_expires_at": utc_now() + timedelta(seconds=max(1, pair.expires_in - 60)),
            }
        )
        await persist(current)
        return current

    @staticmethod
    def _imap(
        secret: MailboxSecret,
        since: datetime,
        supplier: SupplierKind = SupplierKind.OPENAI_CODEX,
    ) -> str | None:
        host: Final = IMAP_HOSTS[secret.email.rsplit("@", 1)[1]]
        with _LimitedIMAPSSL(host, ssl_context=ssl.create_default_context(), timeout=15) as client:
            client.login(secret.email, secret.password)
            if client.select("INBOX", readonly=True)[0] != "OK":
                raise MailboxUnavailable("邮箱收件箱不可读")
            # IMAP SINCE 只按日期筛选且受服务端时区影响，向前退一天后由 received >= since 精确过滤。
            status, data = client.uid("search", "SINCE", (since - timedelta(days=1)).strftime("%d-%b-%Y"))
            if status != "OK" or not data or not isinstance(data[0], bytes):
                return None
            for uid in reversed(data[0].split()[-20:]):
                fetched, parts = client.uid("fetch", uid.decode("ascii"), "(BODY.PEEK[]<0.262145>)")
                if fetched != "OK":
                    continue
                code = next(
                    (
                        _imap_code(part[1], since, supplier=supplier)
                        for part in parts
                        if isinstance(part, tuple) and isinstance(part[1], bytes)
                    ),
                    None,
                )
                if code:
                    return code
        return None

    def close(self) -> None:
        self.threads.shutdown(wait=False, cancel_futures=True)


def _part_text(part: Message[str, str]) -> str:
    payload: Final = part.get_payload(decode=True)
    return payload.decode(part.get_content_charset() or "utf-8", errors="replace") if isinstance(payload, bytes) else ""


def _imap_code(
    raw: bytes,
    since: datetime,
    *,
    supplier: SupplierKind = SupplierKind.OPENAI_CODEX,
) -> str | None:
    if len(raw) > 262144:
        return None
    message: Final = email.message_from_bytes(raw)
    try:
        received: Final = parsedate_to_datetime(message.get("Date", ""))
    except (TypeError, ValueError):
        return None
    if received.tzinfo is None:
        return None
    sender: Final = message.get("From", "")
    subject: Final = message.get("Subject", "")
    plain: Final = " ".join(_part_text(part) for part in message.walk() if part.get_content_type() == "text/plain")
    if plain:
        plain_code: Final = verification_code(sender, subject, plain, received, since, supplier=supplier)
        if plain_code is not None:
            return plain_code
    html: Final = " ".join(_part_text(part) for part in message.walk() if part.get_content_type() == "text/html")
    return verification_code(sender, subject, html, received, since, supplier=supplier) if html else None
