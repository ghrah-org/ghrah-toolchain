# SPDX-License-Identifier: Apache-2.0
"""新版安装代的摘要、数据快照边界和失败回退。"""

import hashlib
from zipfile import ZipFile

import pytest

from ghrah_toolchain.boot import BootTarget
from ghrah_toolchain.errors import BuildError, ToolchainError
from ghrah_toolchain.init_generation import (
    PINS,
    PLAN,
    _init_module,
    _python_request,
    _rollback_unready,
    require_formal_generation,
    verify_generation_plan,
)
from ghrah_toolchain.layout import BootToml, DistroLayout, DistroToml, snapshots_dir
from ghrah_toolchain.materialize import GENERATION_TOML, GenerationSpec, read_generation
from ghrah_toolchain.runtime_plan import _wheel
from ghrah_toolchain.runtime_ref import repoint_current, repoint_last_good


def test_manager_wheel_uses_internal_module(tmp_path):
    module = "ghrah_service_manager"
    name = "ghrah-service-manager"
    relative = f"components/{name}/{module}-0.1.0-py3-none-any.whl"
    wheel = tmp_path / relative
    wheel.parent.mkdir(parents=True)
    with ZipFile(wheel, "w") as archive:
        archive.writestr(f"{module}/__main__.py", "")
    _wheel(wheel, module, bootstrap=name)
    assert _init_module({"system": {"manager": relative}, "wheels": {name: relative}}) == module
    with ZipFile(wheel, "w"):
        pass
    with pytest.raises(BuildError, match="缺少可启动模块"):
        _wheel(wheel, module, bootstrap=name)


def test_manager_wheel_rejects_mismatched_or_mixed_locks():
    current = "components/ghrah-service-manager/ghrah_service_manager-0.1.0-py3-none-any.whl"
    legacy = "legacy/ghrah_init-0.1.0-py3-none-any.whl"
    plan = {"system": {"manager": current}, "wheels": {"ghrah-service-manager": legacy}}
    with pytest.raises(ToolchainError, match="须唯一锁定"):
        _init_module(plan)
    plan["wheels"] = {"ghrah-service-manager": current, "ghrah-init": legacy}
    with pytest.raises(ToolchainError, match="须唯一锁定"):
        _init_module(plan)
    plan["system"]["manager"] = legacy
    with pytest.raises(ToolchainError, match="须从 ghrah-service-manager"):
        _init_module(plan)


def test_python_request_installs_the_exact_build_version():
    assert _python_request({"python": "3.15.1"}) == "3.15.1"
    assert _python_request({"python": "3.15.1", "python_version": "==3.15.*"}) == "3.15.1"
    with pytest.raises(ValueError, match="system.python_version"):
        _python_request({"python": "3.15.1", "python_version": "==3.16.*"})


def _generation(layout, name):
    target = layout.generations / name
    target.mkdir(parents=True)
    (target / PLAN).write_text("{}\n")
    (target / PINS).write_text("")
    spec = GenerationSpec(
        name,
        "a" * 40,
        hashlib.sha256(b"").hexdigest(),
        runtime_plan_sha256=hashlib.sha256(b"{}\n").hexdigest(),
    )
    (target / GENERATION_TOML).write_text(spec.canonical_content())
    return target


def test_prototype_install_generation_is_rejected(tmp_path):
    generation = _generation(DistroLayout(tmp_path / "probe"), "prototype")
    with pytest.raises(ToolchainError, match="无法读取运行描述"):
        require_formal_generation(generation)


def test_generation_detects_modified_plan_and_pins(tmp_path):
    target = _generation(DistroLayout(tmp_path / "probe"), "first")
    info = read_generation(target)
    verify_generation_plan(target, info)
    for name in (PLAN, PINS):
        path = target / name
        original = path.read_bytes()
        path.write_bytes(b"changed")
        with pytest.raises(ToolchainError, match=name):
            verify_generation_plan(target, info)
        path.write_bytes(original)


def test_rollback_restores_only_current_failed_candidate(tmp_path, monkeypatch):
    layout = DistroLayout(tmp_path / "probe")
    old = _generation(layout, "old")
    candidate = _generation(layout, "candidate")
    other = _generation(layout, "other")
    repoint_last_good(layout.root, old.name)
    repoint_current(layout.root, candidate.name)
    boot = BootToml(default="probe/candidate")
    boot.save(tmp_path)
    target = BootTarget("probe", "candidate", candidate, layout, DistroToml())
    monkeypatch.setattr("ghrah_toolchain.init_generation._plan", lambda _: {})
    monkeypatch.setattr("ghrah_toolchain.init_generation._init_module", lambda _: "fixture")
    monkeypatch.setattr("ghrah_toolchain.init_generation._preflight", lambda *args: None)
    _rollback_unready(target)
    assert layout.current.resolve() == old
    assert layout.last_good.resolve() == old
    assert BootToml.load(tmp_path).default == "probe/old"
    repoint_current(layout.root, other.name)
    _rollback_unready(target)
    assert layout.current.resolve() == other


def test_external_snapshots_isolated_between_named_runtime_plans(tmp_path):
    parent = tmp_path / "disk"
    locations = []
    for name in ("left", "right"):
        layout = DistroLayout(tmp_path / "home" / name)
        generation = _generation(layout, "first")
        repoint_current(layout.root, generation.name)
        locations.append(snapshots_dir(layout, DistroToml(data_root=str(parent / name))))
    assert locations[0].parent == locations[1].parent == parent / "snapshots"
    assert locations[0] != locations[1]


@pytest.mark.parametrize("check", [True, False])
def test_corrupt_package_rejected_before_candidate_selection(tmp_path, monkeypatch, check):
    """即使预览或已有同名安装代，也须先拒绝摘要失配的传入制品。"""
    from ghrah_toolchain import init_generation, package_release

    source = tmp_path / "candidate"
    source.mkdir()
    plan = {"schema": 3, "source_commit": "0" * 64, "assembly": {}}
    monkeypatch.setattr(init_generation, "_plan", lambda path: plan)
    monkeypatch.setattr(package_release, "verify_release_inputs", lambda root, plan: b"")
    with pytest.raises(ToolchainError, match="摘要不符"):
        init_generation.install_release(
            DistroLayout(tmp_path / "instance"), source, update=True, check=check
        )
