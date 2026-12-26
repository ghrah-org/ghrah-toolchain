# SPDX-License-Identifier: Apache-2.0
"""在固定的服务与文件布局内更新成员，重新锁定运行描述与构建回执。"""

import json
from pathlib import Path

from mei.inputs import artifact_digest
from mei.package_metadata import version_terms
from mei.profiles import interface_digest
from mei.simulation import validate_selection

from ghrah_toolchain.errors import BuildError
from ghrah_toolchain.release_output import PLAN, RECEIPT
from ghrah_toolchain.runtime_plan import _wheel


def bootstrap(plan: dict) -> set[str]:
    pinned = {"ghrah-kernel", "ghrah-service-manager"}
    if plan.get("schema") in (3, 4):
        if plan["schema"] == 4:
            assembly = plan["assembly"]
            key = assembly["uses"]["system.kernel"]
            pinned.add(assembly["inputs"]["resources"][key]["package"])
        return pinned
    for role in ("kernel", "manager"):
        path = plan["system"].get(role, "")
        pinned.update(name for name in plan["components"] if path.startswith(f"components/{name}/"))
    return pinned


def ranges(values: list[str], plan: dict) -> dict[str, str]:
    if values and plan.get("schema") in (3, 4):
        raise BuildError("包运行代只支持精确组合锁，请从新快照重新装配")
    specs = {}
    for value in values:
        name, _, expression = value.partition("@")
        if name not in plan["components"] or name in specs:
            raise BuildError(f"滚动成员不存在或重复 {name}")
        if name in bootstrap(plan):
            raise BuildError(f"引导组件须固定 {name}")
        version_terms(expression, name)
        specs[name] = expression
    return specs


def baseline(info: dict) -> dict:
    return {
        "version": info["package"]["version"],
        "revision": info["package"]["revision"],
        "interface_sha256": interface_digest(info),
    }


def _bind_wheels(root: Path, plan: dict, name: str, info: dict) -> None:
    """只更换已声明的 wheel 和相应入口，服务定义及非 wheel 引用保持原布局。"""
    prefix = f"components/{name}/"
    manifest = info["manifest"]
    for key, wheel in info["wheels"].items():
        old = plan["wheels"].get(wheel["name"])
        if not old or not old.startswith(prefix):
            raise BuildError(f"{name} 的 wheel 与原运行描述不一致")
        path = prefix + manifest["artifacts"][key]["path"]
        plan["wheels"][wheel["name"]] = path
        for group in ("services", "templates"):
            for service in plan.get(group, {}).values():
                entry = service["entry"]
                if entry.get("path") == old:
                    _wheel(root / path, entry["module"])
                    entry["path"] = path


def rebind(root: Path, plan: dict, profile: dict, members: dict) -> None:
    """只修改独占的候选目录，保留原始发布提交与每个组件各自的来源。"""
    validate_selection([profile, *members.values()])
    rules = profile["selection"]
    rolling = {key for key, rule in rules.items() if "interface_sha256" in rule}
    if not rolling:
        return
    if rolling & bootstrap(plan):
        raise BuildError("引导组件须固定")
    try:
        _rebind_members(root, plan, profile, members, rolling)
    except (TypeError, KeyError, AttributeError) as exc:
        raise BuildError("组合包运行描述或构建回执不完整") from exc


def _rebind_members(
    root: Path, plan: dict, profile: dict, members: dict, rolling: set[str]
) -> None:
    rules = profile["selection"]
    receipt = json.loads((root / RECEIPT).read_bytes())
    receipt["selection"] = {
        "profile_sha256": profile["sha256"],
        "packages": {key: item["sha256"] for key, item in members.items()},
    }
    for name in sorted(rolling):
        info = members[name]
        if info["sha256"] == rules[name]["sha256"]:
            continue
        _bind_wheels(root, plan, name, info)
        record = info["manifest"]
        digest = info["package"]["manifest_sha256"]
        plan["components"][name]["sha256"] = digest
        receipt["components"][name] = {
            "action": "package",
            "reason": "rolling",
            "producer_commit": record["commit"],
            "manifest_sha256": digest,
            "artifacts_sha256": artifact_digest(root / "components" / name, record),
            "dependency_manifests": record["dependency_manifests"],
            **({"license": record["license"]} if "license" in record else {}),
        }
    for file, data in ((PLAN, plan), (RECEIPT, receipt)):
        (root / file).write_text(
            json.dumps(data, ensure_ascii=False, sort_keys=True, indent=2) + "\n", encoding="utf-8"
        )


def check_package_rollback(candidate: dict, previous: dict) -> None:
    """只自动回退能证明数据写入程序和数据路径相同的包运行代。"""
    if candidate.get("schema", 2) == previous.get("schema", 2) == 2:
        return

    def writers(plan):
        sources = {p["id"]: p["sha256"] for p in plan["assembly"]["lock"]["members"]}
        programs = {
            name: sources[name]
            for name, record in plan["packages"].items()
            if any(
                a["format"] in {"wheel", "executable", "node-script"}
                for a in record["package"]["artifacts"]
            )
        }
        paths = {
            name: [p for p in service["projections"] if p["kind"] == "instance-path"]
            for name, service in (plan["services"] | plan["templates"]).items()
        }
        return (
            plan["id"],
            plan["assembly"]["requirements_sha256"],
            programs,
            paths,
            plan["assembly"]["inputs"]["services"],
        )

    if candidate["schema"] != previous["schema"] or writers(candidate) != writers(previous):
        raise BuildError("数据写入程序、运行依赖或数据路径发生变化，无法证明旧代可读取当前数据")
