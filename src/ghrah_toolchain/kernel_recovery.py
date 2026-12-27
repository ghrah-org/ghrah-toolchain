# SPDX-License-Identifier: Apache-2.0
"""跨内核的显式停机换代。独立于同实现的未就绪自动回退。"""

import hashlib
import json
import os
import sys
import tempfile
from contextlib import ExitStack
from pathlib import Path

import psutil
from mei.package_runtime import fingerprint

from ghrah_toolchain.errors import ToolchainError
from ghrah_toolchain.layout import DistroLayout
from ghrah_toolchain.materialize import GenerationSpec, generation_fingerprint
from ghrah_toolchain.recovery_data import data_identity, data_lease, inspect_data

# 独立核验过的成对运行计划，按 Python、Rust 排列。绑定全部程序（含原生包）、
# 服务、依赖、配置、数据投影和未知字段。新组合须重新核验两侧读写兼容性。
_PAIRS = {
    "agent-room": (
        "1d8c373cfd9865bb99563bbf06ea9813ff89c0c2d193af36f326b6c3a35ef8b9",
        "a0064a9dc50153bd17718c5df00b33f3c49a96ec338653075b4e6e924503f22b",
    ),
    "core-minimal": (
        "0075a57d886ae89faf9120987aa03e1c61f30a56c9f2325036ec19a6b365e726",
        "5fce0fa755d7813fa1dd43be4b722106d3ba5108fec8cc2bca474b9a7ad94ee9",
    ),
    "ghrah": (
        "1e156346e62c2f2113dfba637063cb4a74917213e9318830b3b02268e3076424",
        "7787272d35fd758087273a0a565d264d71c8b2e009641f8c0f6a246fc16ee4ec",
    ),
    "kernel-only": (
        "fa898331ad1fca7780140cf3250cfcd7c0b7664bf678a34f3e84edfb9eed884d",
        "4a655e437e7741e6e5b149f023afc4a0fc29f04c9446e66c0e0d310a9730a99f",
    ),
    "subject-abilities": (
        "5dd48ce55e1a7c5a891da6607e8a91f60049dbed8ad5c4cc2109f4b37337d5f5",
        "1595f72b090c23f51b39682b241627eefd745fa9e415b3e7c92388748dcc8431",
    ),
    "subject-project": (
        "b2b6a2e08f6900d5c83f8aad306f76bec0ec7f6b4f53ec197d90bbaad420469c",
        "8edacfe2b2c9c6866bed2406d66cfd37b919ac7f31b37ff5aebc3cbe8e4d726f",
    ),
}


def crosses(before: dict, after: dict) -> bool:
    """只有正式版本 4 使用原生内核。"""
    return (before["schema"] == 4) != (after["schema"] == 4)


def _reader(plan: dict) -> str:
    # 来源及装配摘要已逐代校验。授权规则单独校验，不改变存储契约。
    contract = dict(plan)
    contract.pop("source_commit")
    contract.pop("access")
    assembly = contract["assembly"] = dict(plan["assembly"])
    assembly.pop("profile")
    assembly.pop("layout_sha256")
    return fingerprint(contract)


def check_pair(before: dict, after: dict) -> dict:
    """核对精确的读写程序组合，不按包类别豁免任何可执行文件。"""
    profile = before.get("id")
    if (
        {before["schema"], after["schema"]} != {3, 4}
        or profile != after.get("id")
        or profile not in _PAIRS
    ):
        raise ToolchainError("没有该跨内核组合的数据兼容证据")
    readers = [_reader(before), _reader(after)]
    if any(
        digest != _PAIRS[profile][plan["schema"] - 3]
        for digest, plan in zip(readers, (before, after), strict=True)
    ):
        raise ToolchainError("写入程序、依赖或数据路径与已核验组合不符")
    return {"profile": profile, "readers": readers}


def verify_installed(tree: Path) -> dict:
    """对已物化代复算代号与制品身份，避免在验证前执行旧环境里的业务代码。"""
    from zipfile import BadZipFile, ZipFile

    from ghrah_toolchain.init_generation import _plan, _wheels, require_formal_generation

    info = require_formal_generation(tree)
    plan = _plan(tree)
    identity = hashlib.sha256((info.runtime_plan_sha256 + info.pins_sha256).encode()).hexdigest()
    spec = GenerationSpec(
        f"plan-{identity[:20]}", plan["source_commit"], info.pins_sha256, info.runtime_plan_sha256
    )
    if (
        tree.is_symlink()
        or tree.is_junction()
        or tree.name != spec.gen_id()
        or info.base_version != tree.name
        or info.base_commit != spec.base_commit
        or info.fingerprint != generation_fingerprint(spec)
    ):
        raise ToolchainError(f"安装代身份不符: {tree.name}")
    # 即使是复用的目标代，也要对照包内制品检查实际安装的业务模块。
    site = tree / "env/.venv" / ("Lib" if os.name == "nt" else "lib/python3.15") / "site-packages"
    try:
        for wheel in _wheels(tree, plan):
            with ZipFile(wheel) as archive:
                for name in archive.namelist():
                    if name.endswith((".py", ".so", ".pyd", ".dll")):
                        path = site / name
                        if path.resolve() != path or path.read_bytes() != archive.read(name):
                            raise ToolchainError(f"安装代业务模块与制品不符: {name}")
    except (OSError, BadZipFile) as exc:
        raise ToolchainError(f"无法核验安装代业务模块: {exc}") from exc
    return plan


def _stopped(layout: DistroLayout, identity: list) -> None:
    from ghrah_toolchain.instances import _read, assert_instance_stopped

    assert_instance_stopped(layout.root)
    record = _read(layout.root)
    if record:
        if record["state"] not in {"failed", "stopped"}:
            raise ToolchainError("旧会话未确认停止")
        if record.get("data_identity") != identity:
            raise ToolchainError("无法核对原会话数据根，请先用原代在原数据根正常启停")
        details = record.get("init", {})
        pids = [details.get("kernel_pid")]
        pids.extend(service.get("pid") for service in details.get("services", {}).values())
        if any(pid and psutil.pid_exists(pid) for pid in pids):
            raise ToolchainError("旧会话仍有存活进程")
    elif layout.last_good.exists() or any(Path(identity[0]).iterdir()):
        raise ToolchainError("缺少原会话数据根记录")
    # 就绪前中断可能没有服务表，另查实际代内解释器及原生程序。
    prefix = str(layout.generations.resolve()) + os.sep
    for proc in psutil.process_iter(["cmdline", "exe"]):
        argv = proc.info["cmdline"] or [""]
        if argv[0].startswith(prefix) or (proc.info["exe"] or "").startswith(prefix):
            raise ToolchainError(f"安装代仍有运行中的进程: {proc.pid}")


def begin(locks: ExitStack, layout: DistroLayout, data: Path, old: Path, plan: dict) -> dict | None:
    """调用者已持有实例锁，数据根独占至指针发布结束。"""
    from ghrah_toolchain.init_generation import _plan

    previous = _plan(old)
    if not crosses(previous, plan):
        return None
    if not sys.platform.startswith("linux") or not data.is_dir():
        raise ToolchainError("跨内核恢复需要已存在的本地数据根和受支持的平台")
    locks.enter_context(data_lease(data))
    identity = data_identity(data)
    _stopped(layout, identity)
    if {previous["schema"], plan["schema"]} != {3, 4}:
        raise ToolchainError("没有该跨内核组合的数据兼容证据")
    if verify_installed(old) != previous:
        raise ToolchainError("原安装代在复核期间发生变化")
    pair = check_pair(previous, plan)
    databases = inspect_data(data, pair["profile"], initialized=layout.last_good.exists())
    return {**pair, "from": old.name, "data_identity": identity, "databases": databases}


def confirm(layout: DistroLayout, data: Path, target: Path, review: dict) -> None:
    """在重指前复查已物化目标与实际数据，记录首次启动要核对的依据。"""
    old = layout.current.resolve(strict=True)
    identity = data_identity(data)
    _stopped(layout, identity)
    pair = check_pair(verify_installed(old), verify_installed(target))
    if (
        old.name != review["from"]
        or identity != review["data_identity"]
        or pair["readers"] != review["readers"]
        or inspect_data(data, pair["profile"], initialized=layout.last_good.exists())
        != review["databases"]
    ):
        raise ToolchainError("预检期间安装代或数据发生变化，拒绝切换")
    review["to"] = target.name
    path = layout.root / ".kernel-recovery.json"
    with tempfile.NamedTemporaryFile(dir=layout.root, delete_on_close=False) as temp:
        temp.write(json.dumps(review, ensure_ascii=False).encode())
        temp.close()
        os.replace(temp.name, path)


def pending_review(layout: DistroLayout, tree: Path, data: Path) -> dict | None:
    """启动前绑定已核验数据根，不能通过换盘或丢失记录绕开换代复核。"""
    from ghrah_toolchain.init_generation import _plan

    path = layout.root / ".kernel-recovery.json"
    if path.exists():
        try:
            review = json.loads(path.read_bytes())
            if review["to"] == tree.name:
                if not data.is_dir() or data_identity(data) != review["data_identity"]:
                    raise ToolchainError("待启动的数据根已变化")
                return review
        except (ValueError, KeyError, TypeError) as exc:
            raise ToolchainError("跨内核切换记录损坏，拒绝启动") from exc
    if layout.last_good.exists() and layout.last_good.resolve() != tree:
        if crosses(_plan(layout.last_good.resolve()), _plan(tree)):
            raise ToolchainError("缺少对应安装代的跨内核切换记录")
    return None


def check_launch(layout: DistroLayout, tree: Path, data: Path) -> None:
    """换代和显式启动是两次命令，取得独占锁后再次核验安装代与数据。"""
    review = pending_review(layout, tree, data)
    if review is None:
        return
    plan = verify_installed(tree)
    try:
        if plan["id"] != review["profile"] or _reader(plan) != review["readers"][1]:
            raise ToolchainError("待启动的安装代已变化")
        databases = inspect_data(data, plan["id"], initialized=layout.last_good.exists())
        if review["databases"] != databases:
            raise ToolchainError("待启动的数据库与换代记录不符")
    except (KeyError, IndexError, TypeError) as exc:
        raise ToolchainError("跨内核切换记录损坏，拒绝启动") from exc
