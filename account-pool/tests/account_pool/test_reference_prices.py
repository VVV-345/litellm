"""验证 BaseLLM 每日定时参考价拉取、CNY 过滤、持久化缓存与失败降级。"""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta
from pathlib import Path

import pytest
from account_pool.domain import utc_now
from account_pool.reference_prices import BaseLLMReferencePriceStore, create_reference_prices_router
from fastapi import FastAPI
from fastapi.testclient import TestClient


def _payloads(*, generated_at: str = "2026-12-06T05:53:20.085Z", glm54_cny: bool = False) -> tuple[bytes, bytes]:
    manifest = json.dumps({"generatedAt": generated_at}).encode()
    zhipuai_models: dict[str, object] = {
        "glm-5.3": {"cost": {"input": 8, "output": 28, "cache_read": 2, "cache_write": 0, "currency": "CNY"}},
        "glm-5.4": {
            "cost": {
                "input": 8 if glm54_cny else 1.19516,
                "output": 28 if glm54_cny else 4.18306,
                "cache_read": 2 if glm54_cny else 0.29879,
                "cache_write": 0,
                **({"currency": "CNY"} if glm54_cny else {}),
            }
        },
    }
    all_doc = {
        "zhipuai": {"models": zhipuai_models},
        "zai": {
            "models": {
                "glm-5.4": {"cost": {"input": 1.4, "output": 4.4, "cache_read": 0.26, "cache_write": 0}},
            }
        },
        "moonshotai": {"models": {"kimi-k2": {"cost": {"input": 0.6, "output": 2.5}}}},
        "moonshotai-cn": {"models": {"kimi-k2": {"cost": {"input": 4, "output": 16, "currency": "CNY"}}}},
        "minimax-cn": {"models": {"minimax-m2": {"cost": {"input": 2.1, "output": 8.4, "currency": "CNY"}}}},
        "volcengine": {"models": {"doubao-seed": {"cost": {"input": 0.8, "output": 2.0, "currency": "CNY"}}}},
        "deepseek": {"models": {"deepseek-chat": {"cost": {"input": 0.28, "output": 0.42}}}},
    }
    return manifest, json.dumps(all_doc).encode()


@pytest.mark.asyncio
async def test_refresh_filters_zhipuai_to_cny_skips_unchanged_manifest_and_persists(tmp_path: Path) -> None:
    manifest, all_bytes = _payloads()
    requested: list[str] = []

    async def fetch(url: str) -> bytes:
        requested.append(url)
        return manifest if url.endswith("/manifest.json") else all_bytes

    cache_file = tmp_path / ".basellm-reference-prices.json"
    store = BaseLLMReferencePriceStore(cache_file, fetch=fetch)
    first = await store.refresh_once()

    assert first.snapshot is not None
    assert first.last_error is None
    assert "glm-5.3" in first.snapshot.providers["zhipuai"].models
    assert "glm-5.4" not in first.snapshot.providers["zhipuai"].models
    assert "glm-5.4" in first.snapshot.providers["zai"].models
    assert len(requested) == 2

    unchanged = await store.refresh_once()
    assert unchanged.snapshot == first.snapshot
    assert len(requested) == 3

    reloaded = BaseLLMReferencePriceStore(cache_file, fetch=fetch)
    assert reloaded.view().snapshot == first.snapshot

    manifest_v2, all_v2 = _payloads(generated_at="2026-12-07T06:00:00Z", glm54_cny=True)
    manifest, all_bytes = manifest_v2, all_v2
    forced = await store.refresh_once(force=False)
    assert forced.snapshot is not None
    assert "glm-5.4" in forced.snapshot.providers["zhipuai"].models
    assert forced.snapshot.providers["zhipuai"].models["glm-5.4"].input == 8


@pytest.mark.asyncio
async def test_refresh_failure_preserves_cached_snapshot_and_records_error(tmp_path: Path) -> None:
    manifest, all_bytes = _payloads()
    should_fail = False

    async def fetch(url: str) -> bytes:
        if should_fail:
            raise TimeoutError("upstream timeout")
        return manifest if url.endswith("/manifest.json") else all_bytes

    cache_file = tmp_path / ".basellm-reference-prices.json"
    store = BaseLLMReferencePriceStore(cache_file, fetch=fetch)
    ok = await store.refresh_once()
    assert ok.snapshot is not None

    should_fail = True
    failed = await store.refresh_once(force=True)
    assert failed.snapshot == ok.snapshot
    assert failed.last_error == "TimeoutError"


@pytest.mark.asyncio
async def test_scheduler_skips_immediate_fetch_when_cache_is_fresh(tmp_path: Path) -> None:
    manifest, all_bytes = _payloads()
    calls = 0

    async def fetch(url: str) -> bytes:
        nonlocal calls
        calls += 1
        return manifest if url.endswith("/manifest.json") else all_bytes

    cache_file = tmp_path / ".basellm-reference-prices.json"
    seed = BaseLLMReferencePriceStore(cache_file, fetch=fetch)
    await seed.refresh_once()
    assert calls == 2

    store = BaseLLMReferencePriceStore(cache_file, fetch=fetch, interval_seconds=86400.0)
    assert store.view().fetched_at is not None
    assert (utc_now() - store.view().fetched_at) < timedelta(minutes=1)

    stopped = asyncio.Event()
    task = asyncio.create_task(store.run_until_cancelled(stopped))
    await asyncio.sleep(0.02)
    stopped.set()
    await task
    assert calls == 2


def test_reference_prices_router_serves_and_refreshes_snapshot(tmp_path: Path) -> None:
    manifest, all_bytes = _payloads()

    async def fetch(url: str) -> bytes:
        return manifest if url.endswith("/manifest.json") else all_bytes

    store = BaseLLMReferencePriceStore(tmp_path / ".basellm-reference-prices.json", fetch=fetch)
    app = FastAPI()
    app.include_router(create_reference_prices_router(store, lambda: None))

    with TestClient(app) as client:
        empty = client.get("/api/reference-prices")
        assert empty.status_code == 200
        assert empty.json()["snapshot"] is None

        refreshed = client.post("/api/reference-prices/refresh")
        assert refreshed.status_code == 200
        assert refreshed.json()["snapshot"]["providers"]["zhipuai"]["models"]["glm-5.3"]["input"] == 8

        cached = client.get("/api/reference-prices")
        assert cached.status_code == 200
        assert cached.json()["snapshot"]["source_sha256"] == refreshed.json()["snapshot"]["source_sha256"]
