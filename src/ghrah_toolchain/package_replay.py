# SPDX-License-Identifier: Apache-2.0
"""按已装运行代和发行端计划复建两份独立的包选择。"""

import json
from pathlib import Path
from zipfile import ZipFile

from mei.application.offline import apply
from mei.entity.selection import release as package_version
from mei.index import Index
from mei.package_allocation import encode_record
from mei.package_contract import digest
from mei.sources import PackageSources, selected_index

from ghrah_toolchain import _service_pin, kernel_recovery, service
from ghrah_toolchain.errors import ToolchainError
from ghrah_toolchain.init_generation import generation_spec
from ghrah_toolchain.package_release import assemble_snapshot
from ghrah_toolchain.release_output import PLAN
from ghrah_toolchain.rolling import check_package_rollback


def _profile(plan):
    assembly = plan["assembly"]
    pin = assembly["profile"]
    if (
        plan["schema"] not in (3, 4)
        or plan["id"] != "ghrah"
        or "observer" not in plan["boot"]
        or not pin
        or pin["id"] != plan["id"]
        or pin["version"] != plan["version"]
        or type(pin["revision"]) is not int
        or pin["revision"] < 1
        or assembly["revision"] != 1
    ):
        raise ToolchainError("需要从空根装配的正式 ghrah 桌面组合")
    return package_version(pin)


def _pins(plan):
    assembly = plan["assembly"]
    items = [assembly["profile"], *assembly["lock"]["members"]]
    pins = {item["id"]: item for item in items}
    if len(pins) != len(items):
        raise ToolchainError("组合中有重复成员")
    return pins


def _check_return(old, new, before, after):
    """只移除有原始正式锁的开发修订，或纠正早期手填的等价高号组合。"""
    if before.keys() != after.keys() or any("development_revision" in p for p in after.values()):
        raise ToolchainError("回归需要相同成员集合的正式组合")
    if "development_revision" not in before["ghrah"]:
        # 旧制包流程没有开发标记。仅允许更换组合号与它的两个派生摘要。
        profile = dict(
            before["ghrah"], revision=after["ghrah"]["revision"], sha256=after["ghrah"]["sha256"]
        )
        equivalent = dict(
            old, assembly=dict(old["assembly"], profile=profile), source_commit=new["source_commit"]
        )
        if _profile(new) >= _profile(old) or equivalent != new:
            raise ToolchainError("旧式高号组合仅允许回到运行内容完全相同的低号组合")
        return
    for name, pin in before.items():
        if pin == after[name]:
            continue
        formal = {k: v for k, v in pin.items() if k != "development_revision"}
        formal["sha256"] = after[name]["sha256"]
        if "development_revision" not in pin or formal != after[name]:
            raise ToolchainError(f"{name} 只能回到对应的同版本正式修订")
    if old["assembly"]["layout_sha256"] != new["assembly"]["layout_sha256"]:
        raise ToolchainError("回归不允许更换组合布局")
    check_package_rollback(old, new)


def _changes(old, new, *, return_to_release=False):
    before, after = _pins(old), _pins(new)
    if any(old[k] != new[k] for k in ("schema", "target")) or any(
        old["assembly"][k] != new["assembly"][k] for k in ("root", "snapshot_target")
    ):
        raise ToolchainError("本地升级不允许更换内核布局、逻辑根或执行目标")
    if return_to_release:
        _check_return(old, new, before, after)
    elif _profile(new) <= _profile(old):
        raise ToolchainError("拒绝降级或同修订不同内容的组合")
    changes = []
    for key in sorted(before.keys() | after.keys()):
        a, b = before.get(key), after.get(key)
        if a == b:
            continue
        if not return_to_release and a and b and package_version(b) <= package_version(a):
            raise ToolchainError(f"成员 {key} 同号替换或降级")
        changes.append({"id": key, "before": a, "after": b})
    return changes


def _replay(folder, raw, indexes, sources):
    plan = json.loads(raw)
    assembly = plan["assembly"]
    pins = _pins(plan)
    # 请求锁定的完整组合。先走 mei 的只读核对。禁止隐式执行维护动作或恢复撤回包。
    exact = encode_record(
        {
            "kind": "package-plan",
            "schema": 1,
            "root": assembly["root"],
            "revision": 0,
            "source_sha256": sources.digest,
            "target": assembly["snapshot_target"],
            "requests": [plan["id"]],
            "changes": [
                {"id": name, "before": None, "after": pin["sha256"], "postinst": False}
                for name, pin in sorted(pins.items())
            ],
        }
    )
    opts = dict(
        root=folder / "root",
        root_id=assembly["root"],
        target=assembly["snapshot_target"],
        index=indexes,
        plan=exact,
    )
    apply("add", [plan["id"]], **opts)
    receipt = apply("add", [plan["id"]], operation="replay", **opts)
    release = folder / "release"
    assemble_snapshot(opts["root"], plan["id"], release, revision=receipt["revision"])
    if (release / PLAN).read_bytes() != raw:
        raise ToolchainError(f"{folder.name} 的精确重放与运行计划原文不一致")
    (folder / "plan.json").write_bytes(exact)
    (folder / "receipt.json").write_bytes(encode_record(receipt))
    spec = generation_spec(plan, digest(raw), assembly["requirements_sha256"])
    return {
        "profile": assembly["profile"],
        "generation": spec.gen_id(),
        "runtime_plan_sha256": digest(raw),
        "requirements_sha256": spec.pins_sha256,
        "selection_sha256": receipt["plan_sha256"],
        "mei_revision": receipt["revision"],
    }


def _side_indexes(indexes, transition, side):
    if transition is None:
        return indexes or None
    return [indexes[0 if side == "baseline" else 1]]


def recheck(folder: Path, doc: dict, indexes: list[Path]) -> None:
    """停机前可能已经过了一段时间。重新确认来源、过期和撤回状态。"""
    service.verify_contract()
    if doc["service_contract_sha256"] != _service_pin.SHA256:
        raise ToolchainError("服务契约已变化，请重新预览")
    for side in ("baseline", "candidate") if doc["changes"] else ("baseline",):
        exact = (folder / side / "plan.json").read_bytes()
        if digest(exact) != doc[side]["selection_sha256"]:
            raise ToolchainError("重放计划在停机前发生变化")
        apply(
            "add",
            [doc[side]["profile"]["id"]],
            plan=exact,
            index=_side_indexes(indexes, doc.get("transition"), side),
            root_id=doc["root_id"],
            target=doc["target"],
        )


def replay(tree: Path, raw: bytes, indexes: list[Path], work: Path, *, transition=None) -> dict:
    """索引由调用方指定或由 mei 提供已验证的活动快照。只读源，不联网。"""
    service.verify_contract()
    old = kernel_recovery.verify_installed(tree)
    previous = (tree / PLAN).read_bytes()
    if json.loads(previous) != old:
        raise ToolchainError("核对期间旧代发生变化")
    candidate = json.loads(raw)
    _profile(old)
    _profile(candidate)
    returning = transition is not None and transition["return_to_release"]
    if returning and "development_revision" in candidate["assembly"]["profile"]:
        raise ToolchainError("回归目标必须是正式组合")
    changes = [] if raw == previous else _changes(old, candidate, return_to_release=returning)
    if indexes:
        loaded = [Index.load(path) for path in indexes]
    else:
        active = selected_index(None)
        if active is None:
            raise ToolchainError("请指定受信任的 --index 或先同步 mei 软件源")
        loaded = [active]
    sources = PackageSources(loaded)
    baseline = target = sources
    if transition is not None:
        # 全局保留同身份异包与撤回检查。重放时两边均须独立提供完整归档。
        baseline, target = (PackageSources([index]) for index in loaded)
        for plan, origin in ((old, baseline), (candidate, target)):
            for pin in _pins(plan).values():
                if pin["sha256"] not in origin.by_hash:
                    raise ToolchainError(f"{pin['id']} 不在对应的目录源中，无法独立重放")
                if sources.by_hash[pin["sha256"]]["yanked"]:
                    raise ToolchainError(f"{pin['id']} 已被其中一个源撤回")
        if returning and "development_revision" in old["assembly"]["profile"]:
            if candidate["assembly"]["profile"]["sha256"] not in baseline.by_hash:
                raise ToolchainError("开发源中找不到指定的正式基线组合")
    old_record = _replay(
        work / "baseline", previous, _side_indexes(indexes, transition, "baseline"), baseline
    )
    if old_record["generation"] != tree.name:
        raise ToolchainError("重建的旧代身份与当前不符")
    new_record = (
        _replay(work / "candidate", raw, _side_indexes(indexes, transition, "candidate"), target)
        if changes or transition is not None
        else old_record
    )
    if transition is not None:
        old_record["index_sha256"] = baseline.digest
        new_record["index_sha256"] = target.digest
    added = {c["after"]["sha256"] for c in changes if c["after"]}
    return {
        "baseline": old_record,
        "candidate": new_record,
        "root_id": old["assembly"]["root"],
        "target": old["assembly"]["snapshot_target"],
        "service_contract_sha256": _service_pin.SHA256,
        "source_sha256": sources.digest,
        "sources": [index.summary() for index in sources.indexes],
        **({"transition": transition} if transition is not None else {}),
        "changes": changes,
        "changed_archive_bytes": sum(sources.by_hash[k]["size"] for k in added),
    }


def _check_paths(tree: Path, wheels: list[Path]) -> None:
    site = tree / "env/.venv/Lib/site-packages"
    for wheel in wheels:
        with ZipFile(wheel) as archive:
            if any(len(str(site / name).encode("utf-16-le")) >= 520 for name in archive.namelist()):
                raise ToolchainError("安装代路径过长，请使用短路径或启用 Windows 长路径支持")


def check_windows_paths(tree: Path, release: Path) -> None:
    """在停机前检查 uv 可写入但目标解释器可能读不到的文件名。"""
    import winreg

    from ghrah_toolchain.init_generation import _plan, _wheels

    with winreg.OpenKey(
        winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\FileSystem"
    ) as key:
        try:
            if winreg.QueryValueEx(key, "LongPathsEnabled")[0] == 1:
                return
        except FileNotFoundError:
            pass
    _check_paths(tree, _wheels(release, _plan(release)))
