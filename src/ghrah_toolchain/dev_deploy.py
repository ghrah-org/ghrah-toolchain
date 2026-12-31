# SPDX-License-Identifier: Apache-2.0
"""从组件工作树发布到开发源，并把精确的组合装配为本机 trial 候选。"""

import os
import shutil
import sys
from pathlib import Path

from mei import package_store
from mei.application.offline import apply, preview
from mei.package_allocation import encode_record

from ghrah_toolchain.commands.repo import derive_local
from ghrah_toolchain.dev_environment import DevEnvironment, _ordinary
from ghrah_toolchain.dev_init import _lock, _verify
from ghrah_toolchain.dev_operation import child_env, mei_command, resolve_operation
from ghrah_toolchain.dev_runtime import (
    _candidate,
    _check_data,
    _check_plan,
    _release,
    assemble_trial,
    run_trial,
)
from ghrah_toolchain.errors import LayoutError
from ghrah_toolchain.runtime_ref import RuntimeRefManager


def publish(
    env: DevEnvironment,
    *,
    component: str | None,
    builder: str | None,
    packages: list[str],
    lxc_exec: Path | None,
    wxc_exec: Path | None = None,
    dry_run: bool,
) -> dict:
    """按环境登记选择唯一的目录源，直接复用 repo derive 的制包与回执校验。"""
    op = resolve_operation(env, "derive", builder=builder, component=component)
    _check_data(env)
    process = child_env(op, os.environ)
    windows = env.target == "windows-x86_64"
    tools = env.tools / ("Scripts" if windows else "bin")
    _ordinary(tools)
    if windows and wxc_exec is None:
        wxc_exec = tools / "wxc-exec.exe"
        _ordinary(wxc_exec, file=True)
        if not wxc_exec.exists() and (
            found := shutil.which("wxc-exec.exe", path=process.get("PATH"))
        ):
            wxc_exec = Path(found).absolute()
            _ordinary(wxc_exec, file=True)
    process["PATH"] = os.pathsep.join(
        [str(tools), str(Path(sys.executable).resolve().parent), process.get("PATH", os.defpath)]
    )
    for path in (
        env.cache_root / "pnpm/store",
        env.cache_root / "pnpm/package-manager-store",
        env.cache_root / "pnpm/meta",
    ):
        _ordinary(path)
    return derive_local(
        env.project_source,
        op.builder / "scripts/repo_derive.py",
        op.component,
        packages,
        base=None,
        lxc_exec=lxc_exec,
        wxc_exec=wxc_exec,
        dry_run=dry_run,
        trial_env=process,
    )


def _pins(rows: list[dict]) -> dict:
    return {row["id"]: row for row in rows}


def _matches(assembly: dict, selected: dict, revision: int) -> bool:
    return assembly["revision"] == revision and _pins(assembly["lock"]["members"]) == {
        k: v for k, v in selected.items() if k != "ghrah"
    }


def prepare_update(
    env: DevEnvironment,
    *,
    expected: str | None,
    resume: dict | None = None,
    dry_run: bool,
) -> dict:
    """在共享源锁内选版、同步和提交，确保并发发布不能改变本次的升级目标。"""
    resolve_operation(env, "update")
    with _lock(env.project_source, shared=True):
        digest = _verify(env.project_source, env.target)
        opts = dict(root=env.mei_root, root_id="ghrah", index=env.project_source, target=env.target)
        selection = preview("update", ["ghrah"], **opts)
        if not selection["compatible"]:
            raise LayoutError("开发源与当前试验实例不兼容")
        selected = _pins(selection["selected"])
        if "ghrah" not in selected:
            raise LayoutError("开发源没有可用于当前试验实例的组合")
        profile = selected["ghrah"]
        if expected is not None and profile["sha256"] != expected:
            raise LayoutError("开发源默认组合与本次指定的组合不同，请重新预览")
        _check_data(env)
        if resume and not env.trial.current.exists():
            from ghrah_toolchain.dev_switch import recover_link

            if dry_run:
                raise LayoutError("开发桌面切换中断，预览不能修复缺失的指针")
            recover_link(env, resume)
        current = RuntimeRefManager(root=env.ghrah_home).resolve("trial")
        if resume and current.version not in (resume["previous"], resume["candidate"]):
            raise LayoutError("当前安装代与切换记录不符")
        assembly = _check_plan(env, current.path)["assembly"]
        before = _pins(assembly["lock"]["members"])
        members = {
            name: {"before": before.get(name), "after": selected.get(name)}
            for name in sorted(before.keys() | (selected.keys() - {"ghrah"}))
            if before.get(name) != selected.get(name)
        }
        plan = selection["plan"]
        if plan["source_sha256"] != digest:
            raise LayoutError("开发源索引与升级计划不符")
        pending = bool(selection["changes"]) or not _matches(assembly, selected, plan["revision"])
        report = dict(
            profile=profile,
            members=members,
            index_sha256=digest,
            previous=current.version,
            status="planned" if pending else "unchanged",
        )
        if dry_run or not pending:
            return report
        if selection["changes"]:
            synced = mei_command(env, "sync", "project", "--select", "ghrah")
            if synced["sources"]["project"]["sha256"] != digest:
                raise LayoutError("开发源同步摘要与升级计划不符")
            apply(
                "update",
                ["ghrah"],
                **opts,
                plan=encode_record(plan),
                operation=f"update-{plan['revision']}-{profile['sha256']}",
            )
    # 上次若只完成了包根提交，本次继续装配。不能仅凭 mei 无变更就判定桌面已经升级。
    with package_store.open_snapshot(env.mei_root) as snapshot:
        _, revision, _ = snapshot.identity()
        if _pins(snapshot.document()["packages"]) != selected:
            raise LayoutError("开发包根不再匹配预览的精确组合")
    if not _release(env, revision).exists():
        assemble_trial(env)
    candidate = _candidate(env)
    if not _matches(_check_plan(env, candidate)["assembly"], selected, revision):
        raise LayoutError("试验组合没有锁定预览中的成员")
    check = run_trial(env, "update", check=True)
    if check["current"] != current.version:
        raise LayoutError("开发桌面安装代已变化，请重新预览")
    return dict(
        report,
        candidate=check["candidate"],
        status="ready" if check["update_available"] else "unchanged",
    )
