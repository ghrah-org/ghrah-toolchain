# SPDX-License-Identifier: Apache-2.0
"""从可信本地归档接管已有桌面。包事务、数据快照和运行指针分步完成。"""

import json
import sys
import tempfile
import time
from pathlib import Path

from mei.package_allocation import encode_record
from mei.package_contract import digest

from ghrah_toolchain import instances, kernel_recovery, snapshot
from ghrah_toolchain import update_journal as journal
from ghrah_toolchain.build import _sha256_file
from ghrah_toolchain.errors import ToolchainError
from ghrah_toolchain.init_generation import (
    _data_root,
    _init_module,
    _plan,
    _preflight,
    _prepare,
    generation_spec,
)
from ghrah_toolchain.layout import (
    BootToml,
    DistroLayout,
    DistroToml,
    resolve_data_root,
    resolve_distro_root,
    snapshots_dir,
)
from ghrah_toolchain.locks import acquire_distro_lock
from ghrah_toolchain.package_replay import check_windows_paths, recheck, replay
from ghrah_toolchain.recovery_data import data_identity, data_lease, inspect_data
from ghrah_toolchain.release_output import PINS, PLAN
from ghrah_toolchain.rolling import check_package_rollback
from ghrah_toolchain.runtime_ref import (
    BootEntry,
    RuntimeRefManager,
    repoint_current,
    repoint_last_good,
)


def _current(layout):
    return RuntimeRefManager(root=layout.root.parent).resolve(layout.root.name)


def _configuration(layout):
    if not layout.distro_toml.is_file() or layout.distro_toml.is_symlink():
        raise ToolchainError("缺少原实例配置或配置为链接")
    config = DistroToml.load(layout.root)
    if config.name and config.name != layout.root.name:
        raise ToolchainError("配置与实例名称不符")
    data = _data_root(layout, config)
    path = resolve_data_root(layout, config)
    reserved = layout.root / ".local-updates"
    if (
        not data.is_dir()
        or path.is_symlink()
        or path.is_junction()
        or data.is_relative_to(reserved)
        or reserved.is_relative_to(data)
    ):
        raise ToolchainError("原实例数据目录不存在、为链接或与更新目录重叠")
    base = snapshots_dir(layout, config)
    if base.resolve() != base or base.parent.resolve() != base.parent:
        raise ToolchainError("快照目录不能通过链接重定向")
    binding = {
        "config_sha256": _sha256_file(layout.distro_toml),
        "data_identity": data_identity(data),
        "snapshot_keep": config.snapshot_keep,
        "snapshots": str(base),
    }
    session = instances._read(layout.root)
    if session and session.get("data_identity") not in (None, binding["data_identity"]):
        raise ToolchainError("原会话与当前数据根不一致")
    return config, data, binding


def _bound(layout, doc):
    config, data, binding = _configuration(layout)
    if binding != doc["configuration"]:
        raise ToolchainError("实例配置、快照策略或数据根在更新期间发生变化")
    return config, data


def _verified(layout, entry):
    tree = layout.generations / entry["generation"]
    plan = kernel_recovery.verify_installed(tree)
    if (
        _sha256_file(tree / PLAN) != entry["runtime_plan_sha256"]
        or _sha256_file(tree / PINS) != entry["requirements_sha256"]
        or plan["assembly"]["profile"] != entry["profile"]
    ):
        raise ToolchainError("安装代与本地更新回执不符")
    return plan


def _space(root):
    return sum(p.stat().st_size for p in root.rglob("*") if not p.is_symlink() and p.is_file())


def _stage(layout, raw, indexes, work, operation, transition=None):
    old = _current(layout)
    _, data, binding = _configuration(layout)
    result = replay(old.path, raw, indexes, work, transition=transition)
    if _current(layout) != old or _configuration(layout)[2] != binding:
        raise ToolchainError("重放期间实例已改变，请重新预览")
    recovery = "no-change"
    if result["changes"]:
        if sys.platform == "win32":
            check_windows_paths(
                layout.generations / result["candidate"]["generation"], work / "candidate/release"
            )
        try:
            check_package_rollback(_plan(work / "candidate/release"), _plan(old.path))
            recovery = "verify-data"
        except ToolchainError:
            recovery = "manual-after-start"
    return {
        "rollback": recovery,
        "schema": 1,
        "name": layout.root.name,
        "operation": operation,
        "state": "preview",
        **result,
        "configuration": binding,
        "requires_stop": bool(result["changes"]),
        "space_bytes": {
            "staged": _space(work),
            "data_copy": _space(data),
            "previous_generation": _space(old.path),
        },
        "previous_good": layout.last_good.resolve().name if layout.last_good.exists() else None,
    }


def _active(layout, operation):
    doc = journal.load(layout)
    if doc and doc["operation"] == operation:
        return doc
    return journal.load(layout, operation)


def _prepare_update(layout, raw, indexes, operation, transition=None):
    dest = journal.directory(layout, operation)
    doc = _active(layout, operation)
    if doc:
        if doc.get("transition") != transition:
            raise ToolchainError("操作号已绑定另一组软件源或回归方式")
        if digest(raw) != doc["candidate"]["runtime_plan_sha256"]:
            raise ToolchainError("操作号已绑定另一份发行计划")
        if doc["state"] != "before-stop":
            return doc
        recheck(dest, doc, indexes)
    else:
        journal.require_idle(layout)
        dest.parent.mkdir(exist_ok=True)
        if dest.exists():
            # 暂存目录发布和首次写入回执之间中断。尚未创建安装代或切换指针。
            intent = dest / "intent.json"
            if not intent.is_file() or intent.is_symlink():
                raise ToolchainError("操作目录缺少可核对的初始计划")
            doc = json.loads(intent.read_bytes())
            if (
                doc["name"] != layout.root.name
                or doc["operation"] != operation
                or doc.get("transition") != transition
                or doc["state"] != "preview"
                or "history" in doc
                or doc["candidate"]["runtime_plan_sha256"] != digest(raw)
                or doc["baseline"]["generation"] != _current(layout).version
            ):
                raise ToolchainError("初始计划与当前实例或请求不符")
            _bound(layout, doc)
            recheck(dest, doc, indexes)
        else:
            with tempfile.TemporaryDirectory(dir=dest.parent) as temp:
                stage = Path(temp) / "stage"
                stage.mkdir()
                doc = _stage(layout, raw, indexes, stage, operation, transition)
                (stage / "intent.json").write_bytes(encode_record(doc))
                stage.rename(dest)
        doc = journal.record(layout, doc, "before-stop" if doc["changes"] else "unchanged")
        if not doc["changes"]:
            return doc
    # 不在用户仍编辑文档时关闭窗口，宿主在确认停机后以原操作号继续。
    if instances.instance_status(layout.root.name)["state"] in ("starting", "running", "stopping"):
        return doc
    return _switch(layout, doc, dest / "candidate/release")


def _switch(layout, doc, release):
    config, data = _bound(layout, doc)
    old = _current(layout)
    if old.version != doc["baseline"]["generation"]:
        raise ToolchainError("停机期间活动代已改变")
    instances.assert_instance_stopped(layout.root)
    new = doc["candidate"]
    plan = _plan(release)
    spec = generation_spec(plan, new["runtime_plan_sha256"], new["requirements_sha256"])
    if (
        _sha256_file(release / PLAN) != spec.runtime_plan_sha256
        or _sha256_file(release / PINS) != spec.pins_sha256
        or spec.gen_id() != new["generation"]
    ):
        raise ToolchainError("候选材料在停机前发生变化")
    with data_lease(data):
        _verified(layout, doc["baseline"])
        if (layout.generations / spec.gen_id()).exists():
            _verified(layout, new)
        target = _prepare(
            layout, release, spec, (release / PINS).read_bytes(), config, offline=True
        )
        _verified(layout, new)
        entry = BootEntry(layout.root.name, target.name, target, None)
        saved = snapshot.take(
            layout,
            config,
            old_entry=BootEntry(old.distro, old.version, old.path, None),
            new_entry=entry,
            source=f"package:{new['profile']['sha256']}",
            gate="local-update",
        )
        if saved is None:
            raise ToolchainError("未生成停机快照，拒绝切换")
        _bound(layout, doc)
        if _current(layout) != old:
            raise ToolchainError("切换前活动代发生变化")
        doc = journal.record(layout, doc, "before-switch", snapshot=str(saved))
        repoint_current(layout.root, target.name)
        return journal.record(layout, doc, "switched")


def before_start(layout, tree, *, explicit=False):
    """在写会话和创建进程之前记录首次可能写入数据的时刻。"""
    doc = journal.pending(layout)
    if not doc:
        return
    _bound(layout, doc)
    if (
        doc["state"] in ("before-stop", "before-switch")
        and tree.name == doc["baseline"]["generation"]
    ):
        _verified(layout, doc["baseline"])
        return
    if doc["state"] == "manual" and explicit and tree.name == doc["candidate"]["generation"]:
        _verified(layout, doc["candidate"])
        journal.record(layout, doc, "validating")
        return
    restoring = doc["state"] == "restoring"
    entry = doc["baseline" if restoring else "candidate"]
    if (
        doc["state"] not in ("switched", "validating", "restoring")
        or tree.name != entry["generation"]
    ):
        raise ToolchainError("待处理本地更新与启动目标不符，请先核对更新回执")
    _verified(layout, entry)
    if doc["state"] == "switched":
        journal.record(layout, doc, "validating")


def _healthy(layout, entry):
    status = instances.instance_status(layout.root.name, live=True)
    details = status.get("init", {})
    services = details.get("services", {})
    if (
        status["state"] != "running"
        or status["generation"] != entry["generation"]
        or not details.get("live")
        or details.get("service_count") != len(services)
        or services.get("observer", {}).get("phase") != "ready"
        or any(v.get("enabled", True) and v.get("phase") != "ready" for v in services.values())
    ):
        raise ToolchainError("尚未获得目标代 Observer 和启用服务的实时就绪回执")
    return sorted(k for k, v in services.items() if v.get("phase") == "ready")


def _finish(layout, doc, *, restored):
    state = "restoring" if restored else "validating"
    entry = doc["baseline" if restored else "candidate"]
    if doc["state"] != state or _current(layout).version != entry["generation"]:
        raise ToolchainError("当前指针或更新阶段与确认请求不符")
    config, _ = _bound(layout, doc)
    _verified(layout, entry)
    services = _healthy(layout, entry)
    label = f"{layout.root.name}/{entry['generation']}"
    with instances._locked(layout.root.parent):
        boot = BootToml.load(layout.root.parent)
        repoint_last_good(layout.root, entry["generation"])
        boot.last_good = label
        if not boot.default or boot.default.partition("/")[0] == layout.root.name:
            boot.default = label
        boot.save(layout.root.parent)
    result = journal.record(layout, doc, "restored" if restored else "confirmed", services=services)
    try:
        snapshot.roll(layout, config, config.snapshot_keep)
    except OSError as exc:
        # 启动与确认均已成功，清理失败不能被调用方误判为需要回退。
        result["cleanup_warning"] = str(exc)
    return result


def _restore(layout, doc):
    """切换中断先看真实指针。只有启动过候选时才可能需要数据兼容证明。"""
    old, new = doc["baseline"], doc["candidate"]
    current = _current(layout)
    state = doc["state"]
    if current.version == old["generation"] and state in ("before-stop", "before-switch"):
        _verified(layout, old)
        return journal.record(layout, doc, "cancelled")
    if state == "restoring" and current.version == old["generation"]:
        return doc
    if current.version != new["generation"] or state not in (
        "before-switch",
        "switched",
        "validating",
        "restoring",
        "manual",
    ):
        raise ToolchainError("当前指针与回执不符，拒绝覆盖其他操作的选择")
    config, data = _bound(layout, doc)
    instances.assert_instance_stopped(layout.root)
    with data_lease(data):
        previous = _verified(layout, old)
        if "validating" in doc["history"]:
            try:
                candidate = _verified(layout, new)
                check_package_rollback(candidate, previous)
                inspect_data(data, previous["id"], initialized=True)
            except ToolchainError as exc:
                journal.record(layout, doc, "manual", reason=str(exc))
                raise ToolchainError(
                    f"无法证明旧代可读取当前数据，保留两代、数据和快照: {exc}"
                ) from exc
        _preflight(layout.generations / old["generation"], layout, config, _init_module(previous))
        _bound(layout, doc)
        doc = journal.record(layout, doc, "restoring")
        repoint_current(layout.root, old["generation"])
    return doc


def _restart_previous(layout, doc):
    # 启停和监督进程也使用实例锁，等待实时回执期间须放开该锁。
    name = layout.root.name
    instances.start_instance(name, version=doc["baseline"]["generation"])
    deadline = time.monotonic() + 45
    while time.monotonic() < deadline:
        status = instances.instance_status(name, live=True)
        if status["state"] == "running" and status.get("init", {}).get("live"):
            with acquire_distro_lock(layout.root):
                current = journal.load(layout)
                if not current or current["operation"] != doc["operation"]:
                    raise ToolchainError("恢复期间操作号已变化")
                if current["state"] == "restored":
                    return current
                return _finish(layout, current, restored=True)
        if status["state"] in ("failed", "stopped"):
            raise ToolchainError("旧代未成功启动，请保留回执并检查日志")
        time.sleep(0.15)
    raise ToolchainError("旧代就绪超时，保留快照并等待再次核验")


def local_update(
    name: str,
    *,
    plan: Path | None = None,
    indexes: list[Path] | None = None,
    baseline_index: Path | None = None,
    return_to_release: bool = False,
    operation: str | None = None,
    confirm: bool = False,
    recover: bool = False,
) -> dict:
    """未提供操作号只做临时重放。只给操作号则查询，不触发停机或安装。"""
    layout = DistroLayout(resolve_distro_root(name).absolute())
    if (
        sys.platform not in {"linux", "win32"}
        or not layout.root.is_dir()
        or layout.root.is_symlink()
        or layout.root.is_junction()
        or layout.generations.is_junction()
        or layout.generations.is_symlink()
    ):
        raise ToolchainError("本地包更新需要 Linux 或 Windows 上已有的普通实例目录")
    if (confirm and recover) or (plan and (confirm or recover)) or (not plan and indexes):
        raise ToolchainError("计划与确认、恢复或查询命令不能混用")
    transition = None
    if baseline_index is not None or return_to_release:
        if not plan or baseline_index is None or not indexes or len(indexes) != 1:
            raise ToolchainError("跨源升级需要分别指定当前代和候选代的目录源")
        if baseline_index.samefile(indexes[0]):
            raise ToolchainError("跨源操作需要两个独立目录源")
        transition = {
            "baseline": str(baseline_index),
            "candidate": str(indexes[0]),
            "return_to_release": return_to_release,
        }
        indexes = [baseline_index, indexes[0]]
    try:
        if operation is None:
            if (layout.root / ".kernel-recovery.json").exists():
                raise ToolchainError("请先处理跨内核切换")
            journal.require_idle(layout)
            if not plan or confirm or recover:
                raise ToolchainError("请提供 --plan 预览或指定 --operation")
            with tempfile.TemporaryDirectory() as temp:
                return _stage(
                    layout, plan.read_bytes(), indexes or [], Path(temp), None, transition
                )
        journal.directory(layout, operation)
        if not plan and not recover and not confirm:
            doc = _active(layout, operation)
            if not doc:
                raise ToolchainError("找不到该操作的更新回执")
            return {**doc, "current": _current(layout).version}
        with acquire_distro_lock(layout.root):
            if (layout.root / ".kernel-recovery.json").exists():
                raise ToolchainError("请先处理跨内核切换")
            if plan:
                return _prepare_update(
                    layout, plan.read_bytes(), indexes or [], operation, transition
                )
            doc = _active(layout, operation)
            if not doc:
                raise ToolchainError("找不到该操作的更新回执")
            if doc["state"] in journal.TERMINAL:
                if (recover and doc["state"] == "confirmed") or (
                    confirm and doc["state"] in ("restored", "cancelled")
                ):
                    raise ToolchainError("该操作已结束，不能反向确认或恢复")
                return doc
            if confirm:
                return _finish(layout, doc, restored=False)
            doc = _restore(layout, doc)
        return _restart_previous(layout, doc) if doc["state"] == "restoring" else doc
    except (KeyError, TypeError, IndexError, AttributeError) as exc:
        raise ToolchainError(f"旧实例或候选材料缺少有效字段: {exc}") from exc
