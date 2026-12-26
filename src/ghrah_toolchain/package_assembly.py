# SPDX-License-Identifier: Apache-2.0
"""从精确成员锁选择服务与公开资源，独立于旧组件交付目录。"""

from dataclasses import dataclass

from mei.package_contract import check_order, check_path, digest, read_document
from mei.package_runtime import NATIVE_PIN, NATIVE_SHA256, kernel_resource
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
    snapshot: InstalledSnapshot, lock_raw: bytes, inputs_raw: bytes, *, layout: dict | None = None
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
    kernel = kernel_resource(layout) if layout is not None else None
    if kernel and (
        members.get(NATIVE_PIN["id"]) != NATIVE_PIN or inputs["resources"] != layout["resources"]
    ):
        raise BuildError("system.kernel: 原生包或公开资源与锁不符")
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
            if (key == kernel or package == NATIVE_PIN["id"]) and (
                members[package] != NATIVE_PIN
                or ref["export"] != "kernel-host"
                or ref["format"] != "executable"
                or ref["members"]
                or set(content) != {NATIVE_PIN["id"]}
                or digest(content[NATIVE_PIN["id"]]) != NATIVE_SHA256
            ):
                raise BuildError("system.kernel: 公开文件与已验收制品不符")
            missing = set(ref["members"]) - content.keys()
            if missing:
                raise BuildError(f"{label}: 缺少公开成员 {sorted(missing)}")
            resources[key] = {**ref, "files": content}
    return AssemblySelection(lock["id"], snapshot.identity()[1], members, services, resources)
