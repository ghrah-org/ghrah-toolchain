# SPDX-License-Identifier: Apache-2.0
"""本地更新回执。读写调用者持有实例锁，未完成的操作独占启动与换代。"""

import json
import ntpath
import os
import re
import tempfile
from pathlib import Path

from mei.package_allocation import encode_record

from ghrah_toolchain.errors import ToolchainError
from ghrah_toolchain.layout import DistroLayout

TERMINAL = {"confirmed", "restored", "cancelled", "unchanged"}


def directory(layout: DistroLayout, operation: str) -> Path:
    if not isinstance(operation, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", operation):
        raise ToolchainError("操作号须为 1–64 位小写字母、数字、短横线或下划线")
    if ntpath.isreserved(operation):
        raise ToolchainError("操作号不能使用 Windows 保留名称")
    parent = layout.root / ".local-updates"
    path = parent / operation
    if any(p.is_symlink() or p.is_junction() for p in (parent, path)):
        raise ToolchainError("本地更新目录不能是链接")
    return path


# 不能允许截断的启动历史把候选伪装成从未接触过数据的安装代。
_NEXT = {
    None: {"before-stop", "unchanged"},
    "before-stop": {"before-switch", "cancelled"},
    "before-switch": {"switched", "cancelled", "restoring"},
    "switched": {"validating", "restoring"},
    "validating": {"confirmed", "manual", "restoring"},
    "manual": {"manual", "validating", "restoring"},
    "restoring": {"restored", "restoring", "manual"},
}


def _validate(doc: dict) -> None:
    if not isinstance(doc["history"], list) or doc["history"][-1] != doc["state"]:
        raise ValueError
    previous = None
    for state in doc["history"]:
        if state not in _NEXT.get(previous, ()):
            raise ValueError
        previous = state
    for side in ("baseline", "candidate"):
        if not re.fullmatch(r"plan-[0-9a-f]{20}", doc[side]["generation"]):
            raise ValueError


def load(layout: DistroLayout, operation: str | None = None) -> dict | None:
    path = (
        directory(layout, operation) / "receipt.json"
        if operation is not None
        else layout.root / ".local-update.json"
    )
    if path.is_symlink() or path.is_junction():
        raise ToolchainError("更新回执不能是链接")
    if not path.exists():
        return None
    try:
        doc = json.loads(path.read_bytes())
        if (
            doc["schema"] != 1
            or doc["name"] != layout.root.name
            or (operation is not None and doc["operation"] != operation)
        ):
            raise ValueError
        directory(layout, doc["operation"])
        _validate(doc)
        if operation is not None and doc["state"] not in TERMINAL:
            raise ValueError
        return doc
    except (KeyError, TypeError, ValueError, IndexError) as exc:
        raise ToolchainError("本地更新回执损坏，停止自动换代") from exc


def pending(layout: DistroLayout) -> dict | None:
    doc = load(layout)
    return doc if doc and doc["state"] not in TERMINAL else None


def _write(path: Path, doc: dict) -> None:
    fd, temp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(encode_record(doc))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
        if os.name == "nt":
            return  # Windows 不提供目录 fsync，文件内容已在替换前刷盘。
        fd = os.open(path.parent, os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        Path(temp).unlink(missing_ok=True)


def record(layout: DistroLayout, doc: dict, state: str, **fields) -> dict:
    """最新回执是唯一恢复依据。开始下一轮前归档已结束的操作。"""
    previous = load(layout)
    if previous and previous["operation"] != doc["operation"]:
        if previous["state"] not in TERMINAL:
            raise ToolchainError("另有未完成的本地更新")
        _write(directory(layout, previous["operation"]) / "receipt.json", previous)
    result = {**doc, **fields, "state": state, "history": [*doc.get("history", []), state]}
    _validate(result)
    _write(layout.root / ".local-update.json", result)
    return result


def require_idle(layout: DistroLayout) -> None:
    if current := pending(layout):
        raise ToolchainError(f"请先确认或恢复本地更新 {current['operation']}")
