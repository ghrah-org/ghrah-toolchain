# SPDX-License-Identifier: Apache-2.0
"""新版安装代的摘要、数据快照边界和失败回退。"""

import hashlib

import pytest

from ghrah_toolchain.boot import BootTarget
from ghrah_toolchain.errors import ToolchainError
from ghrah_toolchain.init_generation import PINS, PLAN, _rollback_unready, verify_generation_plan
from ghrah_toolchain.layout import BootToml, DistroLayout, DistroToml, snapshots_dir
from ghrah_toolchain.materialize import GENERATION_TOML, GenerationSpec, read_generation
from ghrah_toolchain.runtime_ref import repoint_current, repoint_last_good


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


def test_rollback_restores_only_current_failed_candidate(tmp_path):
    layout = DistroLayout(tmp_path / "probe")
    old = _generation(layout, "old")
    candidate = _generation(layout, "candidate")
    other = _generation(layout, "other")
    repoint_last_good(layout.root, old.name)
    repoint_current(layout.root, candidate.name)
    boot = BootToml(default="probe/candidate")
    boot.save(tmp_path)
    target = BootTarget("probe", "candidate", candidate, layout, DistroToml())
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
