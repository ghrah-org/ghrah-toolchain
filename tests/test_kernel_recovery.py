# SPDX-License-Identifier: Apache-2.0
"""跨实现兼容判据的离线边界。用临时数据验证拒绝时不改写原库。"""

import hashlib
import json
import sqlite3
import sys
from contextlib import closing

import pytest

from ghrah_toolchain import recovery_data
from ghrah_toolchain.errors import ToolchainError
from ghrah_toolchain.kernel_recovery import check_pair, crosses
from ghrah_toolchain.recovery_data import data_lease, inspect_data
from ghrah_toolchain.rolling import check_package_rollback

linux = pytest.mark.skipif(sys.platform != "linux", reason="当前原生制品只在 Linux 上验收")


def _policy(root):
    path = root / "init/service-policy.sqlite3"
    path.parent.mkdir()
    with closing(sqlite3.connect(path, autocommit=True)) as db:
        db.execute("PRAGMA user_version=1")
        db.execute(
            "CREATE TABLE boot_policy (service TEXT NOT NULL, component TEXT NOT NULL, "
            "definition TEXT NOT NULL, enabled INTEGER NOT NULL CHECK (enabled IN (0, 1)), "
            "PRIMARY KEY (service, component, definition)) STRICT"
        )
    return path


@pytest.mark.parametrize("first,second", [(2, 4), (4, 2), (3, 4), (4, 3)])
def test_no_implicit_rollback_or_unreviewed_pair(first, second):
    before = {"schema": first, "id": "unreviewed"}
    after = {"schema": second, "id": "unreviewed"}
    assert crosses(before, after)
    with pytest.raises(ToolchainError, match="数据兼容证据"):
        check_pair(before, after)
    with pytest.raises(ToolchainError, match="数据写入程序"):
        check_package_rollback(after, before)


@linux
def test_empty_is_only_valid_before_initialization(tmp_path):
    assert inspect_data(tmp_path, "kernel-only", initialized=False) == {}
    with pytest.raises(ToolchainError, match="缺少数据库"):
        inspect_data(tmp_path, "kernel-only", initialized=True)
    path = _policy(tmp_path)
    before = path.read_bytes()
    result = inspect_data(tmp_path, "kernel-only", initialized=True)
    assert result["init/service-policy.sqlite3"]["user_version"] == 1
    assert path.read_bytes() == before
    assert list(path.parent.iterdir()) == [path]
    with pytest.raises(ToolchainError, match="缺少数据库"):
        inspect_data(tmp_path, "core-minimal", initialized=True)


@linux
@pytest.mark.parametrize(
    "file", ["migration.pending", "extra.sqlite3-wal", "service-policy.sqlite3-journal"]
)
def test_unrecognized_migration_files(tmp_path, file):
    path = _policy(tmp_path)
    path.with_name(file).write_bytes(b"pending")
    with pytest.raises(ToolchainError, match="迁移文件"):
        inspect_data(tmp_path, "kernel-only", initialized=True)


@linux
def test_cannot_follow_links_or_share_a_writer(tmp_path):
    path = _policy(tmp_path)
    alias = tmp_path / "other"
    alias.symlink_to(path.parent)
    with pytest.raises(ToolchainError, match="不安全"):
        inspect_data(tmp_path, "kernel-only", initialized=True)
    with (
        data_lease(path.parent),
        pytest.raises(ToolchainError, match="独占"),
        data_lease(alias.resolve()),
    ):
        pytest.fail("同一目录只能取得一次独占锁")
    with data_lease(path.parent):
        pass


@linux
def test_incomplete_wal_is_not_silently_ignored(tmp_path):
    path = _policy(tmp_path)
    with closing(sqlite3.connect(path)) as db:
        db.execute("PRAGMA journal_mode=WAL")
    wal = path.with_name(path.name + "-wal")
    wal.write_bytes(b"short")
    with pytest.raises(ToolchainError, match="WAL|不能确认"):
        inspect_data(tmp_path, "kernel-only", initialized=True)
    assert wal.read_bytes() == b"short"


@pytest.mark.parametrize(
    "state,effect,reject",
    [
        ("running", None, True),
        ("returned", "unknown", True),
        ("pending", None, False),
        ("returned", "unspecified", False),
        ("returned", "reported", False),
    ],
)
def test_reconcile_inflight_effects(monkeypatch, state, effect, reject):
    # 给仅有两张表的临时库登记它自己的结构，单独检验数据行的判定。
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE agent_schema_versions(component, version)")
        db.execute("INSERT INTO agent_schema_versions VALUES ('agent_instance_store', 1)")
        db.execute("CREATE TABLE managed_tool_calls(state, effect_state)")
        db.execute("INSERT INTO managed_tool_calls VALUES (?,?)", (state, effect))
        rows = db.execute(
            "SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name"
        ).fetchall()
        digest = hashlib.sha256(json.dumps(rows).encode()).hexdigest()
        monkeypatch.setitem(recovery_data._FORMATS, "core.sqlite3", (0, 0, digest))
        if reject:
            with pytest.raises(ToolchainError, match="先对账"):
                recovery_data._inspect(db, "core.sqlite3")
        else:
            assert recovery_data._inspect(db, "core.sqlite3")["agent_instance_store"] == 1
        assert db.execute("SELECT * FROM managed_tool_calls").fetchall() == [(state, effect)]


@linux
@pytest.mark.parametrize("suffix", ["-wal", "-shm", "-journal"])
def test_optional_model_store_requires_database(tmp_path, suffix):
    (tmp_path / ("agentconf.sqlite3" + suffix)).touch()
    with pytest.raises(ToolchainError, match="未核验"):
        inspect_data(tmp_path, "subject-abilities", initialized=False)
