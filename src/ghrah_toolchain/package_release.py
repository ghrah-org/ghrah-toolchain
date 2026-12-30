# SPDX-License-Identifier: Apache-2.0
"""从一次持有的安装快照解析并发布自足的运行代。"""

import json
import tempfile
import tomllib
from pathlib import Path
from zipfile import ZipFile

import tomlkit
from mei import package_runtime
from mei.application.packaging import stage_static
from mei.archive_writer import write_batch
from mei.native_artifact import execution_target, incompatibility
from mei.package_allocation import encode_record
from mei.package_contract import IDENTITY, digest, read_document
from mei.package_distribution import bind_distribution, distribution_documents
from mei.package_store import open_snapshot
from mei.recipe import load_recipe
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

from ghrah_toolchain.errors import BuildError
from ghrah_toolchain.package_assembly import select_inputs
from ghrah_toolchain.release_output import PINS, PLAN, lock_release
from ghrah_toolchain.runtime_plan import assemble_runtime_plan

LAYOUT = "packages.toml"
LOCK = "distribution-lock.json"
INPUTS = "distribution-inputs.json"


# 仅旧包计划可读取前两批管理器。服务定义契约由 service 单独固定。
_CURRENT = "31a6e8c6ccc8a16c5284ee9129170fa4c028e7f3341010ca7b882932a8ae6ce4"
_RUNTIME_RULES = {
    3: {
        "00b47fcf197119aa0e404b5e03cfa8597921a98dcf57a1bfcdc91154839feb7a",
        "be11575f569a9c53c0f8e41ad327078e2b738c2a5763c613316f55a55d3c2992",
        _CURRENT,
    },
    4: {_CURRENT},
}


def verify_runtime_rules(root: Path, plan: dict) -> None:
    """按运行计划版本核对管理器与本机规则，旧代只能使用已登记的摘要。"""
    path = "ghrah_service_manager/package_runtime.py"
    local = Path(package_runtime.__file__).read_text(encoding="utf-8").encode()
    with ZipFile(root / plan["system"]["manager"]) as archive:
        if archive.namelist().count(path) != 1:
            raise BuildError("管理器缺失或重复提供运行代核验规则")
        source = archive.read(path).replace(b"\r\n", b"\n")
    if digest(local) != _CURRENT or digest(source) not in _RUNTIME_RULES[plan["schema"]]:
        raise BuildError("管理器缺失或不匹配运行代核验规则")


def check_requirements(raw: bytes, wheels: dict) -> None:
    """只允许固定的原生依赖，拒绝引用外部文件、覆盖引导包或传入安装器选项。"""
    names = set(wheels)
    for line in raw.decode().splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        requirement = Requirement(line)
        specs = list(requirement.specifier)
        if (
            requirement.url
            or len(specs) != 1
            or specs[0].operator != "=="
            or "*" in specs[0].version
        ):
            raise BuildError(f"原生依赖需要精确版本 {line}")
        if requirement.marker and not requirement.marker.evaluate():
            continue
        name = canonicalize_name(requirement.name)
        if name in names:
            raise BuildError(f"原生依赖与已选包重复 {name}")
        names.add(name)


def _assemble(snapshot, profile, stage, layout, requirements):
    root, revision, target = snapshot.identity()
    if incompatibility(target, execution_target()):
        raise BuildError("安装快照的执行目标与当前环境不符")
    source = None
    if layout is None:
        source = snapshot.pins().get(profile)
        if source is None:
            raise BuildError(f"未安装组合包 {profile}")
        (raw,) = snapshot.resource(profile, "layout", "file").values()
        (pins,) = snapshot.resource(profile, "requirements", "file").values()
    else:
        if profile in snapshot.pins():
            raise BuildError("已有同名安装包，不能用外部声明绕过组合包锁")
        raw, pins = layout.expanduser().read_bytes(), requirements.expanduser().read_bytes()
    data = tomllib.loads(raw.decode())
    lock_raw, inputs_raw = distribution_documents(snapshot, profile, data)
    if source:
        locked, selected = snapshot.distribution(profile)
        if (
            source["version"] != data["version"]
            or read_document("distribution-lock", locked) != json.loads(lock_raw)
            or read_document("distribution-inputs", selected) != json.loads(inputs_raw)
        ):
            raise BuildError("组合包锁或运行输入与当前快照不符")
    selection = select_inputs(snapshot, lock_raw, inputs_raw, layout=data)
    lock, inputs = json.loads(lock_raw), json.loads(inputs_raw)
    if source is not None:
        _check_profile(lock["members"], source.get("development_revision"))
    stage.mkdir()
    snapshot.materialize(lock["members"], stage / "packages")
    packages = {
        name: {"package": snapshot.metadata(name), "files": snapshot.files(name)}
        for name in selection.members
    }
    catalog = package_runtime.inventory(stage, lock, packages)
    graph, uses = bind_distribution(data, Path(LAYOUT), stage / "packages", catalog)
    plan = assemble_runtime_plan(graph, stage, "", {}, packages=packages)
    check_requirements(pins, plan["wheels"])
    verify_runtime_rules(stage, plan)
    plan["assembly"] = {
        "root": root,
        "revision": revision,
        "target": plan["target"],
        "snapshot_target": target,
        "profile": source,
        "lock": lock,
        "inputs": inputs,
        "uses": uses,
        "layout_sha256": digest(raw),
        "requirements_sha256": digest(pins),
    }
    plan["source_commit"] = package_runtime.fingerprint(
        {k: v for k, v in plan.items() if k != "source_commit"}
    )
    for path, content in (
        (PLAN, encode_record(plan)),
        (PINS, pins),
        (LOCK, lock_raw),
        (INPUTS, inputs_raw),
        (LAYOUT, raw),
    ):
        (stage / path).write_bytes(content)
    package_runtime.verify_packages(stage, plan)
    return plan


def assemble_snapshot(
    root: Path,
    profile: str,
    out: Path,
    *,
    layout: Path | None = None,
    requirements: Path | None = None,
    revision: int | None = None,
) -> dict:
    """使用显式装配声明或已装组合包，完成核验后才发布新目录。"""
    root, out = root.expanduser().absolute(), out.expanduser().absolute()
    if (layout is None) != (requirements is None):
        raise BuildError("装配声明和原生依赖锁需一起提供")
    if out.resolve().is_relative_to(root.resolve()):
        raise BuildError("发行版输出不能位于安装数据库内")
    out.parent.mkdir(parents=True, exist_ok=True)
    try:
        with (
            lock_release(out),
            open_snapshot(root, revision) as snapshot,
            tempfile.TemporaryDirectory(dir=out.parent) as temp,
        ):
            if out.exists() or out.is_symlink():
                raise BuildError("包快照装配需要新的发行版目录")
            stage = Path(temp) / "candidate"
            plan = _assemble(snapshot, profile, stage, layout, requirements)
            stage.rename(out)
    except (KeyError, ValueError, TypeError, AttributeError, OSError) as exc:
        raise BuildError(f"发行版 {profile} 装配失败 {exc}") from exc
    return {
        "id": profile,
        "out": str(out),
        "packages": plan["assembly"]["lock"]["members"],
        "revision": plan["assembly"]["revision"],
        "profile": plan["assembly"]["profile"],
    }


def _check_profile(members: list[dict], development_revision: int | None) -> None:
    if development_revision is None:
        if any("development_revision" in pin for pin in members):
            raise BuildError("含开发成员的组合须指定开发修订")
        return
    if "development_revision" not in IDENTITY:
        raise BuildError("当前 mei 不支持开发修订")
    from mei.entity.revision import check_development_revision

    check_development_revision(development_revision)


def verify_release_inputs(root: Path, plan: dict) -> bytes:
    """核对独立交付的锁、运行输入和声明，禁止同目录出现两份选择。"""
    assembly = plan["assembly"]
    members = assembly["lock"]["members"]
    if assembly["profile"] is not None:
        _check_profile(members, assembly["profile"].get("development_revision"))
    for pin in members:
        meta = plan["packages"][pin["id"]]["package"]
        if ("development_revision" in meta) != ("development_revision" in pin) or meta.get(
            "development_revision"
        ) != pin.get("development_revision"):
            raise BuildError(f"{pin['id']} 开发修订与组合锁不符")
    for path, key in ((LOCK, "lock"), (INPUTS, "inputs")):
        file = root / path
        if file.is_symlink() or file.read_bytes() != encode_record(assembly[key]):
            raise BuildError(f"{path} 与运行代不符")
    layout = root / LAYOUT
    raw = layout.read_bytes()
    if layout.is_symlink() or digest(raw) != assembly["layout_sha256"]:
        raise BuildError("装配声明摘要不符")
    layout_data = tomllib.loads(raw.decode())
    if layout_data.get("schema") != plan["schema"] - 2:
        raise BuildError("包布局版本与运行计划不一致")
    if incompatibility(assembly["snapshot_target"], execution_target()):
        raise BuildError("安装快照与当前执行目标不符")
    return raw


def _profile_target(plan: dict) -> str:
    """Python 内核也能使用限定 ABI 的程序，组合包须能解析其全部成员。"""
    assembly = plan["assembly"]
    members = assembly["lock"]["members"]
    if plan["schema"] == 3 and all(
        not incompatibility(pin["target"], plan["target"]) for pin in members
    ):
        return plan["target"]
    target = assembly["snapshot_target"]
    if any(incompatibility(pin["target"], target) for pin in members):
        raise BuildError("组合成员与安装快照平台不符")
    return target


def pack_profile(
    root: Path, out: Path, plan: dict, revision: int, *, development_revision: int | None = None
) -> dict:
    """从已验证的包运行代生成一个组合包，不重新包装成员。"""
    assembly = plan["assembly"]
    _check_profile(assembly["lock"]["members"], development_revision)
    profile = plan["id"]
    package_runtime.verify_packages(root, plan)
    verify_runtime_rules(root, plan)
    layout = verify_release_inputs(root, plan)
    metadata = tomllib.loads(layout.decode()).get("profile", {})
    if set(metadata) != {"summary", "license", "maintainers"}:
        raise BuildError("生成组合包需要在 profile 声明摘要、许可证和维护者")
    pins = (root / PINS).read_bytes()
    if digest(pins) != assembly["requirements_sha256"]:
        raise BuildError("原生依赖锁摘要不符")
    files = [
        (LOCK, "distribution-lock", None),
        (INPUTS, "distribution-inputs", None),
        (LAYOUT, "file", "layout"),
        (PINS, "file", "requirements"),
    ]
    package = {
        "version": plan["version"],
        "revision": revision,
        **metadata,
        "requires": [
            {
                "id": p["id"],
                "version": "=" + p["version"],
                "revision": p["revision"],
                **{k: p[k] for k in ("development_revision",) if k in p},
            }
            for p in assembly["lock"]["members"]
        ],
        "files": [
            {"path": name, "format": fmt, **({"export": key} if key else {})}
            for name, fmt, key in files
        ],
    }
    recipe = {
        "kind": "packaging",
        "schema": 3,
        "targets": [_profile_target(plan)],
        "packages": {profile: package},
        "stage": [{"from": "recipe/" + name, "to": name} for name, _, _ in files],
    }
    with tempfile.TemporaryDirectory() as temp:
        directory = Path(temp) / "ghrah"
        directory.mkdir()
        for name, data in (
            (LAYOUT, layout),
            (PINS, pins),
            (LOCK, encode_record(assembly["lock"])),
            (INPUTS, encode_record(assembly["inputs"])),
        ):
            (directory / name).write_bytes(data)
        (directory / "recipe.toml").write_text(tomlkit.dumps(recipe), encoding="utf-8")
        staged = directory.parent / "staged"
        selected = load_recipe(directory.parent)
        if development_revision is not None:
            selected.packages[profile]["development_revision"] = development_revision
        stage_static(selected, staged)
        out.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=out.parent) as temp_out:
            candidate = Path(temp_out) / "packages"
            result = write_batch(staged / "packages", candidate)
            candidate.rename(out)
    return {
        "id": profile,
        "out": str(out),
        "packages": result["archives"],
        "members": assembly["lock"]["members"],
    }
