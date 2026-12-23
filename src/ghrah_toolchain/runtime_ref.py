# SPDX-FileCopyrightText: 2026 chenxya <chenxya@ghrah.org>
#
# SPDX-License-Identifier: Apache-2.0

"""安装代引用、原子切换与源码提交解析。"""

import logging
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

from mei.source import RefSource as RefSource
from mei.source import resolve_commit

from ghrah_toolchain.errors import RuntimeRefError
from ghrah_toolchain.layout import (
    BootToml,
    DistroLayout,
    DistroToml,
    ghrah_root,
    resolve_distro_root,
)
from ghrah_toolchain.materialize import read_generation
from ghrah_toolchain.process import run_command
from ghrah_toolchain.repository import RemoteRepository, RepositorySource, require_git

logger = logging.getLogger(__name__)


def _repoint_link(distro_root: Path, name: str, target: str) -> None:
    """原子建/更新 ``<name>`` 符号链接指向 ``generations/<target>``。

    Windows 走 ``winproc.repoint_dir_link`` 三级回退（symlink+replace →
    删旧建新 → junction）。
    """
    link = distro_root / name
    if os.name == "nt":
        from ghrah_toolchain import winproc
        from ghrah_toolchain.errors import WinProcError

        target_abs = (distro_root / "generations" / target).resolve()
        try:
            strategy = winproc.repoint_dir_link(link, target_abs)
        except WinProcError as e:
            raise RuntimeRefError(f"切换 {name} 指向的安装版本失败: {e}") from e
        if strategy != "symlink-replace":
            logger.info("Windows 版本链接已通过备用方式 %s 更新: %s", strategy, link)
        return
    tmp = distro_root / f"{name}.tmp-{os.getpid()}"
    if tmp.is_symlink() or tmp.exists():
        tmp.unlink()
    tmp.symlink_to(f"generations/{target}")
    os.replace(tmp, link)


def repoint_current(distro_root: Path, ver: str) -> None:
    """原子重指 ``current``：``current.tmp-<pid>`` 相对符号链接 + ``os.replace``。"""
    _repoint_link(distro_root, "current", ver)


def repoint_last_good(distro_root: Path, ver: str) -> None:
    """原子建/更新 ``last-good`` 符号链接。"""
    _repoint_link(distro_root, "last-good", ver)


# ── 数据类型 ─────────────────────────────────────────────────


@dataclass
class BootEntry:
    """当前安装代在引导菜单与快照中的身份。"""

    distro: str
    version: str
    path: Path
    commit: str | None

    @property
    def label(self) -> str:
        return f"{self.distro}/{self.version}"


class RuntimeRefManager:
    """只读解析当前安装代和源码仓引用。"""

    def __init__(self, *, root: Path | None = None, repo: str | Path | None = None) -> None:
        self._root = root or ghrah_root()
        self._repo = repo

    def resolve(self, distro: str | None = None) -> BootEntry:
        """解析当前引导项：``current`` 指向（distro 取参数或 boot.toml default）。"""
        boot = BootToml.load(self._root)
        d = distro or (boot.default.split("/", 1)[0] if boot.default else "")
        if not d:
            raise RuntimeRefError("未指定发行版：提供 --distro 或在 boot.toml 设置 default")
        entry = self._current_entry(d)
        if entry is None:
            raise RuntimeRefError(
                f"current 未指向任何版本: {self._root / d / 'current'}（先完成 install）"
            )
        return entry

    def _resolve_repo(self, distro_root: Path, distro_toml: DistroToml) -> Path:
        """只读解析；远程仓只使用已有缓存，状态和 --check 不隐式联网。"""
        source = self._repo_source(distro_toml)
        if source.remote:
            return RemoteRepository(self._root, source).cached()
        return Path(source.location)

    def _repo_source(self, distro_toml: DistroToml) -> RepositorySource:
        """显式参数 > 环境 > 实例声明，远程 URL 不混入 path 字段。"""
        if self._repo is not None:
            return RepositorySource.parse(self._repo)
        env = os.environ.get("GHRAH_MONOREPO_ROOT")
        if env:
            return RepositorySource.parse(env)
        if distro_toml.repo_url:
            source = RepositorySource.parse(distro_toml.repo_url)
            if not source.remote:
                raise RuntimeRefError("distro.repo.url 必须是 Git URL")
            return source
        if distro_toml.repo_path:
            return RepositorySource.parse(distro_toml.repo_path)
        raise RuntimeRefError(
            "未指定运行时仓：提供 --repo、设置 env GHRAH_MONOREPO_ROOT 或设置 distro.repo.path/url"
        )

    def _resolve_candidate(self, source: RefSource, *, fetch: bool, repo: Path) -> str:
        """解析候选 commit 并经 ``rev-parse --verify <x>^{commit}`` 归一化（peel 注解标签）。"""
        if fetch:
            require_git()
            cp = self._run(["git", "-C", str(repo), "fetch", "--all"], check=False)
            if cp.returncode != 0:
                raise RuntimeRefError(f"git fetch 失败，未切换版本: {cp.stderr.strip()}")
        return resolve_commit(repo, source)

    def _current_entry(self, distro: str) -> BootEntry | None:
        layout = DistroLayout(resolve_distro_root(distro, self._root))
        if not layout.current.exists():
            return None
        tree = layout.current.resolve()
        if not layout.contains_generation(tree):
            raise RuntimeRefError(f"current 指向 generations/ 之外的路径: {tree}")
        info = read_generation(tree)
        if info is None:
            raise RuntimeRefError(f"{distro} 缺少正式安装代信息，请核对工具链版本和安装内容")
        return BootEntry(distro, tree.name, tree, info.base_commit)

    @staticmethod
    def _run(cmd: list[str], *, check: bool = True) -> subprocess.CompletedProcess[str]:
        return run_command(cmd, check=check, error=RuntimeRefError)
