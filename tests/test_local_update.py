# SPDX-License-Identifier: Apache-2.0
"""离线更新的身份、互斥、指针与恢复边界。"""

from copy import deepcopy
from types import SimpleNamespace

import pytest

from ghrah_toolchain import local_update as update
from ghrah_toolchain import update_journal as journal
from ghrah_toolchain.errors import ToolchainError
from ghrah_toolchain.layout import DistroLayout
from ghrah_toolchain.package_replay import _changes


def _plan(revision):
    profile = dict(id="ghrah", version="0.3.0-alpha.1", revision=revision, sha256="a" * 64)
    member = dict(profile, id="observer", revision=2)
    assembly = dict(
        root="desktop",
        revision=1,
        profile=profile,
        snapshot_target="linux-x86_64-gnu",
        lock=dict(members=[member]),
    )
    return dict(
        id="ghrah",
        version=profile["version"],
        schema=3,
        target="linux-x86_64",
        boot=["observer"],
        assembly=assembly,
    )


def test_compare_pins_by_package_version():
    before, after = _plan(6), _plan(7)
    assert [row["id"] for row in _changes(before, after)] == ["ghrah"]
    after["assembly"]["lock"]["members"][0]["sha256"] = "b" * 64
    with pytest.raises(ToolchainError, match="同号"):
        _changes(before, after)
    after["assembly"]["lock"]["members"][0]["revision"] = 3
    assert len(_changes(before, after)) == 2


@pytest.mark.parametrize(
    "key,value", [("root", "other"), ("snapshot_target", "windows-x86_64"), ("revision", 2)]
)
def test_reject_local_or_foreign_identity(key, value):
    after = _plan(7)
    after["assembly"][key] = value
    with pytest.raises(ToolchainError):
        _changes(_plan(5), after)


@pytest.fixture
def layout(tmp_path):
    layout = DistroLayout(tmp_path / "demo")
    layout.data.mkdir(parents=True)
    layout.distro_toml.write_text('[distro]\nname="demo"\n')
    return layout


def _doc(op):
    return {
        "schema": 1,
        "name": "demo",
        "operation": op,
        "baseline": {"generation": "plan-" + "1" * 20},
        "candidate": {"generation": "plan-" + "2" * 20},
    }


@pytest.mark.parametrize("op", ["", "../other", "test/file", "a" * 65, ".op"])
def test_invalid_operation(layout, op):
    with pytest.raises(ToolchainError, match="操作号"):
        journal.directory(layout, op)


def test_exclusive_journal_and_old_receipt(layout):
    first, second = _doc("first"), _doc("second")
    journal.directory(layout, "first").mkdir(parents=True)
    pending = journal.record(layout, first, "before-stop")
    with pytest.raises(ToolchainError, match="未完成"):
        journal.record(layout, second, "before-stop")
    assert journal.pending(layout) == pending
    saved = journal.record(layout, pending, "cancelled")
    journal.require_idle(layout)
    journal.record(layout, second, "before-stop")
    assert update._active(layout, "first") == saved
    assert journal.pending(layout)["operation"] == "second"
    with pytest.raises(ToolchainError, match="确认或恢复"):
        journal.require_idle(layout)


def test_failed_journal_replace_preserves_receipt(layout, monkeypatch):
    pending = journal.record(layout, _doc("first"), "before-stop")

    def fail(*_args):
        raise OSError("disk full")

    monkeypatch.setattr(journal.os, "replace", fail)
    with pytest.raises(OSError):
        journal.record(layout, pending, "before-switch")
    assert journal.pending(layout) == pending


def test_corrupt_journal_blocks_recovery(layout):
    (layout.root / ".local-update.json").write_text("{}")
    with pytest.raises(ToolchainError, match="损坏"):
        journal.require_idle(layout)


def test_changed_data_identity_or_snapshot_path(layout):
    _, _, binding = update._configuration(layout)
    layout.data.rename(layout.root / "old-data")
    layout.data.mkdir()
    with pytest.raises(ToolchainError, match="数据根"):
        update._bound(layout, dict(configuration=binding))
    layout.snapshots.symlink_to(layout.root.parent, target_is_directory=True)
    with pytest.raises(ToolchainError):
        update._configuration(layout)


def test_recovery_does_not_overwrite_third_generation(layout, monkeypatch):
    doc = dict(_doc("checked"), state="before-switch")
    monkeypatch.setattr(update, "_current", lambda _: SimpleNamespace(version="other"))
    with pytest.raises(ToolchainError, match="拒绝覆盖"):
        update._restore(layout, doc)


def test_authorized_cancellation_before_pointer_switch(layout, monkeypatch):
    doc = journal.record(layout, _doc("interrupted"), "before-stop")
    doc = journal.record(layout, doc, "before-switch")
    monkeypatch.setattr(
        update, "_current", lambda _: SimpleNamespace(version=doc["baseline"]["generation"])
    )
    monkeypatch.setattr(update, "_verified", lambda *_: None)
    assert update._restore(layout, doc)["state"] == "cancelled"
    assert journal.pending(layout) is None


def test_live_confirmation_needs_enabled_services_and_generation(layout, monkeypatch):
    entry = _doc("confirm")["candidate"]
    services = {"observer": {"phase": "ready"}, "subject": {"phase": "failed", "enabled": False}}
    status = dict(
        state="running",
        generation=entry["generation"],
        init=dict(live=True, service_count=2, services=services),
    )
    monkeypatch.setattr(
        update.instances, "instance_status", lambda *args, **kwargs: deepcopy(status)
    )
    assert update._healthy(layout, entry) == ["observer"]
    for obj, k, v in [
        (status, "generation", "other"),
        (status["init"], "live", False),
        (services["subject"], "enabled", True),
        (services["observer"], "phase", "failed"),
    ]:
        prior = obj[k]
        obj[k] = v
        with pytest.raises(ToolchainError, match="就绪"):
            update._healthy(layout, entry)
        obj[k] = prior


def test_truncated_start_history_is_not_safe_for_recovery(layout):
    import json

    corrupt = dict(_doc("corrupt"), state="manual", history=["before-stop", "manual"])
    (layout.root / ".local-update.json").write_text(json.dumps(corrupt))
    with pytest.raises(ToolchainError, match="损坏"):
        journal.load(layout)


def test_data_lease_blocks_second_writer(tmp_path):
    from ghrah_toolchain.recovery_data import data_lease

    data = tmp_path / "data"
    data.mkdir()
    with data_lease(data), pytest.raises(ToolchainError, match="独占"), data_lease(data):
        pytest.fail("不应允许并发写入")
    with data_lease(data):
        assert not list(data.iterdir())


def test_windows_checks_installed_path_in_utf16(tmp_path):
    from zipfile import ZipFile

    from ghrah_toolchain.package_replay import _check_paths

    wheel = tmp_path / "service.whl"
    with ZipFile(wheel, "w") as archive:
        archive.writestr("module/" + "𠮷" * 110 + ".py", "pass")
    with pytest.raises(ToolchainError, match="路径过长"):
        _check_paths(tmp_path, [wheel])


def test_reject_reserved_operation_names(layout):
    with pytest.raises(ToolchainError, match="操作号"):
        journal.directory(layout, "com1")
