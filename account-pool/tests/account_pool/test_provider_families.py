"""本文件验证号池卡片的接口地址能领到正确的价格目录代号。"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Final
from uuid import uuid4

import pytest
from account_pool.domain import (
    ChannelKind,
    EnvironmentRecord,
    EnvironmentStatus,
    OpenAICompatibleConfiguration,
    OpenAICompatibleCredential,
    ProxyMode,
    QuotaSnapshot,
    SupplierKind,
)
from account_pool.provider_families import catalog_providers
from account_pool.secrets import EnvironmentSecretDeriver, StateCipher


def _compatible(base_url: str) -> EnvironmentRecord:
    now: Final = datetime.now(timezone.utc)
    secrets: Final = EnvironmentSecretDeriver("s" * 32)
    record: Final = EnvironmentRecord(
        id=uuid4(), name="card", provider="openai", status=EnvironmentStatus.READY, enabled=True, manual_cooldown=False,
        concurrency_limit=1, proxy_mode=ProxyMode.DEFAULT_GATEWAY, proxy_profile_id=None, available_models=(),
        enabled_models=(), auth_file_name=None, auth_index=None, quota=QuotaSnapshot(), cooldown_until=None,
        oauth_state=None, oauth_expires_at=None, last_error=None, created_at=now, updated_at=now,
    )
    return record.model_copy(update={
        "channel": ChannelKind.OPENAI_COMPATIBLE,
        "supplier": SupplierKind.OPENAI_COMPATIBLE,
        "openai_compatible": OpenAICompatibleConfiguration(
            base_url=base_url,
            test_model="model-a",
            credentials=(OpenAICompatibleCredential(
                api_key_ciphertext=StateCipher(secrets).seal(record.id, "synthetic-key"),
            ),),
        ),
    })


@pytest.mark.parametrize(("base_url", "catalog"), (
    ("https://api.moonshot.cn/v1", "moonshot_cn"),
    ("https://api.moonshot.cn/v1/", "moonshot_cn"),
    ("https://api.minimax.cn/v1", "minimax_cn"),
    ("https://ark.cn-beijing.volces.com/api/v3", "volcengine"),
))
def test_domestic_pay_as_you_go_bases_get_a_price_catalog(base_url: str, catalog: str) -> None:
    assert catalog_providers(_compatible(base_url)) == (catalog,)


def test_existing_catalogs_are_unchanged() -> None:
    assert catalog_providers(_compatible("https://opencode.ai/zen/v1")) == ("opencode",)
    assert catalog_providers(_compatible("https://api.moonshot.ai/v1")) == ("moonshot",)
    assert catalog_providers(_compatible("https://api.example.com/v1")) == ()
