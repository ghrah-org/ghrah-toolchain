# SPDX-License-Identifier: Apache-2.0
"""远程来源使用真实 file Git 传输，不依赖公网；构建边界另有真实集成验证。"""

from __future__ import annotations

import json
import shutil
import subprocess

import pytest
import test_install_packages as support

from ghrah_toolchain.cli import main
from ghrah_toolchain.errors import RuntimeRefError
from ghrah_toolchain.repository import RemoteRepository, RepositorySource
from ghrah_toolchain.runtime_ref import RefSource, RuntimeRefManager

home = support.home
repo = support.repo
fake_build = support.fake_build


@pytest.fixture
def remote(repo, tmp_path):
    bare = tmp_path / "remote.git"
    support._git(repo, "branch", "-M", "main")
    subprocess.run(
        ["git", "clone", "--bare", str(repo), str(bare)], check=True, capture_output=True
    )
    return bare


@pytest.mark.parametrize(
    "value",
    [
        "https://github.com/ghrah-org/ghrah-monorepo.git",
        "ssh://git@example.org:2222/org/runtime.git",
        "git@example.org:org/runtime.git",
        "file:///tmp/remote.git",
    ],
)
def test_remote_source_keeps_url(value):
    source = RepositorySource.parse(value)
    assert source.remote and source.location == value


@pytest.mark.parametrize(
    "value",
    [
        "https://user:secret@example.org/repo.git",
        "https://token@example.org/repo.git",
        "https://example.org/repo.git?token=secret",
        "ext://command",
        "https://example.org",
        "ssh://user:secret@example.org/repo.git",
        "file://example.org/repo",
        "-option",
    ],
)
def test_invalid_remote_source_does_not_echo_credentials(value):
    with pytest.raises(RuntimeRefError) as exc:
        RepositorySource.parse(value)
    assert "secret" not in str(exc.value) and "token@" not in str(exc.value)


def test_remote_source_refreshes_explicitly_for_development(home, repo, remote):
    mirror = RemoteRepository(home, RepositorySource.parse(remote.as_uri()))
    with mirror.prepare(refresh=False, allow_clone=True) as path:
        head_before = support._git(path, "rev-parse", "refs/heads/main")
    candidate = support._commit(repo, "b", "2026-10-01T10:00:00 +0000")
    support._git(repo, "push", str(remote), "main")
    assert support._git(mirror.cached(), "rev-parse", "refs/heads/main") == head_before
    with mirror.prepare(refresh=True, allow_clone=False) as path:
        assert support._git(path, "rev-parse", "refs/heads/main") == candidate
    shutil.rmtree(remote)
    assert support._git(mirror.cached(), "rev-parse", "refs/heads/main") == candidate
    with pytest.raises(RuntimeRefError):
        with mirror.prepare(refresh=True, allow_clone=False):
            pytest.fail("远端丢失后不能同步")
    assert support._git(mirror.cached(), "rev-parse", "refs/heads/main") == candidate


def test_remote_latest_uses_default_branch_and_tags_are_unambiguous(home, repo, remote):
    first = support._git(repo, "rev-parse", "HEAD")
    support._git(repo, "checkout", "-b", "experiment")
    newest = support._commit(repo, "future", "2026-10-20T10:00:00 +0000")
    support._git(repo, "-c", "tag.gpgSign=false", "tag", "-a", "main", newest, "-m", "release")
    support._git(repo, "push", str(remote), "experiment", "refs/tags/main")
    mirror = RemoteRepository(home, RepositorySource.parse(remote.as_uri()))
    manager = RuntimeRefManager(root=home)
    with mirror.prepare(refresh=False, allow_clone=True) as path:
        assert (
            manager._resolve_candidate(RefSource.parse("latest"), fetch=False, repo=path) == first
        )
        assert (
            manager._resolve_candidate(RefSource.parse("branch:main"), fetch=False, repo=path)
            == first
        )
        assert (
            manager._resolve_candidate(RefSource.parse("tag:main"), fetch=False, repo=path)
            == newest
        )
    # 远端默认分支改变后，refresh 同时更新 HEAD，不保留旧默认分支。
    support._git(remote, "symbolic-ref", "HEAD", "refs/heads/experiment")
    with mirror.prepare(refresh=True, allow_clone=False) as path:
        assert (
            manager._resolve_candidate(RefSource.parse("latest"), fetch=False, repo=path) == newest
        )


def test_failed_clone_leaves_no_cache_or_install_config(home, tmp_path):
    url = (tmp_path / "missing.git").as_uri()
    mirror = RemoteRepository(home, RepositorySource.parse(url))
    with pytest.raises(RuntimeRefError):
        with mirror.prepare(refresh=False, allow_clone=True):
            pytest.fail("不能克隆不存在的仓")
    assert not mirror.path.exists() and not list(mirror.root.glob(".clone-*"))
    assert not (home / "demo" / "distro.toml").exists()
    assert not (home / "boot.toml").exists()


def test_git_missing_fails_before_remote_cache_writes(home, remote, monkeypatch):
    monkeypatch.setattr("ghrah_toolchain.repository.shutil.which", lambda _: None)
    mirror = RemoteRepository(home, RepositorySource.parse(remote.as_uri()))
    with pytest.raises(RuntimeRefError, match="需要 Git"):
        with mirror.prepare(refresh=False, allow_clone=True):
            pytest.fail("无 Git 时不能构建 Git 缓存")
    assert not mirror.path.exists()


def test_cache_origin_mismatch_is_not_reused(home, remote):
    mirror = RemoteRepository(home, RepositorySource.parse(remote.as_uri()))
    with mirror.prepare(refresh=False, allow_clone=True):
        pass
    support._git(mirror.path, "remote", "set-url", "origin", "https://example.org/other.git")
    with pytest.raises(RuntimeRefError, match="来源不匹配"):
        mirror.cached()


def test_installed_status_does_not_need_git(home, monkeypatch, capsys):
    from formal_generation_fixture import generation

    from ghrah_toolchain.runtime_ref import repoint_current

    root = home / "demo"
    generation(root / "generations" / "first")
    repoint_current(root, "first")
    monkeypatch.setattr("ghrah_toolchain.repository.shutil.which", lambda _: None)
    assert main(["status", "demo", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["data"]["installation"]["state"] == "ready"


def test_reading_missing_remote_cache_never_reclones(home, remote):
    mirror = RemoteRepository(home, RepositorySource.parse(remote.as_uri()))
    with mirror.prepare(refresh=False, allow_clone=True):
        pass
    shutil.rmtree(mirror.root)
    with pytest.raises(RuntimeRefError, match="缓存"):
        mirror.cached()
    assert not mirror.root.exists()
    with mirror.prepare(refresh=True, allow_clone=True) as path:
        assert path.is_dir()
