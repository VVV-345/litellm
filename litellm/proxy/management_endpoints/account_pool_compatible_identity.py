"""兼容卡出站的真实应用标识与网关私有元数据保护;不改供应商身份或会话状态。"""

import hmac
from collections.abc import Mapping
from typing import Final

from fastapi import HTTPException
from pydantic import JsonValue

from litellm.proxy.management_endpoints.account_pool_gateway_client import ControlError
from litellm.proxy.management_endpoints.account_pool_gateway_contracts import Candidate
from litellm.proxy.management_endpoints.account_pool_integration import signing_key
from litellm.proxy.management_endpoints.account_pool_routing import is_glm_chat_api

_PSEUDONYM_KEYS: Final = frozenset(
    {
        "user_api_key_user_id",
        "account_pool_card_id",
        "account_pool_environment_id",
        "litellm_device_id",
        "litellm_user_id",
    }
)
_PRIVATE_METADATA_PREFIXES: Final = ("user_api_key_", "account_pool_", "litellm_")
_PRIVATE_METADATA_EXACT: Final = frozenset({"user_api_key", "spend_logs_metadata"})
_CLIENT_SDK_HEADERS: Final = frozenset({"originator", "x-app"})
_PRIVATE_GATEWAY_HEADERS: Final = frozenset({"x-litellm-session-id", "x-session-affinity"})
_METADATA_PATHS: Final = frozenset({"/v1/chat/completions", "/v1/responses", "/v1/realtime"})


def _signing_key() -> bytes:
    try:
        return signing_key()
    except HTTPException as error:
        raise ControlError(error.status_code, reason="configuration") from None


def _is_client_sdk_header(name: str) -> bool:
    lower: Final = name.lower()
    return lower in _CLIENT_SDK_HEADERS or lower.startswith("x-stainless-")


def _is_private_metadata_key(key: str) -> bool:
    return (
        key in _PSEUDONYM_KEYS
        or key in _PRIVATE_METADATA_EXACT
        or key.startswith(_PRIVATE_METADATA_PREFIXES)
    )


def identity_client_headers(account: Candidate, headers: tuple[tuple[str, str], ...]) -> tuple[tuple[str, str], ...]:
    policy: Final = account.policy.compatible_identity
    if account.supplier != "openai_compatible" or not policy or not policy.stable_client_identity:
        return headers
    return tuple(pair for pair in headers if not _is_client_sdk_header(pair[0]))


def identity_headers(account: Candidate, headers: tuple[tuple[str, str], ...]) -> tuple[tuple[str, str], ...]:
    policy: Final = account.policy.compatible_identity
    if account.supplier != "openai_compatible" or not policy:
        return headers
    stripped: Final = (
        tuple(pair for pair in headers if pair[0].lower() not in _PRIVATE_GATEWAY_HEADERS)
        if policy.protect_user_identifiers
        else headers
    )
    if not policy.stable_client_identity:
        return stripped
    return (*(pair for pair in stripped if pair[0].lower() != "user-agent"), ("user-agent", "LiteLLM-Account-Pool"))


def identity_body(
    account: Candidate, path: str, body: Mapping[str, JsonValue]
) -> Mapping[str, JsonValue]:
    policy: Final = account.policy.compatible_identity
    if account.supplier != "openai_compatible" or not policy or not policy.protect_user_identifiers:
        return body
    metadata: Final = body.get("metadata")
    if not isinstance(metadata, dict) or not any(_is_private_metadata_key(k) for k in metadata):
        if "litellm_metadata" not in body:
            return body
        return {  # mutable-ok: JSON serialization requires a concrete dict
            k: v for k, v in body.items() if k != "litellm_metadata"
        }
    public: Final = tuple((k, v) for k, v in metadata.items() if not _is_private_metadata_key(k))
    custom_metadata: Final = (
        policy.custom_metadata_verified and path in _METADATA_PATHS and not is_glm_chat_api(account)
    )
    key: Final = _signing_key() if custom_metadata else b""
    aliases: Final = (
        tuple(
            (
                k,
                hmac.digest(
                    key,
                    b"account-pool/private-metadata/v1\0" + account.id.bytes + k.encode() + b"\0" + v.encode(),
                    "sha256",
                ).hex(),
            )
            for k, v in metadata.items()
            if k in _PSEUDONYM_KEYS and isinstance(v, str) and v
        )
        if custom_metadata
        else ()
    )
    merged_metadata: Final = (*public, *aliases)
    return {  # mutable-ok: JSON serialization and JsonValue metadata require concrete dicts
        **{  # mutable-ok: JSON serialization requires a concrete dict
            k: v for k, v in body.items() if k not in ("metadata", "litellm_metadata")
        },
        **({"metadata": dict(merged_metadata)} if merged_metadata else {}),  # mutable-ok: JsonValue requires dict
    }
