# SPDX-License-Identifier: Apache-2.0
"""开发环境的目录、配置、输入优先级和实际子进程登记。"""

import ntpath
import os
import subprocess
import sys
from dataclasses import FrozenInstanceError
from pathlib import Path, PureWindowsPath
from types import SimpleNamespace
from uuid import uuid4

import pytest
from platformdirs import api, windows

from ghrah_toolchain import dev_environment, dev_operation
from ghrah_toolchain.dev_environment import (
    NotInitializedError,
    locate,
    open_environment,
)
from ghrah_toolchain.dev_operation import child_env, resolve_operation
from ghrah_toolchain.errors import LayoutError

TARGET = "linux-x86_64-gnu"


@pytest.fixture
def base(tmp_path, monkeypatch):
    data = tmp_path.resolve() / "九夏 dev"
    for key in ("GHRAH_HOME", "MEI_HOME", "MEI_ROOT", "MEI_INDEX", "GHRAH_REPO_BUILDER"):
        monkeypatch.setenv(key, str(tmp_path / "daily" / key))
    monkeypatch.setattr(dev_operation, "execution_target", lambda: TARGET)
    return SimpleNamespace(user_data_path=data, user_cache_path=data)


def config(location, *, target=TARGET, builder=None):
    location.root.mkdir(parents=True, exist_ok=True)
    path = location.root / "environment.toml"
    text = (
        f'schema = 1\nid = "{uuid4().hex}"\nname = "{location.name or "external"}"\n'
        f'target = "{target}"\n'
    )
    if builder is not None:
        text += f"builder = '{builder}'\n"
    path.write_text(text, encoding="utf-8")
    return path


@pytest.mark.skipif(os.name == "nt", reason="POSIX 主目录规则")
@pytest.mark.parametrize("platform", ["unix", "macos"])
@pytest.mark.parametrize("xdg", ["", "relative", "custom"])
def test_posix_platformdirs(tmp_path, monkeypatch, platform, xdg):
    from platformdirs.macos import MacOS
    from platformdirs.unix import Unix

    home = tmp_path / "测试 home"
    custom = tmp_path / "共享路径"
    monkeypatch.setenv("HOME", str(home))
    for key in ("XDG_DATA_HOME", "XDG_CACHE_HOME"):
        monkeypatch.setenv(key, str(custom) if xdg == "custom" else xdg)
    monkeypatch.setattr(dev_environment, "PlatformDirs", Unix if platform == "unix" else MacOS)
    if xdg == "custom":
        data = cache = custom
    elif platform == "unix":
        data, cache = home / ".local/share", home / ".cache"
    else:
        data, cache = home / "Library/Application Support", home / "Library/Caches"
    location = locate()
    assert location.root == data / "ghrah/dev/default"
    assert location.cache_base == cache / "ghrah"
    assert not list(tmp_path.iterdir())


def test_windows_platformdirs(monkeypatch):
    local = PureWindowsPath(r"C:\Users\测试 user\AppData\Local")

    def folder(key):
        assert key == "CSIDL_LOCAL_APPDATA"
        return str(local)

    monkeypatch.setattr(windows, "get_win_folder", folder)
    monkeypatch.setattr(api, "Path", PureWindowsPath)
    monkeypatch.setattr(windows, "os", SimpleNamespace(path=ntpath))
    monkeypatch.setattr(dev_environment, "PlatformDirs", windows.Windows)
    monkeypatch.setattr(dev_environment, "Path", PureWindowsPath)
    result = locate(name="dev2")
    assert result.root == local / "ghrah/dev/dev2"
    assert result.cache_base == local / "ghrah/Cache"
    for directory in ("C:relative", r"\no-drive", r"C:\ok\..\other"):
        with pytest.raises(LayoutError):
            locate(directory=directory)


@pytest.mark.parametrize("name", ["", "A", ".", "a/b", "..", "a" * 33, "nul", "lpt1", "com9"])
def test_invalid_selector(base, name):
    with pytest.raises(LayoutError):
        locate(name=name, bases=base)


def test_missing_and_ambiguous_location(base):
    with pytest.raises(LayoutError):
        locate(name="abc", directory=base.user_data_path, bases=base)
    for directory in ("", "relative", base.user_data_path / "../test"):
        with pytest.raises(LayoutError):
            locate(directory=directory, bases=base)
    with pytest.raises(NotInitializedError, match="default"):
        open_environment(locate(bases=base))
    assert not base.user_data_path.exists()


def test_nonempty_directory_is_not_an_uninitialized_environment(base):
    location = locate(bases=base)
    location.root.mkdir(parents=True)
    (location.root / "other").touch()
    with pytest.raises(LayoutError, match="不能接管"):
        open_environment(location)


def test_operation_rejects_component_checkout(base):
    location = locate(bases=base)
    config(location)
    recipe = base.user_data_path / "ghrah/recipe.toml"
    recipe.parent.mkdir()
    recipe.touch()
    with pytest.raises(LayoutError, match="组件源码"):
        resolve_operation(open_environment(location), "assemble")


def test_layout_reopens_across_worktrees(base, monkeypatch, tmp_path):
    location = locate(bases=base)
    config(location)
    env = open_environment(location)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "environment.toml").write_text("invalid")
    assert env == open_environment(locate(name="default", bases=base))
    assert env == open_environment(locate(directory=env.root, bases=base))
    assert env.mei_root == env.root / "roots/trial"
    assert env.trial.root == env.root / "instances/trial"
    assert env.trial.snapshots == env.trial.data.parent / "snapshots"
    assert env.cache_root == base.user_cache_path / "dev-cache" / env.id.hex
    assert not env.cache_root.exists()
    assert list(env.root.iterdir()) == [env.root / "environment.toml"]
    with pytest.raises(FrozenInstanceError):
        env.name = "other"
    caches = set()
    for name in ("one", "two"):
        other = locate(directory=tmp_path.resolve() / name, bases=base)
        config(other)
        caches.add(open_environment(other).cache_root)
    assert len(caches) == 2 and env.cache_root not in caches


@pytest.mark.parametrize(
    ("change", "error"),
    [
        ("schema = true", "schema"),
        ("schema = 2", "schema"),
        ("id = 'abc'", "id"),
        ("target = 1", "target"),
        ("target = ''", "target"),
        ("name = 'other'", "name"),
        ("builder = '../relative'", "builder"),
        ("builder = false", "builder"),
        ("unknown = 1", "未知"),
        ("broken", "读取配置"),
        ("schema = 1\nschema = 1", "读取配置"),
        ("", "缺少"),
    ],
)
def test_bad_identity(base, change, error):
    location = locate(bases=base)
    path = config(location)
    key = change.partition(" ")[0]
    rest = [line for line in path.read_text().splitlines() if not line.startswith(key)]
    path.write_text("\n".join([*rest, change]))
    with pytest.raises(LayoutError, match=error):
        open_environment(location)


def test_explicit_component_does_not_fall_back(base, tmp_path, monkeypatch):
    location = locate(bases=base)
    config(location, builder=builder_at(tmp_path / "builder"))
    current = tmp_path / "current"
    (current / "ghrah").mkdir(parents=True)
    (current / "ghrah/recipe.toml").touch()
    monkeypatch.chdir(current)
    with pytest.raises(LayoutError, match="--component"):
        resolve_operation(open_environment(location), "derive", component="")


def test_overlapping_roots(base, tmp_path, monkeypatch):
    location = locate(bases=base)
    config(location)
    base.user_cache_path = location.root
    with pytest.raises(LayoutError, match="重叠"):
        open_environment(locate(bases=base))
    for root in (location.root, location.root.parent, location.root / "daily"):
        monkeypatch.setenv("GHRAH_HOME", str(root))
        with pytest.raises(LayoutError, match="重叠"):
            open_environment(location)


@pytest.mark.parametrize("key", ["sources", "mei/sources.json", "instances/trial/data", "home"])
def test_redirected_paths(base, key):
    location = locate(bases=base)
    config(location)
    path = location.root / key
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        path.symlink_to(location.root / "missing", target_is_directory=not key.endswith(".json"))
    except OSError:
        pytest.skip("当前用户不能建立符号链接")
    with pytest.raises(LayoutError, match="链接"):
        open_environment(location)


def test_recheck_identity_and_junction(base, monkeypatch):
    location = locate(bases=base)
    config(location)
    env = open_environment(location)
    (env.cache_root / "uv").mkdir(parents=True)
    with monkeypatch.context() as patch:
        patch.setattr(Path, "is_junction", lambda p: p == env.cache_root / "uv")
        with pytest.raises(LayoutError, match="链接"):
            resolve_operation(env, "assemble")
    config(location)
    with pytest.raises(LayoutError, match="变化"):
        resolve_operation(env, "assemble")


def builder_at(root):
    (root / "scripts").mkdir(parents=True)
    for name in ("create", "derive"):
        (root / f"scripts/repo_{name}.py").touch()
    return root.resolve()


def register(env, child, *, path=None, target=TARGET):
    env.project_source.mkdir(parents=True)
    subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            "-X",
            "utf8",
            "-m",
            "mei",
            "source",
            "add-directory",
            "project",
            str(path or env.project_source),
            "--target",
            target,
            "--json",
        ],
        env=child,
        capture_output=True,
        check=True,
    )


def test_builder_and_component_precedence_with_real_mei(base, monkeypatch, tmp_path):
    location = locate(bases=base)
    stored = builder_at(tmp_path / "A")
    override = builder_at(tmp_path / "B")
    config(location, builder=stored)
    env = open_environment(location)
    parent = dict(os.environ)
    create = resolve_operation(env, "create", builder=override)
    assert create.builder_origin == "argument"
    assert create.args == ("project", "--at", str(env.project_source), "--builder", str(override))
    child = child_env(create, {**parent, "mEi_InDeX": "bad", "UV_OFFLINE": "1", "PNPM_HOME": "old"})
    assert child["MEI_HOME"] == str(env.mei_home)
    assert child["PNPM_HOME"] == str(env.cache_root / "pnpm")
    assert not child.keys() & {"GHRAH_HOME", "MEI_ROOT", "MEI_INDEX", "mEi_InDeX", "UV_OFFLINE"}
    register(env, child)
    assert not (tmp_path / "daily").exists()
    assert dict(os.environ) == parent
    assert (env.mei_home / "sources.json").is_file()
    with pytest.raises(LayoutError, match="已登记"):
        resolve_operation(env, "create")

    component = tmp_path.resolve() / "组件"
    recipe = component / "ghrah/recipe.toml"
    recipe.parent.mkdir(parents=True)
    recipe.touch()
    monkeypatch.chdir(recipe.parent)
    derive = resolve_operation(env, "derive")
    assert derive.builder_origin == "environment.toml" and derive.builder == stored
    assert derive.component_origin == "cwd" and derive.component == component
    nested = component / "nested/ghrah"
    nested.mkdir(parents=True)
    (nested / "recipe.toml").touch()
    monkeypatch.chdir(nested)
    with pytest.raises(LayoutError, match="唯一"):
        resolve_operation(env, "derive")
    op = resolve_operation(env, "derive", component=recipe)
    assert op.component_origin == "argument" and op.component == recipe

    update = resolve_operation(env, "update")
    assert update.args == ("trial", "--from-repo", "project")
    child = child_env(update, parent)
    assert child["GHRAH_HOME"] == str(env.ghrah_home)
    assert child["MEI_HOME"] == str(env.mei_home)
    assert "MEI_INDEX" not in child and "MEI_ROOT" not in child
    assert child["UV_FIND_LINKS"] == env.wheels.as_uri()
    assert child["UV_OFFLINE"] == child["UV_NO_INDEX"] == "1"


@pytest.mark.parametrize("override", ["", "missing", "empty"])
def test_no_fallback_on_bad_argument(base, tmp_path, monkeypatch, override):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "empty").mkdir()
    location = locate(bases=base)
    config(location, builder=builder_at(tmp_path / "builder"))
    env = open_environment(location)
    with pytest.raises(LayoutError, match="builder|发行仓"):
        resolve_operation(env, "create", builder=override)


def test_diagnostics_and_host_check(base, monkeypatch):
    location = locate(bases=base)
    config(location, target="darwin-arm64")
    env = open_environment(location)
    assert resolve_operation(env, "status").args == ("trial",)
    with pytest.raises(LayoutError, match="本机"):
        resolve_operation(env, "update")
    monkeypatch.setattr(dev_operation, "execution_target", lambda: "darwin-arm64")
    with pytest.raises(LayoutError, match="Linux"):
        resolve_operation(env, "update")


def test_trial_boundaries_and_assembly(base, tmp_path):
    location = locate(bases=base)
    config(location)
    env = open_environment(location)
    with pytest.raises(LayoutError, match="--builder"):
        resolve_operation(env, "create")
    operation = resolve_operation(env, "assemble")
    assert operation.args == ("ghrah", "--root", str(env.mei_root))
    env.trial.root.mkdir(parents=True)
    env.trial.distro_toml.write_text(f"[data]\nroot = '{tmp_path}'\n", encoding="utf-8")
    with pytest.raises(LayoutError, match="data.root"):
        resolve_operation(env, "assemble")


def test_missing_or_redirected_registration(base, tmp_path):
    location = locate(bases=base)
    config(location)
    env = open_environment(location)
    with pytest.raises(LayoutError, match="登记"):
        resolve_operation(env, "update")
    register(env, {**os.environ, "MEI_HOME": str(env.mei_home)}, path=tmp_path)
    with pytest.raises(LayoutError, match="登记"):
        resolve_operation(env, "update")


def test_windows_local_source_operations(base, monkeypatch, tmp_path):
    target = "windows-x86_64"
    location = locate(bases=base)
    config(location, target=target)
    env = open_environment(location)
    with pytest.raises(LayoutError, match="本机目标"):
        resolve_operation(env, "install")
    monkeypatch.setattr(dev_operation, "execution_target", lambda: target)
    with pytest.raises(LayoutError, match="登记"):
        resolve_operation(env, "install")
    register(env, {**os.environ, "MEI_HOME": str(env.mei_home)}, target=target)
    op = resolve_operation(env, "install")
    child = child_env(op, os.environ)
    assert child["MEI_HOME"] == str(env.mei_home)
    assert child["GHRAH_HOME"] == str(env.ghrah_home)
    assert child["UV_FIND_LINKS"] == env.wheels.as_uri()
    assert child["UV_NO_INDEX"] == child["UV_OFFLINE"] == "1"
    assert child["UV_PYTHON_DOWNLOADS"] == "never"
    with pytest.raises(LayoutError, match="--builder"):
        resolve_operation(env, "create")
    assert resolve_operation(env, "update").args == ("trial", "--from-repo", "project")
    build = resolve_operation(
        env, "derive", builder=builder_at(tmp_path / "builder"), component=tmp_path / "builder"
    )
    child = child_env(build, {"PNPM_CONFIG_STORE_DIR": "daily", "UV_CACHE_DIR": "daily"})
    assert child["UV_CACHE_DIR"] == str(env.cache_root / "uv")
    assert child["pnpm_config_store_dir"] == str(env.cache_root / "pnpm/store")
    assert child["pnpm_config_cache_dir"] == str(env.cache_root / "pnpm/meta")
    assert "daily" not in child.values()
