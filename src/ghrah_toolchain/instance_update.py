# SPDX-License-Identifier: Apache-2.0
"""从源码仓构建正式发行版并更新已停止的实例。

``ghrah distro update <实例>`` 省略 ``--release`` 时走这里：解析候选提交、
构建发行版交付目录，再按现有安装代语义切换到新代。未指定源码版本时使用
``HEAD``，即当前工作区的提交。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from ghrah_toolchain.distribution_build import build_distribution
from ghrah_toolchain.errors import RuntimeRefError, ToolchainError
from ghrah_toolchain.init_generation import install_release
from ghrah_toolchain.instances import assert_instance_stopped
from ghrah_toolchain.layout import (
    DistroLayout,
    DistroToml,
    ghrah_root,
    resolve_distro_root,
)
from ghrah_toolchain.materialize import read_generation
from ghrah_toolchain.runtime_ref import RefSource, RuntimeRefManager

#: 省略 ``--distribution-manifest`` 时使用的仓内相对路径（ghrah 上游主发行版）。
DEFAULT_MANIFEST = "examples/ghrah/distribution.toml"


def update_from_source(
    name: str,
    *,
    repo: str | None = None,
    ref: str | None = None,
    distribution_manifest: str | None = None,
    out: str | None = None,
    requirements: str | None = None,
    check: bool = False,
    fetch: bool = False,
    cache_dir: str | None = None,
    no_cache: bool = False,
) -> dict:
    """构建候选发行版并更新已停止的实例；``check`` 只比较候选提交。

    返回安装回执（``name``／``generation``／``commit``／``state``／``started``），
    并附带本次使用的 ``repo`` 与构建交付目录 ``out``。
    """
    layout = DistroLayout(resolve_distro_root(name))
    config = DistroToml.load(layout.root)
    manifest = _manifest_ref(distribution_manifest)
    repo_path = _resolve_repo(layout, config, repo, manifest)
    source = _parse_ref(ref)
    commit = RuntimeRefManager()._resolve_candidate(  # noqa: SLF001
        source, fetch=fetch, repo=repo_path
    )
    if check:
        return _check(layout, name, commit, repo_path)
    if not layout.current.exists():
        raise ToolchainError(f"[{name}] 尚未安装：请先用 ghrah distro install 安装该实例")
    assert_instance_stopped(layout.root)
    manifest = _manifest(repo_path, distribution_manifest)
    out_dir = _out_dir(name, commit, out)
    cache = (
        None
        if no_cache
        else Path(cache_dir).expanduser()
        if cache_dir
        else ghrah_root() / ".cache" / "component-build-v1"
    )
    print(f"[{name}] 正在构建 {commit[:7]}（{manifest}）…", file=sys.stderr)
    build_distribution(repo_path, commit, manifest, out_dir, cache_dir=cache)
    result = install_release(
        layout,
        out_dir,
        update=True,
        requirements=Path(requirements).expanduser() if requirements else None,
    )
    _record_repo(layout, config, repo_path)
    return {**result, "repo": str(repo_path), "out": str(out_dir)}


def _parse_ref(raw: str | None) -> RefSource:
    """解析源码版本：省略时为 ``HEAD``；``latest`` 与 ``kind:value`` 沿用原语义。"""
    text = (raw or "").strip()
    if not text:
        return RefSource(kind="commit", value="HEAD")
    if text == "latest" or ":" in text:
        return RefSource.parse(text)
    # 裸分支名／标签名／提交编号都交给 rev-parse --verify <x>^{commit} 归一化。
    return RefSource(kind="commit", value=text)


def _manifest_ref(explicit: str | None) -> str:
    """``--distribution-manifest`` 省略时使用的仓内相对路径。"""
    return explicit or DEFAULT_MANIFEST


def _resolve_repo(
    layout: DistroLayout, config: DistroToml, explicit: str | None, manifest: str
) -> Path:
    """按 参数／环境／实例声明 → 当前目录 → 当前目录下候选仓 解析源码仓。"""
    declared = (
        explicit or os.environ.get("GHRAH_MONOREPO_ROOT") or config.repo_path or config.repo_url
    )
    if declared:
        manager = RuntimeRefManager(repo=explicit) if explicit else RuntimeRefManager()
        try:
            repo = manager._resolve_repo(layout.root, config)  # noqa: SLF001
        except RuntimeRefError as exc:
            raise ToolchainError(str(exc)) from exc
        return _require_repo(repo)
    cwd = Path.cwd()
    if _is_git(cwd):
        return cwd
    candidates = _discover(cwd, manifest)
    if len(candidates) == 1:
        return candidates[0]
    if candidates:
        listed = "、".join(str(item) for item in candidates)
        raise ToolchainError(f"发现多个候选源码仓：{listed}；请用 --repo 指定一个")
    raise ToolchainError(
        "未指定源码仓：已检查 --repo、环境变量 GHRAH_MONOREPO_ROOT 和实例 distro.toml 的 "
        "distro.repo.path，当前目录也不是 Git 仓。请用 --repo 指定源码仓"
    )


def _require_repo(path: Path) -> Path:
    repo = Path(path).expanduser()
    if not _is_git(repo):
        raise ToolchainError(f"源码仓库路径不是 Git 仓: {repo}")
    return repo


def _is_git(path: Path) -> bool:
    return (path / ".git").exists() or (path / "HEAD").is_file()


def _discover(cwd: Path, manifest: str) -> list[Path]:
    """在当前目录的一级子目录中寻找含该清单的 Git 仓（工作区根目录场景）。"""
    if Path(manifest).is_absolute():
        return []
    found: list[Path] = []
    try:
        children = sorted(cwd.iterdir())
    except OSError:
        return found
    for child in children:
        if child.is_dir() and _is_git(child) and (child / manifest).is_file():
            found.append(child)
    return found


def _record_repo(layout: DistroLayout, config: DistroToml, repo: Path) -> None:
    """未声明来源时把本次使用的本地仓写回 distro.toml，后续更新不再需要参数。"""
    if config.repo_path or config.repo_url:
        return
    from ghrah_toolchain.toml_io import edit_toml

    try:
        edit_toml(layout.root / "distro.toml", {"distro.repo.path": str(repo)}, backup=True)
    except (OSError, ValueError, ToolchainError) as exc:
        print(f"[警告] 记录源码仓到 distro.toml 失败: {exc}", file=sys.stderr)


def _manifest(repo: Path, explicit: str | None) -> str:
    """校验仓内相对清单路径，返回给 ``build_distribution`` 的相对串。"""
    value = explicit or DEFAULT_MANIFEST
    path = Path(value).expanduser()
    if path.is_absolute() or value.startswith(("../", "..\\")):
        raise ToolchainError("--distribution-manifest 需为所选提交中相对仓根的路径")
    if not (repo / path).is_file():
        raise ToolchainError(
            f"发行版清单不存在: {repo / path}（用 --distribution-manifest 指定仓内相对路径）"
        )
    return value


def _out_dir(name: str, commit: str, explicit: str | None) -> Path:
    """构建交付目录：显式 ``--out`` 优先，否则落在安装域缓存下按提交分目录。"""
    if explicit:
        return Path(explicit).expanduser()
    return ghrah_root() / ".cache" / "update-build-v1" / name / commit[:7]


def _check(layout: DistroLayout, name: str, commit: str, repo: Path) -> dict:
    """只比较候选提交与当前安装代的源码提交，不构建、不切换。"""
    try:
        current = layout.current.resolve()
    except OSError as exc:
        raise ToolchainError(f"[{name}] 尚未安装：请先用 ghrah distro install 安装该实例") from exc
    info = read_generation(current)
    installed = info.base_commit if info is not None else None
    return {
        "name": name,
        "current": current.name,
        "candidate": f"commit:{commit}",
        "commit": commit,
        "repo": str(repo),
        "update_available": installed != commit,
    }
