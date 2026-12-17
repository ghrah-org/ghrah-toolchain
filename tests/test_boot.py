# SPDX-FileCopyrightText: 2026 chenxya <chenxya@ghrah.org>
#
# # SPDX-License-Identifier: Apache-2.0

"""正式安装代引导目标、回退与快照恢复。"""

from pathlib import Path

import pytest
from formal_generation_fixture import generation

from ghrah_toolchain.boot import resolve_boot_target
from ghrah_toolchain.layout import DistroLayout, DistroToml, resolve_data_root


def _add_version(root: Path, version: str) -> Path:
    target = root / "generic" / "generations" / version
    generation(target)
    return target


def _make_distro(root: Path) -> DistroLayout:
    layout = DistroLayout(root / "generic")
    layout.current.symlink_to(_add_version(root, "2026.09"), target_is_directory=True)
    return layout


@pytest.fixture
def installed_root(tmp_path):
    _make_distro(tmp_path)
    return tmp_path


def test_resolve_data_root_override(tmp_path: Path) -> None:
    layout = DistroLayout(root=tmp_path / "generic")
    toml = DistroToml(data_root=str(tmp_path / "external-data"))
    assert resolve_data_root(layout, toml) == tmp_path / "external-data"
    assert resolve_data_root(layout, DistroToml()) == tmp_path / "generic" / "data"


# ── 目标解析 ─────────────────────────────────────────────────


def test_resolve_boot_target_from_current(tmp_path: Path) -> None:
    _make_distro(tmp_path)
    target = resolve_boot_target("generic", None, root=tmp_path)
    assert target.distro == "generic"
    assert target.version == "2026.09"
    assert target.tree == (tmp_path / "generic" / "generations" / "2026.09").resolve()


def test_resolve_boot_target_uses_boot_toml_default(tmp_path: Path) -> None:
    _make_distro(tmp_path)
    (tmp_path / "boot.toml").write_text('default = "generic/2026.09"\n', encoding="utf-8")
    target = resolve_boot_target(None, None, root=tmp_path)
    assert target.distro == "generic"


def test_resolve_boot_target_requires_distro(tmp_path: Path) -> None:
    from ghrah_toolchain.errors import ToolchainError

    with pytest.raises(ToolchainError, match="未指定发行版"):
        resolve_boot_target(None, None, root=tmp_path)


def test_resolve_boot_target_unknown_distro(tmp_path: Path) -> None:
    from ghrah_toolchain.errors import ToolchainError

    _make_distro(tmp_path)
    with pytest.raises(ToolchainError, match="未安装"):
        resolve_boot_target("nope", None, root=tmp_path)


def test_resolve_boot_target_unknown_distro_reports_origin_and_candidates(
    tmp_path: Path,
) -> None:
    """悬空引导项要报出名称来源与已装实例，而不是只留一个发行版名。"""
    from ghrah_toolchain.errors import ToolchainError

    (tmp_path / "generic").mkdir()  # 只需"目录存在"，不涉 current 符号链接
    (tmp_path / "boot.toml").write_text('default = "dev/2026.11-57a404a"\n', encoding="utf-8")
    with pytest.raises(ToolchainError, match="该名称来自 boot.toml 的 default") as excinfo:
        resolve_boot_target(None, None, root=tmp_path)
    assert "已安装的实例: generic" in str(excinfo.value)
    assert "--distro" in str(excinfo.value)

    with pytest.raises(ToolchainError, match="该名称来自 --distro"):
        resolve_boot_target("nope", None, root=tmp_path)


def test_resolve_boot_target_version_mismatch_rejected(tmp_path: Path) -> None:
    from ghrah_toolchain.errors import ToolchainError

    _make_distro(tmp_path)
    with pytest.raises(ToolchainError, match="不一致"):
        resolve_boot_target("generic", "2026.10", root=tmp_path)


def test_resolve_boot_target_current_escape_rejected(tmp_path: Path) -> None:
    """current 指向受管段（generations/）之外的路径时拒绝引导。"""
    from ghrah_toolchain.errors import ToolchainError

    _make_distro(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (tmp_path / "generic" / "current").unlink()
    (tmp_path / "generic" / "current").symlink_to(outside)
    with pytest.raises(ToolchainError, match="generations/ 之外"):
        resolve_boot_target("generic", None, root=tmp_path)


def test_resolve_boot_target_missing_current(tmp_path: Path) -> None:
    from ghrah_toolchain.errors import ToolchainError

    _make_distro(tmp_path)
    (tmp_path / "generic" / "current").unlink()
    with pytest.raises(ToolchainError, match="current"):
        resolve_boot_target("generic", None, root=tmp_path)


def _make_last_good(root: Path, version: str = "2026.09") -> None:
    (root / "generic" / "last-good").symlink_to(root / "generic" / "generations" / version)


def _make_fake_snapshot(root: Path) -> Path:
    snap = root / "generic" / "snapshots" / "20260924T000000-v2026.09→v2026.10"
    (snap / "data").mkdir(parents=True)
    (snap / "META.toml").write_text(
        'old_version = "2026.09"\nnew_version = "2026.10"\n', encoding="utf-8"
    )
    return snap


def test_resolve_boot_target_ref_last_good_symlink(tmp_path: Path) -> None:
    """--ref last-good：目标取 last-good 符号链接，跳过 --version 一致性校验。"""
    from ghrah_toolchain.errors import ToolchainError

    _make_distro(tmp_path)
    _add_version(tmp_path, "2026.10")
    (tmp_path / "generic" / "last-good").symlink_to(
        tmp_path / "generic" / "generations" / "2026.10"
    )
    target = resolve_boot_target("generic", "2026.09", root=tmp_path, ref="last-good")
    assert target.version == "2026.10"
    assert target.tree == (tmp_path / "generic" / "generations" / "2026.10").resolve()
    with pytest.raises(ToolchainError, match="仅接受 last-good"):
        resolve_boot_target("generic", None, root=tmp_path, ref="branch:main")


def test_resolve_boot_target_ref_last_good_falls_back_to_toml(tmp_path: Path) -> None:
    """last-good 符号链接缺失 → 回退 boot.toml.last_good。"""

    _make_distro(tmp_path)
    _add_version(tmp_path, "2026.10")
    (tmp_path / "boot.toml").write_text(
        'default = "generic/2026.09"\nlast_good = "generic/2026.10"\n', encoding="utf-8"
    )
    target = resolve_boot_target("generic", None, root=tmp_path, ref="last-good")
    assert target.version == "2026.10"


def test_resolve_boot_target_ref_last_good_missing(tmp_path: Path) -> None:
    from ghrah_toolchain.errors import ToolchainError

    _make_distro(tmp_path)
    with pytest.raises(ToolchainError, match="last-good 未设置"):
        resolve_boot_target("generic", None, root=tmp_path, ref="last-good")


def test_restore_snapshot_with_yes(installed_root, monkeypatch):
    from ghrah_toolchain import boot

    root = installed_root
    _make_last_good(root)
    snap = _make_fake_snapshot(root)
    restored = []
    monkeypatch.setattr(boot.snapshot, "restore", lambda *args: restored.append(args[-1]))
    target = resolve_boot_target("generic", None, root=root, ref="last-good")
    boot.restore_boot_snapshot(target, yes=True)
    assert restored == [snap]


@pytest.mark.parametrize(("interactive", "diagnostic"), [(False, "--yes"), (True, "已取消")])
def test_restore_snapshot_requires_confirmation(
    installed_root, monkeypatch, interactive, diagnostic
):
    from ghrah_toolchain.boot import restore_boot_snapshot
    from ghrah_toolchain.errors import ToolchainError

    root = installed_root
    _make_last_good(root)
    _make_fake_snapshot(root)
    monkeypatch.setattr("sys.stdin.isatty", lambda: interactive, raising=False)
    monkeypatch.setattr("builtins.input", lambda *a: "n")
    target = resolve_boot_target("generic", None, root=root, ref="last-good")
    with pytest.raises(ToolchainError, match=diagnostic):
        restore_boot_snapshot(target, yes=False)


def test_resolve_boot_target_generation_escape_still_rejected(tmp_path: Path) -> None:
    """generations 段内多层目标（generations/<gen>/sub）不算单层代，拒绝。"""
    from ghrah_toolchain.errors import ToolchainError

    _make_distro(tmp_path)
    deep = tmp_path / "generic" / "generations" / "2026.09" / "sub"
    deep.mkdir(parents=True)
    (tmp_path / "generic" / "current").unlink()
    (tmp_path / "generic" / "current").symlink_to(deep)
    with pytest.raises(ToolchainError, match="之外"):
        resolve_boot_target("generic", None, root=tmp_path)


def test_resolve_boot_target_ref_last_good_generation(tmp_path: Path) -> None:
    """--ref last-good：符号链接指向代目录时目标为该代。"""
    _make_distro(tmp_path)
    gen = tmp_path / "generic" / "generations" / "2026.09"
    (tmp_path / "generic" / "last-good").symlink_to(gen)
    target = resolve_boot_target("generic", None, root=tmp_path, ref="last-good")
    assert target.version == "2026.09"
    assert target.tree == gen.resolve()


def test_resolve_boot_target_ref_last_good_toml_generation(tmp_path: Path) -> None:
    """last-good 符号链接缺失 → 回退 boot.toml.last_good（generations 优先查）。"""
    gen = tmp_path / "generic" / "generations" / "2026.09"
    gen.mkdir(parents=True)
    (tmp_path / "generic" / "distro.toml").write_text(
        "[distro]\nname = 'generic'\n", encoding="utf-8"
    )
    (tmp_path / "boot.toml").write_text(
        'default = "generic/2026.09"\nlast_good = "generic/2026.09"\n', encoding="utf-8"
    )
    target = resolve_boot_target("generic", None, root=tmp_path, ref="last-good")
    assert target.version == "2026.09"
