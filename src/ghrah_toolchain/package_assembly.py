# SPDX-License-Identifier: Apache-2.0
"""从精确成员锁选择服务与公开资源，独立于旧组件交付目录。"""

from dataclasses import dataclass

from mei.package_contract import check_order, check_path, read_document
from mei.package_snapshot import InstalledSnapshot

from ghrah_toolchain.errors import BuildError
from ghrah_toolchain.service import verify_contract


@dataclass(frozen=True)
class AssemblySelection:
    """已解析的发行版输入。保留来源和实例键，尚未接纳或启动。"""

    distribution: str
    revision: int
    members: dict[str, dict]
    services: dict[str, dict]
    resources: dict[str, dict]


def select_distribution(snapshot: InstalledSnapshot, package: str) -> AssemblySelection:
    """从同一快照取得组合包和成员，避免混用两次安装的输入。"""
    return select_inputs(snapshot, *snapshot.distribution(package))


def select_inputs(
    snapshot: InstalledSnapshot, lock_raw: bytes, inputs_raw: bytes
) -> AssemblySelection:
    """只从指定快照中读取锁内成员。组合包本身由外部持有。"""
    verify_contract()
    lock = read_document("distribution-lock", lock_raw)
    inputs = read_document("distribution-inputs", inputs_raw)
    if inputs["id"] != lock["id"]:
        raise BuildError("发行版输入与锁 ID 不符")
    members = {row["id"]: row for row in lock["members"]}
    if lock["id"] in members:
        raise BuildError("组合包不得锁定自身")
    snapshot.check_members(lock["members"])
    services = {}
    resources = {}
    for field in ("services", "resources"):
        for key, ref in inputs[field].items():
            package = ref["package"]
            label = f"{field}.{key}"
            if package not in members:
                raise BuildError(f"{label}: {package} 不在发行版锁中")
            if field == "services":
                definition = snapshot.definition(package, ref["definition"])
                services[key] = {"package": package, "definition": definition}
                continue
            check_order(ref["members"], f"{label}.members")
            for path in ref["members"]:
                check_path(path)
            content = snapshot.resource(package, ref["export"], ref["format"])
            missing = set(ref["members"]) - content.keys()
            if missing:
                raise BuildError(f"{label}: 缺少公开成员 {sorted(missing)}")
            resources[key] = {**ref, "files": content}
    return AssemblySelection(lock["id"], snapshot.identity()[1], members, services, resources)
