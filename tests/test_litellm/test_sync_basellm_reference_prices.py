"""本文件验证 BaseLLM 参考价快照脚本只收录可信条目，遇到异常数据时不写文件。"""

import copy
import hashlib
import importlib.util
import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Final

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "sync_basellm_reference_prices.py"
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "basellm_sync"

_spec = importlib.util.spec_from_file_location("sync_basellm_reference_prices", SCRIPT)
assert _spec is not None and _spec.loader is not None
sync = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = sync
_spec.loader.exec_module(sync)

ALL = FIXTURES / "all.json"
MANIFEST = FIXTURES / "manifest.json"
ALL_BYTES = ALL.read_bytes()
DOCUMENT = json.loads(ALL_BYTES)


def _unreachable(url: str) -> bytes:
    raise AssertionError(f"the script downloaded {url} although recorded files were given")


def _run(
    tmp_path: Path,
    document: object = DOCUMENT,
    manifest: object = json.loads(MANIFEST.read_bytes()),
    fetch: Callable[[str], bytes] = _unreachable,
) -> int:
    recorded: Final = tmp_path / "recorded"
    recorded.mkdir(parents=True, exist_ok=True)
    (recorded / "all.json").write_bytes(ALL_BYTES if document is DOCUMENT else json.dumps(document).encode("utf-8"))
    (recorded / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return sync.main(
        [
            "--repo-root",
            str(tmp_path),
            "--all-json",
            str(recorded / "all.json"),
            "--manifest-json",
            str(recorded / "manifest.json"),
        ],
        fetch=fetch,
    )


def _snapshot_path(tmp_path: Path) -> Path:
    return tmp_path / sync.SNAPSHOT_RELPATH


def _with_model(document: object, provider: str, model: str, cost: object) -> dict[str, object]:
    source: Final = copy.deepcopy(document)
    source[provider]["models"] = {**source[provider]["models"], model: {"id": model, "cost": cost}}
    return source


def _without_models(document: object, provider: str, *models: str) -> dict[str, object]:
    source: Final = copy.deepcopy(document)
    source[provider]["models"] = {
        name: value for name, value in source[provider]["models"].items() if name not in models
    }
    return source


def test_snapshot_keeps_mapped_vendors_and_only_the_matching_token_prices(tmp_path: Path, capsys) -> None:
    assert _run(tmp_path) == 0

    snapshot = json.loads(_snapshot_path(tmp_path).read_text(encoding="utf-8"))
    assert snapshot["source"] == "https://basellm.github.io/llm-metadata/api/all.json"
    assert snapshot["license"] == "Apache-2.0"
    assert snapshot["source_generated_at"] == "2026-12-04T12:59:50.808Z"
    assert snapshot["source_sha256"] == hashlib.sha256(ALL_BYTES).hexdigest()
    assert snapshot["catalogs"] == {
        "bigmodel.cn": {"provider": "zhipuai", "cny": True},
        "zai": {"provider": "zai", "cny": False},
        "moonshot": {"provider": "moonshotai", "cny": False},
        "moonshot_cn": {"provider": "moonshotai-cn", "cny": True},
        "minimax_cn": {"provider": "minimax-cn", "cny": True},
        "volcengine": {"provider": "volcengine", "cny": True},
        "deepseek": {"provider": "deepseek", "cny": False},
    }
    models = {name: sorted(provider["models"]) for name, provider in snapshot["providers"].items()}
    assert models == {
        "zhipuai": ["glm-5", "glm-5.3"],
        "zai": ["glm-5.3"],
        "moonshotai": ["kimi-k3"],
        "moonshotai-cn": ["kimi-k3"],
        "minimax-cn": ["MiniMax-M3"],
        "volcengine": ["doubao-seed-1-6-251015"],
        "deepseek": ["deepseek-v4-pro"],
    }
    assert snapshot["providers"]["zhipuai"]["models"]["glm-5"] == {
        "input": 4.0,
        "output": 18.0,
        "cache_read": 1.0,
        "cache_write": 0.0,
        "currency": "CNY",
        "tiers": [
            {
                "input": 6.0,
                "output": 22.0,
                "cache_read": 1.5,
                "cache_write": None,
                "tier": {"size": 32000, "type": "context"},
            }
        ],
    }
    assert snapshot["providers"]["volcengine"]["models"]["doubao-seed-1-6-251015"]["tiers"][0]["cache_read"] is None
    assert snapshot["providers"]["deepseek"]["models"]["deepseek-v4-pro"] == {
        "input": 0.44,
        "output": 3.96,
        "cache_read": 0.044,
        "cache_write": None,
        "currency": "USD",
        "tiers": [],
    }
    assert "SYNC FAILED" not in capsys.readouterr().err


def test_snapshot_output_is_deterministic(tmp_path: Path) -> None:
    first: Final = tmp_path / "first"
    second: Final = tmp_path / "second"
    assert _run(first) == 0 and _run(second) == 0

    written: Final = _snapshot_path(first).read_bytes()
    assert written == _snapshot_path(second).read_bytes()
    assert written.endswith(b"\n") and b"\r" not in written
    parsed = json.loads(written)
    assert written.decode("utf-8") == json.dumps(parsed, indent=2, ensure_ascii=False, sort_keys=True) + "\n"


def test_first_run_reports_every_kept_model_as_added(tmp_path: Path, capsys) -> None:
    assert _run(tmp_path) == 0

    assert "zhipuai: kept=2 dropped=1 added=2 removed=0 changed=0" in capsys.readouterr().out


def test_refresh_reports_added_removed_and_changed_models_against_the_committed_snapshot(
    tmp_path: Path,
    capsys,
) -> None:
    assert _run(tmp_path) == 0
    refreshed = _with_model(
        _without_models(DOCUMENT, "zhipuai", "glm-5.3"),
        "zhipuai",
        "glm-6",
        {"input": 1, "output": 2, "currency": "CNY"},
    )
    refreshed["zhipuai"]["models"]["glm-5"]["cost"]["input"] = 5

    assert _run(tmp_path, refreshed) == 0

    assert "zhipuai: kept=2 dropped=1 added=1 removed=1 changed=1" in capsys.readouterr().out
    assert sorted(
        json.loads(_snapshot_path(tmp_path).read_text(encoding="utf-8"))["providers"]["zhipuai"]["models"]
    ) == [
        "glm-5",
        "glm-6",
    ]


def test_unchanged_refresh_leaves_the_committed_snapshot_bytes_alone(tmp_path: Path) -> None:
    assert _run(tmp_path) == 0
    before: Final = _snapshot_path(tmp_path).read_bytes()

    assert _run(tmp_path) == 0

    assert _snapshot_path(tmp_path).read_bytes() == before


def _string_input(document: object) -> dict[str, object]:
    return _with_model(document, "zhipuai", "glm-5.3", {"input": "8", "output": 28, "currency": "CNY"})


def _request_tier(document: object) -> dict[str, object]:
    cost: Final = {
        "input": 0.8,
        "output": 8,
        "currency": "CNY",
        "tiers": [{"input": 1.2, "output": 16, "tier": {"size": 1000, "type": "request"}}],
    }
    return _with_model(_without_models(document, "volcengine"), "volcengine", "doubao-seed-1-6-251015", cost)


def _euro(document: object) -> dict[str, object]:
    return _with_model(document, "zhipuai", "glm-5.3", {"input": 1, "output": 2, "currency": "EUR"})


def _zero_tier_size(document: object) -> dict[str, object]:
    cost: Final = {
        "input": 0.8,
        "output": 8,
        "currency": "CNY",
        "tiers": [{"input": 1.2, "output": 16, "tier": {"size": 0, "type": "context"}}],
    }
    return _with_model(_without_models(document, "volcengine"), "volcengine", "doubao-seed-1-6-251015", cost)


def _missing_output(document: object) -> dict[str, object]:
    return _with_model(document, "zhipuai", "glm-5.3", {"input": 8, "currency": "CNY"})


def _not_a_mapping(document: object) -> object:
    return []


def _missing_vendor(document: object) -> dict[str, object]:
    return _without_models(document, "volcengine", *DOCUMENT["volcengine"]["models"])


def _vendor_without_prices(document: object) -> dict[str, object]:
    return _without_models(document, "moonshotai-cn", "kimi-k3")


@pytest.mark.parametrize(
    ("corrupt", "reason"),
    [
        (_not_a_mapping, "structure"),
        (_missing_vendor, "volcengine"),
        (_string_input, "zhipuai/glm-5.3"),
        (_request_tier, "context"),
        (_zero_tier_size, "volcengine/doubao-seed-1-6-251015"),
        (_euro, "currency"),
        (_missing_output, "zhipuai/glm-5.3"),
        (_vendor_without_prices, "moonshotai-cn"),
    ],
)
def test_abnormal_source_data_fails_without_writing(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    corrupt: Callable[[object], object],
    reason: str,
) -> None:
    assert _run(tmp_path) == 0
    before: Final = _snapshot_path(tmp_path).read_bytes()
    fresh: Final = tmp_path / "fresh"
    fresh.mkdir()
    assert not _snapshot_path(fresh).exists()

    assert _run(tmp_path, corrupt(DOCUMENT)) == 1
    assert _run(fresh, corrupt(DOCUMENT)) == 1

    errors: Final = capsys.readouterr().err
    assert errors.startswith("SYNC FAILED:") and reason in errors
    assert _snapshot_path(tmp_path).read_bytes() == before
    assert not _snapshot_path(fresh).exists()


def test_manifest_without_a_generation_time_fails(tmp_path: Path, capsys) -> None:
    assert _run(tmp_path, manifest={"version": 1}) == 1
    assert "generatedAt" in capsys.readouterr().err
    assert not _snapshot_path(tmp_path).exists()


def test_download_failure_fails_without_writing(tmp_path: Path, capsys) -> None:
    def offline(url: str) -> bytes:
        raise httpx.ConnectError("offline", request=httpx.Request("GET", url))

    code: Final = sync.main(["--repo-root", str(tmp_path)], fetch=offline)

    assert code == 1
    assert "SYNC FAILED" in capsys.readouterr().err
    assert not _snapshot_path(tmp_path).exists()


def test_every_catalog_points_at_a_known_vendor() -> None:
    assert sorted(sync.CATALOGS) == [
        "bigmodel.cn",
        "deepseek",
        "minimax_cn",
        "moonshot",
        "moonshot_cn",
        "volcengine",
        "zai",
    ]
    assert sync.CATALOGS["bigmodel.cn"] == ("zhipuai", True) and sync.CATALOGS["zai"] == ("zai", False)


def test_free_model_keeps_zero_prices(tmp_path: Path) -> None:
    free: Final = _with_model(
        DOCUMENT,
        "zhipuai",
        "free-model",
        {
            "input": 0,
            "output": 0,
            "cache_read": 0,
            "cache_write": 0,
            "currency": "CNY",
            "tiers": [{"input": 0, "output": 0, "cache_read": 0, "tier": {"size": 8000, "type": "context"}}],
        },
    )

    assert _run(tmp_path, free) == 0

    snapshot: Final = json.loads(_snapshot_path(tmp_path).read_text(encoding="utf-8"))
    assert snapshot["providers"]["zhipuai"]["models"]["free-model"] == {
        "input": 0.0,
        "output": 0.0,
        "cache_read": 0.0,
        "cache_write": 0.0,
        "currency": "CNY",
        "tiers": [
            {
                "input": 0.0,
                "output": 0.0,
                "cache_read": 0.0,
                "cache_write": None,
                "tier": {"size": 8000, "type": "context"},
            }
        ],
    }


@pytest.mark.parametrize(
    "cost",
    [
        {"input": "1", "output": "2"},
        {"input": 1, "output": 2, "tiers": [{"input": "1", "output": 2, "tier": {"size": "8000", "type": "context"}}]},
    ],
    ids=["base_price", "tier_price"],
)
def test_prices_given_as_text_fail_instead_of_being_coerced(tmp_path: Path, capsys, cost: object) -> None:
    document: Final = _with_model(DOCUMENT, "zhipuai", "text-priced", cost)

    assert _run(tmp_path, document) == 1
    assert "zhipuai/text-priced" in capsys.readouterr().err


def test_download_reads_both_source_urls(tmp_path: Path) -> None:
    requested: Final[list[str]] = []

    def fetch(url: str) -> bytes:
        requested.append(url)
        return MANIFEST.read_bytes() if url.endswith("manifest.json") else ALL_BYTES

    assert sync.main(["--repo-root", str(tmp_path)], fetch=fetch) == 0

    assert requested == [sync.ALL_URL, "https://basellm.github.io/llm-metadata/api/manifest.json"]
    downloaded: Final = tmp_path / (
        "ui/litellm-dashboard/src/app/(dashboard)/models-and-endpoints/utils/basellmReferencePrices.json"
    )
    assert json.loads(downloaded.read_text(encoding="utf-8"))["source_sha256"] == hashlib.sha256(ALL_BYTES).hexdigest()
