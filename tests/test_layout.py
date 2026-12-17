# SPDX-FileCopyrightText: 2026 chenxya <chenxya@ghrah.org>
#
# # SPDX-License-Identifier: Apache-2.0

"""~/.ghrah 布局读写、toml 解析、缺省读容忍、配置写入底座测试"""

from __future__ import annotations

from pathlib import Path

import pytest

from ghrah_toolchain.layout import (
    BootToml,
    DistroLayout,
    DistroToml,
    ghrah_root,
    list_distros,
    render_distro_toml,
    resolve_distro_root,
    snapshots_dir,
)


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("GHRAH_HOME", str(tmp_path / "ghrah-home"))
    return ghrah_root()


def test_ghrah_root_env_override(home: Path, tmp_path: Path) -> None:
    assert home == tmp_path / "ghrah-home"


def test_boot_toml_missing_returns_empty(home: Path) -> None:
    """boot.toml 不存在时返回空世界（缺省读容忍）。"""
    boot = BootToml.load()
    assert boot.default is None
    assert boot.fallback is None
    assert boot.last_good is None


def test_boot_toml_parse(home: Path) -> None:
    home.mkdir(parents=True, exist_ok=True)
    (home / "boot.toml").write_text(
        'default = "generic/2026.09"\n'
        'fallback = "generic/2026.08"\n'
        'last_good = "generic/2026.09"\n',
        encoding="utf-8",
    )
    boot = BootToml.load()
    assert boot.default == "generic/2026.09"
    assert boot.fallback == "generic/2026.08"
    assert boot.last_good == "generic/2026.09"


def test_boot_toml_invalid_raises(home: Path) -> None:
    from ghrah_toolchain.errors import LayoutError

    home.mkdir(parents=True, exist_ok=True)
    (home / "boot.toml").write_text("not [ valid toml ==", encoding="utf-8")
    with pytest.raises(LayoutError):
        BootToml.load()


def test_distro_toml_missing_returns_defaults(home: Path) -> None:
    distro_dir = home / "generic"
    distro_dir.mkdir(parents=True)
    d = DistroToml.load(distro_dir)
    assert d.name == ""
    assert d.snapshot_keep == 3
    assert d.environment == {}


@pytest.mark.parametrize(
    "document",
    [
        '[runtime]\nenv = "builtin"\n',
        "[runtime.env]\nGHRAH_SUBJECT_ABILITY_SOURCE = true\n",
        '[runtime.env]\nPATH = "/tmp"\n',
        '[runtime.env]\nGHRAH_SUBJECT_ABILITY_SOURCE = "\\u0000"\n',
    ],
)
def test_distro_environment_rejects_invalid_values(tmp_path: Path, document: str) -> None:
    from ghrah_toolchain.errors import LayoutError

    (tmp_path / "distro.toml").write_text(document)
    with pytest.raises(LayoutError, match="runtime.env"):
        DistroToml.load(tmp_path)


@pytest.mark.parametrize(
    ("document", "name", "repo_path"),
    [
        (
            'distro = {\n name = "multiline",\n repo = {path = "/work/repo"},\n}\n',
            "multiline",
            "/work/repo",
        ),
        (r'distro = { name = "\x41" }', "A", ""),
        (r'distro = { name = "\e[demo]" }', "\x1b[demo]", ""),
    ],
    ids=["multiline-inline-table", "hex-escape", "escape-character"],
)
def test_distro_toml_reads_toml_11(home: Path, document: str, name: str, repo_path: str) -> None:
    """实际配置读取入口支持 TOML 1.1 新增语法。"""
    distro_dir = home / "generic"
    distro_dir.mkdir(parents=True)
    (distro_dir / "distro.toml").write_text(document, encoding="utf-8")

    distro = DistroToml.load(distro_dir)

    assert distro.name == name
    assert distro.repo_path == repo_path


def test_list_distros_empty_when_root_missing(home: Path) -> None:
    assert list_distros() == []


def test_list_distros_enumerates_only_dirs(home: Path) -> None:
    home.mkdir(parents=True)
    (home / "boot.toml").write_text("", encoding="utf-8")
    (home / "generic").mkdir()
    (home / "lab").mkdir()
    (home / ".hidden").mkdir()
    (home / "stray.txt").write_text("", encoding="utf-8")
    assert list_distros() == ["generic", "lab"]


def test_list_distros_skips_reserved_ability(home: Path) -> None:
    """``ability`` 是 ~/.ghrah 顶层保留名，不被枚举成发行版。"""
    home.mkdir(parents=True)
    (home / "generic").mkdir()
    (home / "ability").mkdir()
    (home / "ability" / "acme").mkdir()
    assert list_distros() == ["generic"]


def test_resolve_distro_root_rejects_bad_names(home: Path) -> None:
    from ghrah_toolchain.errors import LayoutError

    with pytest.raises(LayoutError):
        resolve_distro_root("")
    with pytest.raises(LayoutError):
        resolve_distro_root("a/b")
    with pytest.raises(LayoutError):
        resolve_distro_root(".hidden")
    with pytest.raises(LayoutError, match="保留名"):
        resolve_distro_root("ability")
    assert resolve_distro_root("generic") == home / "generic"


def test_distro_layout_paths(home: Path) -> None:
    layout = DistroLayout(root=home / "generic")
    assert layout.distro_toml == home / "generic" / "distro.toml"
    assert layout.data == home / "generic" / "data"
    assert layout.snapshots == home / "generic" / "snapshots"
    assert layout.current == home / "generic" / "current"
    assert layout.last_good == home / "generic" / "last-good"


def test_boot_toml_save_roundtrip_and_atomic(home: Path) -> None:
    """save → load 往返一致；原子写（不留 tmp 残件）。"""
    boot = BootToml(
        default="generic/2026.09", fallback="generic/2026.08", last_good="generic/2026.09"
    )
    boot.save()
    loaded = BootToml.load()
    assert loaded == boot
    assert (home / "boot.toml").is_file()
    leftovers = [p.name for p in home.iterdir() if p.name.startswith(".boot.toml.tmp")]
    assert leftovers == []


def test_boot_toml_save_partial_keys(home: Path) -> None:
    """None 键不落盘；往返保持 None（缺省读容忍）。"""
    BootToml(default="generic/2026.09").save()
    loaded = BootToml.load()
    assert loaded.default == "generic/2026.09"
    assert loaded.fallback is None
    assert loaded.last_good is None


def test_boot_toml_save_escapes_values(home: Path) -> None:
    BootToml(default='weird"\\name/1.0').save()
    assert BootToml.load().default == 'weird"\\name/1.0'


def test_formal_configuration(home):
    home.mkdir()
    content = render_distro_toml("demo")
    (home / "distro.toml").write_text(content)
    assert DistroToml.load(home) == DistroToml(name="demo")
    assert "subject_port" not in content and "webui_port" not in content
    assert "plugins" not in content and "abilities" not in content


def test_install_mode_rejected(home):
    from ghrah_toolchain.errors import LayoutError

    home.mkdir()
    (home / "distro.toml").write_text('[distro]\ninstall_mode="worktree"')
    with pytest.raises(LayoutError, match="install_mode"):
        DistroToml.load(home)


def test_snapshots_dir_rules(home: Path) -> None:
    """默认 <distro>/snapshots；[data] root 外置时同级跟随。"""
    layout = DistroLayout(root=home / "generic")
    assert snapshots_dir(layout, DistroToml()) == home / "generic" / "snapshots"
    toml = DistroToml(data_root=str(home / "ext" / "data"))
    assert snapshots_dir(layout, toml) == home / "ext" / "snapshots"


def test_generations_listing(home: Path) -> None:
    """generations 属性与 list_generations（空目录/缺目录 → 空）。"""
    layout = DistroLayout(root=home / "generic")
    assert layout.generations == home / "generic" / "generations"
    assert layout.list_generations() == []  # 缺目录 → 空
    (layout.generations / "2026.09").mkdir(parents=True)
    (layout.generations / "2026.09+p12345678").mkdir()
    (layout.generations / "stray.txt").write_text("x", encoding="utf-8")
    assert layout.list_generations() == ["2026.09", "2026.09+p12345678"]
