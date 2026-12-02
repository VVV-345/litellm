"""验证已审阅策略升级的精确边界及备份失败补偿，不连接生产数据库。"""

from pathlib import Path

import pytest
from account_pool import release_compatibility as compatibility
from account_pool.release_service import ReleaseService
from account_pool.release_store import ReleaseStore
from test_release_database import Database
from test_releases import CURRENT, NEW, Clock, Runtime, action, queued


@pytest.fixture
def reviewed_policy_pair(monkeypatch: pytest.MonkeyPatch):
    policy = b'''SQL = "CREATE TABLE IF NOT EXISTS account_pool_policies (payload jsonb NOT NULL)"
class AccountPolicy(BaseModel):
    enabled: bool = True
'''
    before = (("schema.prisma", b"unchanged"), ("account_pool/policies.py", policy))
    after = (before[0], (before[1][0], policy + b"    identity: str | None = None\n"))
    digests = (
        compatibility.manager_source_digest(before), compatibility.manager_source_digest(after),
    )
    monkeypatch.setattr(compatibility, "REVIEWED_POLICY_UPGRADE_DIGESTS", (digests,), raising=False)
    return before, after


def test_reviewed_policy_upgrade_is_exact_and_one_way(reviewed_policy_pair) -> None:
    before, after = reviewed_policy_pair
    assert compatibility.additive_manager_schema_upgrade(before, after)
    assert not compatibility.additive_manager_schema_upgrade(after, before)
    assert not compatibility.additive_manager_schema_upgrade(before, before)
    assert not compatibility.forward_compatible_manager_upgrade(before, after)
    for changed in (
        (("schema.prisma", b"changed"), after[1]),
        (after[0], (after[1][0], after[1][1] + b"\ndef serializer(): return {'identity': 'active'}\n")),
        (after[0], (after[1][0], after[1][1].replace(b"str | None", b"int | None"))),
        (*after, ("bad.py", b'SQL="DROP TABLE account_pool_policies"')),
        (*after, ("account_pool/README.md", b"unreviewed packaged file")),
        (*after, ("extra.py", b'class Policy(BaseModel):\n    enabled: bool = True\nSQL="CREATE TABLE extra (id int)"')),
        (after[0],),
    ):
        assert not compatibility.additive_manager_schema_upgrade(before, changed)
    changed_before = (before[0], (before[1][0], before[1][1] + b"\ndef legacy(): return False\n"))
    assert not compatibility.additive_manager_schema_upgrade(changed_before, after)


@pytest.mark.parametrize("backups,fail_capture,fail_apply", (
    (False, False, False), (True, False, False), (True, True, False), (True, False, True),
))
def test_reviewed_policy_upgrade_requires_verified_backup(
    tmp_path: Path, reviewed_policy_pair, backups: bool, fail_capture: bool, fail_apply: bool,
) -> None:
    before, after = reviewed_policy_pair

    class PolicyRuntime(Runtime):
        def is_additive_manager_schema_upgrade(self, current, target_pair):
            return current == CURRENT and target_pair == NEW and compatibility.additive_manager_schema_upgrade(before, after)

    runtime, clock, database = PolicyRuntime(), Clock(), Database()
    runtime.changed_schema = NEW.id
    runtime.fail_apply = NEW.id if fail_apply else None
    database.fail_capture = fail_capture
    service = ReleaseService(ReleaseStore(tmp_path, clock), runtime, 0, database if backups else None)
    service.run(queued(service, clock, action(service, "deploy", tag=NEW.commit)))
    if not backups or fail_capture or fail_apply:
        assert service.store.jobs()[0].status == ("recovered" if fail_apply else "failed")
        assert runtime.running == CURRENT
        if fail_apply:
            assert "apply:" + NEW.id in runtime.events
            assert "apply:" + CURRENT.id in runtime.events
        else:
            assert not any(event.startswith("apply:") for event in runtime.events)
    else:
        assert service.store.jobs()[0].status == "succeeded"
        assert runtime.running == NEW
    if backups and not fail_capture:
        assert service.store.backup(CURRENT.id).database_snapshot is not None
        assert database.events[:2] == ["stop", "capture"]
    assert database.data == b"current-data"
    assert not any(event.startswith("restore:") for event in database.events)
