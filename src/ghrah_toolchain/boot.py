# SPDX-FileCopyrightText: 2026 chenxya <chenxya@ghrah.org>
#
# # SPDX-License-Identifier: Apache-2.0

"""解析正式发行版的引导目标、移交代内 Init 并记录成功安装代。"""

from __future__ import annotations

import logging
import sys
from asyncio import Event
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from ghrah_toolchain import snapshot
from ghrah_toolchain.errors import ToolchainError
from ghrah_toolchain.layout import (
    BootToml,
    DistroLayout,
    DistroToml,
    ghrah_root,
    list_distros,
    resolve_distro_root,
)

logger = logging.getLogger(__name__)
_LAST_GOOD_REF = "last-good"


@dataclass
class BootTarget:
    """已解析的引导目标（发行版 + 版本树 + 配置视图）。"""

    distro: str
    version: str
    tree: Path
    layout: DistroLayout
    distro_toml: DistroToml

    @property
    def label(self) -> str:
        return f"{self.distro}/{self.version}"


def resolve_boot_target(
    distro_arg: str | None,
    version_arg: str | None,
    *,
    root: Path | None = None,
    ref: str | None = None,
) -> BootTarget:
    """解析引导目标：``--distro`` > boot.toml default；版本取 ``current`` 指向。

    ``ref="last-good"``：目标取 ``last-good`` 符号链接（缺失回退
    ``boot.toml.last_good``），跳过 ``--version`` 一致性校验；其余 ref 值拒绝。
    版本切换（门禁 → 快照 → 重指 ``current``）由 install / runtime update
    承载；boot 只从解析出的目标引导。
    """
    if ref is not None and ref != _LAST_GOOD_REF:
        raise ToolchainError(f"--ref 仅接受 last-good（收到 {ref!r}）")
    base = root or ghrah_root()
    boot = BootToml.load(base)
    distro = distro_arg or (boot.default.split("/", 1)[0] if boot.default else "")
    if not distro and ref == _LAST_GOOD_REF and boot.last_good and "/" in boot.last_good:
        distro = boot.last_good.split("/", 1)[0]
    if not distro:
        raise ToolchainError("未指定发行版：提供 --distro 或在 boot.toml 设置 default")
    distro_root = resolve_distro_root(distro, base)
    if not distro_root.is_dir():
        # 悬空的引导项（boot.toml 指向已删除的目录）与"从未安装"是两种处置：
        # 前者是菜单脏数据，后者要先安装。报出名称来源与候选，避免只留一个发行版名。
        origin = "--distro" if distro_arg else "boot.toml 的 default"
        installed = "、".join(list_distros(base)) or "无"
        raise ToolchainError(
            f"发行版未安装: {distro}（{distro_root} 不存在；该名称来自 {origin}）。"
            f"已安装的实例: {installed}；请用 --distro <实例名> 指定，"
            "或用 ghrah distro default <实例名> 修正默认项"
        )
    layout = DistroLayout(root=distro_root)
    if ref == _LAST_GOOD_REF:
        tree = _resolve_last_good_tree(layout, boot, distro)
        version = tree.name
    else:
        if not layout.current.exists():
            raise ToolchainError(
                f"current 未指向任何版本: {layout.current}（请先安装并选择要使用的版本）"
            )
        tree = layout.current.resolve()
        if not layout.contains_generation(tree):
            raise ToolchainError(f"current 指向 generations/ 之外的路径: {tree}")
        version = tree.name
        if version_arg and version_arg != version:
            raise ToolchainError(
                f"--version {version_arg} 与 current 指向的 {version} 不一致；"
                "请用 ghrah distro install 或 ghrah distro update 切换版本后再启动"
            )
    if boot.default and boot.default != f"{distro}/{version}":
        logger.warning(
            "boot.toml 中的默认启动项 %s 与本次指定版本 %s 不一致，将启动本次指定的版本",
            boot.default,
            version,
        )
    return BootTarget(
        distro=distro,
        version=version,
        tree=tree,
        layout=layout,
        distro_toml=DistroToml.load(layout.root),
    )


def _resolve_last_good_tree(layout: DistroLayout, boot: BootToml, distro: str) -> Path:
    """last-good 目标树：符号链接优先，缺失回退 ``boot.toml.last_good``。

    查段固定 ``generations/``。
    """
    if layout.last_good.is_symlink() or layout.last_good.exists():
        tree = layout.last_good.resolve()
        if not layout.contains_generation(tree):
            raise ToolchainError(f"last-good 指向 generations/ 之外的路径: {tree}")
        return tree
    if boot.last_good and "/" in boot.last_good:
        lg_distro, lg_ver = boot.last_good.split("/", 1)
        if lg_distro == distro:
            tree = (layout.generations / lg_ver).resolve()
            if layout.contains_generation(tree):
                return tree
    raise ToolchainError(
        f"last-good 未设置或不可用: {layout.last_good} / boot.toml last_good={boot.last_good!r}"
    )


async def run_boot(
    target: BootTarget,
    *,
    stop_event: Event | None = None,
    on_ready: Callable[[], None] | None = None,
    on_init_details: Callable[[dict], None] | None = None,
) -> int:
    """校验正式安装代，启动代内 Init 并监督其收尾。"""
    from ghrah_toolchain.init_generation import require_formal_generation, run_init_generation

    info = require_formal_generation(target.tree)
    return await run_init_generation(
        target, info, stop_event=stop_event, on_ready=on_ready, on_details=on_init_details
    )


def restore_boot_snapshot(target: BootTarget, *, yes: bool) -> None:
    """持有实例锁时恢复最近快照，确认之后再写入实例数据。"""
    snaps = snapshot.list_snapshots(target.layout, target.distro_toml)
    if not snaps:
        raise ToolchainError("无快照可恢复（snapshots/ 为空）")
    latest = snaps[-1]
    if not yes:
        if not sys.stdin.isatty():
            raise ToolchainError("非交互环境：--restore-snapshot 需配合 --yes")
        answer = input(
            f"将恢复数据备份 {latest.name}，并将当前安装版本切换到 {target.version}；"
            "备份之后的所有数据改动都将丢失。确认恢复？[y/N] "
        )
        if answer.strip().lower() not in ("y", "yes"):
            raise ToolchainError("已取消快照恢复")
    restored = snapshot.restore(target.layout, target.distro_toml, latest)
    logger.info("数据备份已恢复: %s（备份时的安装版本: %s）", latest.name, restored or "未知")


def _update_last_good(target: BootTarget) -> None:
    """启动健康检查通过后：更新 ``last-good`` 符号链接 + ``boot.toml.last_good``。"""
    from ghrah_toolchain.instances import _locked
    from ghrah_toolchain.runtime_ref import repoint_last_good

    repoint_last_good(target.layout.root, target.version)
    with _locked(target.layout.root.parent):
        boot = BootToml.load(target.layout.root.parent)
        boot.last_good = target.label
        boot.save(target.layout.root.parent)
