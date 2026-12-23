# SPDX-License-Identifier: Apache-2.0
"""经校验地替换发行版目录，并允许安装者读取完整的一份交付。"""

import errno
import json
import logging
from contextlib import ExitStack, contextmanager
from pathlib import Path

from ghrah_toolchain.build import _sha256_file
from ghrah_toolchain.component_build import verify_component_artifacts
from ghrah_toolchain.errors import BuildError
from ghrah_toolchain.locks import acquire_path_lock
from ghrah_toolchain.manifest import ManifestError

logger = logging.getLogger(__name__)
PLAN = "runtime-plan.json"
PINS = "runtime-requirements.txt"
RECEIPT = "build-receipt.json"


def _present(path: Path) -> bool:
    return path.exists() or path.is_symlink() or path.is_junction()


def _previous(out: Path) -> Path:
    return out.with_name(f".{out.name}.ghrah-previous")


def _owned_release(path: Path, distribution_id: str | None = None) -> None:
    """只接管含完整工具链交付记录的目录，保护额外放入的文件。"""
    try:
        if path.is_symlink() or path.is_junction() or not path.is_dir():
            raise ValueError("须为普通目录")
        entries = {item.name: item for item in path.iterdir()}
        if entries.keys() - {PLAN, PINS, RECEIPT, "components"}:
            raise ValueError("含发行版交付之外的文件")
        for name in entries.keys() & {PLAN, PINS, RECEIPT}:
            if not entries[name].is_file() or entries[name].is_symlink():
                raise ValueError(f"{name} 须为普通文件")
        plan = json.loads(entries[PLAN].read_bytes())
        receipt = json.loads(entries[RECEIPT].read_bytes())
        if (
            plan["kind"] != "runtime-plan"
            or plan["schema"] != 2
            or not isinstance(plan["id"], str)
            or receipt["schema"] != 1
            or plan["source_commit"] != receipt["source_commit"]
            or plan["components"].keys() != receipt["components"].keys()
        ):
            raise ValueError("运行描述与构建回执不一致")
        if distribution_id is not None and plan["id"] != distribution_id:
            raise ValueError(f"已有发行版 {plan['id']}，本次构建为 {distribution_id}")
        components = entries["components"]
        if components.is_symlink() or components.is_junction() or not components.is_dir():
            raise ValueError("components 须为普通目录")
        children = {item.name: item for item in components.iterdir()}
        if children.keys() != plan["components"].keys():
            raise ValueError("组件集合与运行描述不一致")
        for name, child in children.items():
            if child.is_symlink() or child.is_junction() or not child.is_dir():
                raise ValueError(f"组件 {name} 须为普通目录")
            component = plan["components"][name]
            manifest_hash = _sha256_file(child / "manifest.json")
            entry = receipt["components"][name]
            if (
                component["manifest"] != f"components/{name}/manifest.json"
                or component["sha256"] != manifest_hash
                or entry["manifest_sha256"] != manifest_hash
            ):
                raise ValueError(f"组件 {name} 的交付记录不一致")
            delivery = verify_component_artifacts(child)
            if (
                delivery["id"] != name
                or ("license" in delivery) != ("license" in entry)
                or delivery.get("license") != entry.get("license")
            ):
                raise ValueError(f"组件 {name} 的标识或许可证与构建回执不一致")
    except (
        OSError,
        KeyError,
        TypeError,
        ValueError,
        AttributeError,
        BuildError,
        ManifestError,
    ) as exc:
        raise BuildError(f"不能替换发行版交付目录 {path}: {exc}") from exc


@contextmanager
def lock_release(out: Path, *, reading: bool = False):
    """锁定同一路径，恢复发布进程中断时尚未替换的旧交付。"""
    if not out.name or out.name == "..":
        raise BuildError(f"无效的发行版交付目录: {out}")
    with ExitStack() as stack:
        if not reading or out.parent.is_dir():
            try:
                stack.enter_context(acquire_path_lock(out.with_name(f".{out.name}.ghrah-lock")))
            except OSError as exc:
                if not reading or exc.errno not in {errno.EACCES, errno.EPERM, errno.EROFS}:
                    raise
        previous = _previous(out)
        if not _present(out) and _present(previous):
            _owned_release(previous)
            previous.rename(out)
        yield


def validate_replacement(out: Path, distribution_id: str) -> None:
    """确认当前输出和可能残留的上一代属于同一发行版。"""
    for path in (out, _previous(out)):
        if _present(path):
            _owned_release(path, distribution_id)


def publish_release(candidate: Path, out: Path) -> None:
    """持有输出锁时发布完整候选。切换失败后将原交付复位。"""
    previous = _previous(out)
    if _present(previous):
        previous.rename(candidate.parent / "older-release")
    if _present(out):
        out.rename(previous)
    try:
        candidate.rename(out)
    except BaseException:
        if not _present(out) and _present(previous):
            previous.rename(out)
        raise
    if _present(previous):
        try:
            previous.rename(candidate.parent / "previous-release")
        except OSError:
            logger.warning("上一版暂留于 %s，将在下次构建时清理", previous)
