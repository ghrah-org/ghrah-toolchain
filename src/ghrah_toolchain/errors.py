# SPDX-FileCopyrightText: 2026 chenxya <chenxya@ghrah.org>
#
# # SPDX-License-Identifier: Apache-2.0

"""工具链错误类型。"""

from __future__ import annotations

from mei.errors import BuildError as BuildError
from mei.errors import MeiError as ToolchainError
from mei.errors import SourceError as RuntimeRefError

__all__ = [
    "BuildError",
    "ToolchainError",
    "RuntimeRefError",
    "LayoutError",
    "SnapshotError",
    "MaterializeError",
    "WinProcError",
]


class LayoutError(ToolchainError):
    """~/.ghrah 安装域布局读写错误。"""


class SnapshotError(ToolchainError):
    """数据盘快照拍取/滚动/恢复失败。"""


class MaterializeError(ToolchainError):
    """安装代准备失败（env 装配、清单读写或完整性校验不过）。"""


class WinProcError(ToolchainError):
    """Windows 进程探测/链接原语失败（pid 探测异常、重指复核不一致等）。"""
