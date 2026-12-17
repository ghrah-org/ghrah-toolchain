# SPDX-FileCopyrightText: 2026 chenxya <chenxya@ghrah.org>
#
# # SPDX-License-Identifier: Apache-2.0

"""源码引用解析、安装代边界和跨平台锁。"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from ghrah_toolchain.errors import RuntimeRefError
from ghrah_toolchain.layout import DistroToml
from ghrah_toolchain.runtime_ref import (
    RefSource,
    RuntimeRefManager,
)


def _git(repo: Path, *args: str, env: dict | None = None) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
        env=env,
    )
    return proc.stdout.strip()


def _commit(repo: Path, name: str, date: str) -> str:
    (repo / name).write_text(name, encoding="utf-8")
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@t",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@t",
        "GIT_AUTHOR_DATE": date,
        "GIT_COMMITTER_DATE": date,
    }
    _git(repo, "add", name, env=env)
    _git(repo, "commit", "-q", "-m", name, env=env)
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    r = tmp_path / "monorepo"
    r.mkdir()
    _git(r, "init", "-q")
    _git(r, "config", "user.name", "t")
    _git(r, "config", "user.email", "t@t")
    _commit(r, "a", "2026-09-01T10:00:00 +0000")
    return r


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, repo: Path) -> Path:
    h = tmp_path / "ghrah-home"
    monkeypatch.setenv("GHRAH_HOME", str(h))
    distro_root = h / "generic"
    distro_root.mkdir(parents=True)
    (distro_root / "distro.toml").write_text(
        f"""
[distro]

[distro.repo]
path = "{repo}"
""",
        encoding="utf-8",
    )
    return h


def _mgr(home: Path, repo: Path) -> RuntimeRefManager:
    return RuntimeRefManager(root=home, repo=repo)


# ── RefSource ───────────────────────────────────────────────


def test_refsource_parse_and_render() -> None:
    assert RefSource.parse(None) == RefSource(kind="latest", value=None)
    assert RefSource.parse("latest").render() == "latest"
    assert RefSource.parse("branch:main") == RefSource(kind="branch", value="main")
    assert RefSource.parse("branch:main").render() == "branch:main"
    assert RefSource.parse("commit:abc123").render() == "commit:abc123"


def test_refsource_parse_rejects_invalid() -> None:
    for bad in ("", "tag:", "branch:", "commit:", "x:y:z", "latest:x", "branch"):
        with pytest.raises(RuntimeRefError, match="源码版本格式无效"):
            RefSource.parse(bad)


# ── 源解析 ─────────────────────────────────────────


def test_resolve_candidate_latest(repo: Path) -> None:
    mgr = _mgr(Path("/nonexistent-home"), repo)
    assert mgr._resolve_candidate(RefSource.parse("latest"), fetch=False, repo=repo) == _git(
        repo, "rev-parse", "HEAD"
    )


def test_resolve_candidate_latest_picks_newest_ref_tip(repo: Path) -> None:
    old = _git(repo, "rev-parse", "HEAD")
    new = _commit(repo, "b", "2026-09-20T10:00:00 +0000")
    _git(repo, "branch", "old-branch", old)
    mgr = _mgr(Path("/nonexistent-home"), repo)
    assert mgr._resolve_candidate(RefSource.parse("latest"), fetch=False, repo=repo) == new


def test_resolve_candidate_peels_annotated_tag(repo: Path) -> None:
    head = _git(repo, "rev-parse", "HEAD")
    _git(repo, "tag", "-a", "-m", "v1", "v1")
    mgr = _mgr(Path("/nonexistent-home"), repo)
    assert mgr._resolve_candidate(RefSource.parse("latest"), fetch=False, repo=repo) == head


def test_resolve_candidate_branch_and_commit(repo: Path) -> None:
    mgr = _mgr(Path("/nonexistent-home"), repo)
    head = _git(repo, "rev-parse", "HEAD")
    assert mgr._resolve_candidate(RefSource.parse("commit:" + head), fetch=False, repo=repo) == head
    _git(repo, "branch", "dev")
    assert mgr._resolve_candidate(RefSource.parse("branch:dev"), fetch=False, repo=repo) == head


def test_resolve_candidate_missing_ref_raises(repo: Path) -> None:
    mgr = _mgr(Path("/nonexistent-home"), repo)
    with pytest.raises(RuntimeRefError, match="无法找到指定的源码版本"):
        mgr._resolve_candidate(RefSource.parse("branch:nope"), fetch=False, repo=repo)
    with pytest.raises(RuntimeRefError, match="无法找到指定的源码版本"):
        mgr._resolve_candidate(RefSource.parse("commit:" + "0" * 40), fetch=False, repo=repo)


def test_resolve_candidate_fetch_triggers_git_fetch(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mgr = _mgr(Path("/nonexistent-home"), repo)
    calls: list[list[str]] = []

    def fake_run(cmd, cwd=None, env=None, check=True):
        calls.append([str(c) for c in cmd])
        if "for-each-ref" in cmd:
            stdout = _git(repo, "rev-parse", "HEAD")
        elif "rev-parse" in cmd:
            stdout = _git(repo, "rev-parse", "HEAD")
        else:
            stdout = ""
        return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")

    monkeypatch.setattr(mgr, "_run", fake_run)
    mgr._resolve_candidate(RefSource.parse("latest"), fetch=True, repo=repo)
    assert "fetch" in calls[0]
    assert "--all" in calls[0]


def test_repo_priority_cli_env_toml(
    home: Path, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = tmp_path / "other-repo"
    other.mkdir()
    _git(other, "init", "-q")
    distro_root = home / "generic"
    distro_root.mkdir(parents=True, exist_ok=True)
    (distro_root / "distro.toml").write_text(
        f"""
[distro.repo]
path = "{other}"
""",
        encoding="utf-8",
    )
    toml = DistroToml.load(distro_root)
    # 无 CLI 覆盖的管理器：toml / env 优先级
    mgr = RuntimeRefManager(root=home)
    monkeypatch.delenv("GHRAH_MONOREPO_ROOT", raising=False)
    assert mgr._resolve_repo(distro_root, toml) == other
    # env 覆盖 toml
    monkeypatch.setenv("GHRAH_MONOREPO_ROOT", str(tmp_path / "env-repo"))
    (tmp_path / "env-repo").mkdir()
    assert mgr._resolve_repo(distro_root, toml) == tmp_path / "env-repo"
    # --repo（构造器）覆盖 env
    assert _mgr(home, repo)._resolve_repo(distro_root, toml) == repo


def test_resolve_missing_current_raises(home: Path, repo: Path) -> None:
    mgr = _mgr(home, repo)
    with pytest.raises(RuntimeRefError, match="current"):
        mgr.resolve("generic")


def test_resolve_current_escape_rejected(home: Path, repo: Path) -> None:
    (home / "generic" / "versions").mkdir(parents=True)
    outside = home / "outside"
    outside.mkdir()
    (home / "generic" / "current").symlink_to(outside)
    mgr = _mgr(home, repo)
    with pytest.raises(RuntimeRefError, match="generations/ 之外"):
        mgr.resolve("generic")


# ── 切换顺序 ──────────────────────────────────────────
def test_pid_alive_nt_dispatches_to_winproc(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """nt 下 _pid_alive 分派 winproc.pid_alive（三值透传，恒真桩退役）。"""
    from ghrah_toolchain import locks
    from ghrah_toolchain import winproc as winproc_mod

    calls: list[int] = []

    def fake_pid_alive(pid: int):
        calls.append(pid)
        return None  # 探测不可用

    monkeypatch.setattr(locks.os, "name", "nt", raising=False)
    monkeypatch.setattr(winproc_mod, "pid_alive", fake_pid_alive)
    assert locks._pid_alive(4242) is None
    assert calls == [4242]
    # 恒真桩语义已退役：探测不可用不再冒充「存活」
    monkeypatch.setattr(winproc_mod, "pid_alive", lambda pid: False)
    assert locks._pid_alive(4242) is False
    monkeypatch.setattr(winproc_mod, "pid_alive", lambda pid: True)
    assert locks._pid_alive(4242) is True
    # pid<=0 提前返回（不触 winproc）
    calls.clear()
    assert locks._pid_alive(0) is False
    assert locks._pid_alive(-1) is False
    assert calls == []


def test_lock_is_stale_three_valued(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """锁陈旧判定三值适配：None 不判死（时间兜底仍在），False 判死。"""
    import time as time_mod

    from ghrah_toolchain import locks

    lock = home / ".bootloader.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.write_text("4242\n", encoding="utf-8")
    monkeypatch.setattr(locks, "_pid_alive", lambda pid: None)
    # None + 新鲜 → 不陈旧（探测失败不应误回收锁）
    assert locks._lock_is_stale(lock, stale_after=600.0) is False  # None+新鲜
    # None + 超时 → 陈旧（600s 时间兜底）
    old = time_mod.localtime(time_mod.time() - 7200)
    old_ts = time_mod.mktime(old)
    import os as _os

    _os.utime(lock, (old_ts, old_ts))
    assert locks._lock_is_stale(lock, stale_after=600.0) is True
    # False（pid 死）→ 陈旧
    monkeypatch.setattr(locks, "_pid_alive", lambda pid: False)
    _os.utime(lock, (time_mod.time(), time_mod.time()))
    assert locks._lock_is_stale(lock, stale_after=600.0) is True


def test_repoint_nt_dispatches_to_winproc(
    home: Path, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """nt 下 _repoint_link 分派 winproc.repoint_dir_link（段固定 generations）。"""
    from ghrah_toolchain import runtime_ref
    from ghrah_toolchain import winproc as winproc_mod

    distro_root = home / "generic"
    gen_dir = distro_root / "generations" / "2026.09"
    gen_dir.mkdir(parents=True)
    calls: list[tuple[Path, Path]] = []

    def fake_repoint(link: Path, target_abs: Path) -> str:
        calls.append((link, target_abs))
        return "junction"

    monkeypatch.setattr(runtime_ref.os, "name", "nt", raising=False)
    monkeypatch.setattr(winproc_mod, "repoint_dir_link", fake_repoint)
    runtime_ref.repoint_current(distro_root, "2026.09")
    assert calls == [(distro_root / "current", gen_dir.resolve())]
    # last-good 同分派
    runtime_ref.repoint_last_good(distro_root, "2026.09")
    assert calls[-1] == (distro_root / "last-good", gen_dir.resolve())


def test_repoint_nt_maps_winproc_error(
    home: Path, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """winproc 失败 → RuntimeRefError（fail-closed 映射，含策略上下文）。"""
    from ghrah_toolchain import runtime_ref
    from ghrah_toolchain import winproc as winproc_mod
    from ghrah_toolchain.errors import RuntimeRefError, WinProcError

    distro_root = home / "generic"
    (distro_root / "generations" / "2026.09").mkdir(parents=True)
    monkeypatch.setattr(runtime_ref.os, "name", "nt", raising=False)

    def bad_repoint(link: Path, target_abs: Path) -> str:
        raise WinProcError("重指复核不一致")

    monkeypatch.setattr(winproc_mod, "repoint_dir_link", bad_repoint)
    with pytest.raises(RuntimeRefError, match="切换 current 指向的安装版本失败"):
        runtime_ref.repoint_current(distro_root, "2026.09")


def test_repoint_posix_fast_path_unchanged(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """posix 快路径：仍走 tmp symlink + os.replace（零改动回归位）。"""
    from ghrah_toolchain import runtime_ref
    from ghrah_toolchain import winproc as winproc_mod

    distro_root = home / "generic"
    gen = distro_root / "generations" / "2026.09"
    gen.mkdir(parents=True)
    calls: list[tuple[Path, Path]] = []
    monkeypatch.setattr(
        winproc_mod,
        "repoint_dir_link",
        lambda lnk, tgt: calls.append((lnk, tgt)) or "junction",
    )
    runtime_ref.repoint_current(distro_root, "2026.09")
    assert calls == []  # posix 不触 winproc
    link = distro_root / "current"
    assert link.is_symlink()
    assert link.resolve() == gen
    _assert_symlink_form(link, "generations/2026.09")


def _assert_symlink_form(link: Path, expected: str) -> None:
    assert os.readlink(link) == expected
