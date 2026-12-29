# SPDX-License-Identifier: Apache-2.0
"""在发行版交付目录和独立组件包之间转换。包的格式和安装状态由 mei 管理。"""

import json
import shutil
import tempfile
from pathlib import Path

from mei.component import load_component
from mei.component_build import build_snapshot, verify_component_artifacts
from mei.installation import status
from mei.package import inspect_package, pack
from mei.package_metadata import check_identity
from mei.simulation import validate_selection
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

from ghrah_toolchain import rolling as policy
from ghrah_toolchain.errors import BuildError
from ghrah_toolchain.init_generation import _plan, _wheels
from ghrah_toolchain.release_output import (
    PINS,
    PLAN,
    RECEIPT,
    _owned_release,
    lock_release,
    publish_release,
    validate_replacement,
)


def _members(root: Path, plan: dict) -> tuple[dict, dict]:
    """只映射本次提供的 Python 运行依赖。前端构建输入不自动成为安装依赖。"""
    records, wheels, providers = {}, {}, {}
    for name in plan["components"]:
        wheels[name] = {}
        record = verify_component_artifacts(root / "components" / name, wheels=wheels[name])
        check_identity(record)
        if record["target"] != plan["target"]:
            raise BuildError(f"组件 {name} 与发行版目标不一致")
        records[name] = record
        for wheel in wheels[name].values():
            if wheel["name"] in providers:
                raise BuildError(f"重复提供 Python 包 {wheel['name']}")
            providers[wheel["name"]] = name
    dependencies = {name: set() for name in records}
    for name, artifacts in wheels.items():
        for wheel in artifacts.values():
            for raw in wheel["requires_dist"]:
                req = Requirement(raw)
                if req.marker and not req.marker.evaluate():
                    continue
                owner = providers.get(canonicalize_name(req.name))
                if owner and owner != name:
                    dependencies[name].add(owner)
    return records, dependencies


def _profile(root: Path, work: Path, plan: dict, hashes: dict, rules: dict) -> Path:
    """组合包只承载原始运行描述、依赖锁、构建回执和归档摘要。"""
    assets = work / "release"
    assets.mkdir()
    for name in (PLAN, RECEIPT, PINS):
        if (root / name).is_file():
            shutil.copyfile(root / name, assets / name)
    (assets / "packages.json").write_text(json.dumps(hashes, sort_keys=True))
    if rules:
        (assets / "rolling.json").write_text(json.dumps(rules, sort_keys=True))
    manifest = work / "component.toml"
    manifest.write_text(
        f'kind = "component"\nschema = 4\nid = "{plan["id"]}"\nversion = "{plan["version"]}"\n'
        '[artifacts.distribution]\nkind = "assets"\npath = "release"\n'
    )
    delivery = work / "profile"
    record = build_snapshot(
        load_component(manifest), plan["source_commit"], delivery, work, inputs={}
    )
    if record["target"] != plan["target"]:
        raise BuildError("仅支持在发行版目标平台生成组合包")
    return delivery


def pack_release(
    root: Path,
    out: Path,
    revision: int,
    *,
    rolling: list[str] | None = None,
    profile_revision: int | None = None,
    development_revision: int | None = None,
) -> dict:
    """允许单独提高组合包修订号，保持原有成员包字节不变。"""
    if profile_revision is None:
        profile_revision = revision
    if profile_revision < 1:
        raise BuildError("组合包修订号必须为正整数")
    root, out = root.expanduser().resolve(), out.expanduser().absolute()
    if revision < 1 or out.exists() or out.is_symlink() or out.resolve().is_relative_to(root):
        raise BuildError("需要正整数修订号和发行版目录之外的新输出目录")
    with lock_release(root, reading=True):
        plan = _plan(root)
        if plan["schema"] in (3, 4):
            from ghrah_toolchain.package_release import pack_profile

            if rolling:
                raise BuildError("包运行代只支持精确组合锁，请从新快照重新装配")
            return pack_profile(
                root, out, plan, profile_revision, development_revision=development_revision
            )
        if development_revision is not None:
            raise BuildError("旧组件组合不支持开发修订")
        _owned_release(root)
        if not all(isinstance(plan.get(k), str) for k in ("version", "target")):
            raise BuildError("运行描述缺少版本或目标")
        check_identity(plan)
        _wheels(root, plan)
        records, dependencies = _members(root, plan)
        ranges = policy.ranges(rolling or [], plan)
        profile = plan["id"]
        if profile in records:
            raise BuildError("发行版名与组件名重复")
        out.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=out.parent) as tmp:
            work = Path(tmp)
            stage = work / "packages"
            options = work / "package.toml"
            hashes = {}
            packages = {}
            for name in [*sorted(records), profile]:
                if name == profile:
                    rules = {key: policy.baseline(packages[key]) for key in ranges}
                    delivery = _profile(root, work, plan, hashes, rules)
                    requires = sorted(records)
                else:
                    delivery = root / "components" / name
                    requires = sorted(dependencies[name])
                relations = ", ".join(
                    f'{{id="{key}",version="{ranges[key]}"}}'
                    if name == profile and key in ranges
                    else f'{{id="{key}",version="={records[key]["version"]}",revision={revision}}}'
                    for key in requires
                )
                current = profile_revision if name == profile else revision
                options.write_text(f"revision = {current}\nrequires = [{relations}]\n")
                result = pack(delivery, options, stage / f"{name}.ghpkg")
                hashes[name] = result["sha256"]
                packages[name] = result
            validate_selection(list(packages.values()))
            stage.rename(out)
    return {"id": profile, "out": str(out), "packages": hashes}


def assemble_release(
    root: Path,
    profile: str,
    out: Path,
    *,
    layout: Path | None = None,
    requirements: Path | None = None,
    revision: int | None = None,
) -> dict:
    """只从安装数据库指向的已验归档重建发行版，不读取源码、软件源和旧构建目录。"""
    root, out = root.expanduser().resolve(), out.expanduser().absolute()
    if out.resolve().is_relative_to(root):
        raise BuildError("发行版输出不能位于安装数据库内")
    from mei.package_store import exists

    if exists(root) or layout is not None or requirements is not None or revision is not None:
        from ghrah_toolchain.package_release import assemble_snapshot

        return assemble_snapshot(
            root, profile, out, layout=layout, requirements=requirements, revision=revision
        )
    installed = {item["id"]: item for item in status(root)["installed"]}
    if profile not in installed:
        raise BuildError(f"未安装组合包 {profile}")
    out.parent.mkdir(parents=True, exist_ok=True)
    with lock_release(out), tempfile.TemporaryDirectory(dir=out.parent) as tmp:
        validate_replacement(out, profile)
        work = Path(tmp)
        stage = work / "candidate"
        item = installed[profile]
        info = inspect_package(Path(item["path"]) / "package.ghpkg", item["sha256"], delivery=stage)
        assets = stage / "artifacts/distribution/release"
        if not (assets / "packages.json").is_file():
            raise BuildError(f"{profile} 缺少发行版组合记录")
        rules = info.get("selection")
        plan = _plan(assets)
        if (
            not isinstance(rules, dict)
            or not isinstance(plan.get("components"), dict)
            or rules.keys() != plan["components"].keys()
            or plan["source_commit"] != info["manifest"]["commit"]
            or any(plan.get(k) != info["package"][k] for k in ("id", "version", "target"))
        ):
            raise BuildError("组合包与运行描述不一致")
        release = work / "release"
        (release / "components").mkdir(parents=True)
        for name in (PLAN, RECEIPT, PINS):
            if (assets / name).is_file():
                shutil.copyfile(assets / name, release / name)
        members = {}
        for name in rules:
            member = installed.get(name)
            if not member:
                raise BuildError(f"缺少组合包成员 {name}")
            members[name] = inspect_package(
                Path(member["path"]) / "package.ghpkg",
                member["sha256"],
                delivery=release / "components" / name,
            )
        policy.rebind(release, plan, info, members)
        hashes = {key: pkg["sha256"] for key, pkg in members.items()}
        _owned_release(release, profile)
        _wheels(release, plan)
        publish_release(release, out)
    return {"id": profile, "out": str(out), "packages": hashes}
