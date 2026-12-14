# SPDX-License-Identifier: Apache-2.0
"""更新命令：默认 HEAD 构建、--check 只比较、--release 保留直装路径。"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
import test_install_packages as install_support
from formal_generation_fixture import write_plan

from ghrah_toolchain import instance_update
from ghrah_toolchain.cli import main
from ghrah_toolchain.init_generation import PINS, PLAN
from ghrah_toolchain.layout import DistroToml
from ghrah_toolchain.materialize import FINGERPRINT_NAME, GENERATION_TOML, generation_fingerprint

home = install_support.home
repo = install_support.repo
MANIFEST = Path("examples/ghrah/distribution.toml")


@pytest.fixture
def prepared(monkeypatch):
    """用已有隔离产物夹具替代真实依赖物化，保持安装代语义。"""

    def prepare(layout, source, spec, requirements, config):
        target = layout.generations / spec.gen_id()
        target.mkdir(parents=True, exist_ok=True)
        (target / PLAN).write_bytes((source / PLAN).read_bytes())
        (target / PINS).write_bytes(requirements)
        (target / GENERATION_TOML).write_text(spec.canonical_content())
        (target / FINGERPRINT_NAME).write_text(generation_fingerprint(spec) + "\n")
        return target

    monkeypatch.setattr("ghrah_toolchain.init_generation._prepare", prepare)


def _head(root: Path) -> str:
    result = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=root, check=True, capture_output=True, text=True
    )
    return result.stdout.strip()


def _commit(root: Path, message: str) -> str:
    subprocess.run(["git", "add", "."], cwd=root, check=True, capture_output=True)
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", message],
        cwd=root,
        check=True,
        capture_output=True,
    )
    return _head(root)


def _make_repo(path: Path) -> Path:
    path.mkdir(parents=True)
    subprocess.run(["git", "init", "-q"], cwd=path, check=True, capture_output=True)
    (path / MANIFEST).parent.mkdir(parents=True, exist_ok=True)
    (path / MANIFEST).write_text("id = 'ghrah'\n")
    _commit(path, "init")
    return path


def _install(home: Path, tmp_path: Path, commit: str, capsys=None) -> str:
    release = tmp_path / f"release-{commit[:7]}"
    write_plan(release, commit)
    assert main(["distro", "install", "demo", "--release", str(release), "--json"]) == 0
    data = json.loads(capsys.readouterr().out)["data"] if capsys else None
    return data["generation"] if data else release.name


def _fake_build(monkeypatch, calls, *, commit: str | None = None):
    """把构建替换为写入计划文件，记录 (repo, commit, manifest, out, cache)。"""

    def build(repo_path, ref, manifest, out, *, cache_dir=None):
        calls.append((Path(repo_path), ref, manifest, Path(out), cache_dir))
        out.mkdir(parents=True, exist_ok=True)
        write_plan(out, commit or ref)
        return {}

    monkeypatch.setattr(instance_update, "build_distribution", build)
    return build


def _data(capsys) -> dict:
    return json.loads(capsys.readouterr().out)["data"]


def test_update_builds_head_then_switches_generation(
    home, repo, tmp_path, prepared, monkeypatch, capsys
):
    base = _install(home, tmp_path, "a" * 40, capsys)
    path = repo / MANIFEST
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("id = 'ghrah'\n")
    calls: list[tuple] = []
    _fake_build(monkeypatch, calls)

    head = _head(repo)
    assert main(["distro", "update", "demo", "--repo", str(repo), "--json"]) == 0
    data = _data(capsys)
    assert data["commit"] == head and data["state"] == "installed"
    assert data["generation"] != base
    assert calls[0][0] == repo and calls[0][1] == head
    assert calls[0][2] == "examples/ghrah/distribution.toml"
    assert calls[0][3] == home / ".cache" / "update-build-v1" / "demo" / head[:7]
    assert (home / "demo" / "generations" / data["generation"]).is_dir()


def test_update_resolves_repo_and_ref_and_out_overrides(
    home, repo, tmp_path, prepared, monkeypatch, capsys
):
    path = repo / MANIFEST
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("id = 'ghrah'\n")
    _install(home, tmp_path, "a" * 40, capsys)
    calls: list[tuple] = []
    _fake_build(monkeypatch, calls)

    head = _head(repo)
    monkeypatch.chdir(repo)
    out = tmp_path / "custom-out"
    assert main(["update", "demo", "--out", str(out), "--json"]) == 0
    assert _data(capsys)["commit"] == head
    assert calls[0][0] == repo and calls[0][3] == out


def test_update_check_reports_candidate_without_building(
    home, repo, tmp_path, prepared, monkeypatch, capsys
):
    base = _install(home, tmp_path, "a" * 40, capsys)
    (repo / MANIFEST).parent.mkdir(parents=True, exist_ok=True)
    (repo / MANIFEST).write_text("id = 'ghrah'\n")

    def build(*args, **kwargs):
        pytest.fail("--check 不应触发构建")

    monkeypatch.setattr(instance_update, "build_distribution", build)
    head = _head(repo)
    assert main(["update", "demo", "--repo", str(repo), "--check", "--json"]) == 0
    data = _data(capsys)
    assert data["candidate"] == f"commit:{head}"
    assert data["current"] == base and data["update_available"] is True
    assert (home / "demo" / "current").readlink().name == base


def test_update_requires_installed_instance(home, repo, tmp_path, prepared, monkeypatch, capsys):
    (repo / MANIFEST).parent.mkdir(parents=True, exist_ok=True)
    (repo / MANIFEST).write_text("id = 'ghrah'\n")

    def build(*args, **kwargs):
        pytest.fail("未安装时不应构建")

    monkeypatch.setattr(instance_update, "build_distribution", build)
    assert main(["update", "demo", "--repo", str(repo), "--json"]) == 1
    captured = capsys.readouterr()
    assert "尚未安装" in captured.out + captured.err


def test_update_without_manifest_fails_before_building(
    home, repo, tmp_path, prepared, monkeypatch, capsys
):
    _install(home, tmp_path, "a" * 40, capsys)

    def build(*args, **kwargs):
        pytest.fail("清单缺失时不应构建")

    monkeypatch.setattr(instance_update, "build_distribution", build)
    assert main(["update", "demo", "--repo", str(repo), "--json"]) == 1
    captured = capsys.readouterr()
    assert "发行版清单不存在" in captured.out + captured.err


def test_update_builds_explicit_branch_ref(home, repo, tmp_path, prepared, monkeypatch, capsys):
    (repo / MANIFEST).parent.mkdir(parents=True, exist_ok=True)
    (repo / MANIFEST).write_text("id = 'ghrah'\n")
    _commit(repo, "feature change")
    subprocess.run(["git", "branch", "feature"], cwd=repo, check=True)
    _install(home, tmp_path, "a" * 40, capsys)
    calls: list[tuple] = []
    _fake_build(monkeypatch, calls)

    feature = subprocess.run(
        ["git", "rev-parse", "feature"], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()
    assert main(["update", "demo", "--repo", str(repo), "--ref", "feature", "--json"]) == 0
    assert _data(capsys)["commit"] == feature
    assert calls[0][1] == feature


def test_update_release_flag_still_installs_without_building(
    home, repo, tmp_path, prepared, monkeypatch, capsys
):
    first = _install(home, tmp_path, "a" * 40, capsys)
    second = tmp_path / "second"
    write_plan(second, "b" * 40)

    def build(*args, **kwargs):
        pytest.fail("--release 不应触发构建")

    monkeypatch.setattr(instance_update, "build_distribution", build)
    assert main(["update", "demo", "--release", str(second), "--json"]) == 0
    data = _data(capsys)
    assert data["commit"] == "b" * 40 and data["generation"] != first
    assert main(["update", "demo", "--release", str(second), "--ref", "main"]) == 1
    assert "不能与" in "".join(capsys.readouterr())


def test_update_discovers_repo_beside_workspace_root(home, tmp_path, prepared, monkeypatch, capsys):
    """在工作区根目录执行时，自动使用一级子目录里的源码仓并记住它。"""
    _install(home, tmp_path, "a" * 40, capsys)
    workspace = tmp_path / "workspace"
    monorepo = _make_repo(workspace / "ghrah-monorepo")
    calls: list[tuple] = []
    _fake_build(monkeypatch, calls)
    monkeypatch.chdir(workspace)

    head = _head(monorepo)
    assert main(["update", "demo", "--json"]) == 0
    assert _data(capsys)["commit"] == head
    assert calls[0][0] == monorepo and calls[0][1] == head
    assert DistroToml.load(home / "demo").repo_path == str(monorepo)


def test_update_without_any_repo_reports_actionable_error(
    home, tmp_path, prepared, monkeypatch, capsys
):
    """没有可用源码仓时给出可执行的提示，而不是静默失败。"""
    _install(home, tmp_path, "a" * 40, capsys)
    empty = tmp_path / "empty"
    empty.mkdir()
    monkeypatch.chdir(empty)

    assert main(["update", "demo", "--json"]) == 1
    captured = capsys.readouterr()
    assert "未指定源码仓" in captured.out + captured.err
    assert "--repo" in captured.out + captured.err
