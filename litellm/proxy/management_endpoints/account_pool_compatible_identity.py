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

_PRIVATE_KEYS: Final = frozenset(
    {
        "user_api_key_user_id",
        "account_pool_card_id",
        "account_pool_environment_id",
        "litellm_device_id",
        "litellm_user_id",
    }
)
_METADATA_PATHS: Final = frozenset({"/v1/chat/completions", "/v1/responses", "/v1/realtime"})


def _signing_key() -> bytes:
    try:
        return signing_key()
    except HTTPException as error:
        raise ControlError(error.status_code, reason="configuration") from None


def identity_headers(account: Candidate, headers: tuple[tuple[str, str], ...]) -> tuple[tuple[str, str], ...]:
    policy: Final = account.policy.compatible_identity
    if account.supplier != "openai_compatible" or not policy or not policy.stable_client_identity:
        return headers
    return (*(pair for pair in headers if pair[0].lower() != "user-agent"), ("user-agent", "LiteLLM-Account-Pool"))


def identity_body(
    account: Candidate, path: str, body: Mapping[str, JsonValue]
) -> Mapping[str, JsonValue]:
    policy: Final = account.policy.compatible_identity
    if account.supplier != "openai_compatible" or not policy or not policy.protect_user_identifiers:
        return body
    metadata: Final = body.get("metadata")
    if not isinstance(metadata, dict) or _PRIVATE_KEYS.isdisjoint(metadata):
        if "litellm_metadata" not in body:
            return body
        return {  # mutable-ok: JSON serialization requires a concrete dict
            k: v for k, v in body.items() if k != "litellm_metadata"
        }
    public: Final = tuple((k, v) for k, v in metadata.items() if k not in _PRIVATE_KEYS)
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
            if k in _PRIVATE_KEYS and isinstance(v, str) and v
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
