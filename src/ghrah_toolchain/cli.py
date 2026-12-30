# SPDX-FileCopyrightText: 2026 chenxya <chenxya@ghrah.org>
#
# # SPDX-License-Identifier: Apache-2.0

"""ghrah 命令入口；工具链通过子进程与数据契约管理独立的运行时。"""

from __future__ import annotations

import argparse
import json
import logging
import subprocess
import sys
from pathlib import Path

from mei import cli as mei_cli

from ghrah_toolchain import __version__
from ghrah_toolchain.errors import RuntimeRefError, ToolchainError
from ghrah_toolchain.layout import (
    BootToml,
    DistroLayout,
    DistroToml,
    ghrah_root,
    list_distros,
    resolve_distro_root,
)
from ghrah_toolchain.runtime_ref import RefSource, RuntimeRefManager

logger = logging.getLogger(__name__)


def _default_distro(boot: BootToml) -> str:
    if boot.default and "/" in boot.default:
        return boot.default.split("/", 1)[0]
    return ""


def _short(commit: str | None) -> str:
    return commit[:7] if commit else "-"


def _state_text(state: str) -> str:
    return {
        "starting": "正在启动（尚未确认启动成功）",
        "running": "运行中（启动时检查已通过）",
        "stopping": "正在停止",
        "stopped": "已停止",
        "failed": "启动或运行失败",
        "legacy": "使用旧版方式启动，请先检查运行情况",
    }.get(state, state)


def _cmd_distro_list(args: argparse.Namespace) -> int:
    """仅列出实例和正式安装代，不展开旧产物目录。"""
    if args.json:
        return _cmd_list(args)
    from ghrah_toolchain.instances import instance_status

    default = _default_distro(BootToml.load())
    names = list_distros()
    if not names:
        print("尚未安装任何实例。可用 ghrah install NAME --release PATH 安装。")
    for name in names:
        layout = DistroLayout(resolve_distro_root(name))
        print(f"[{name}]{'（默认实例）' if name == default else ''}")
        print(f"  状态: {_state_text(instance_status(name)['state'])}")
        try:
            current = RuntimeRefManager().resolve(name)
            print(f"  当前使用: {current.version}（{_short(current.commit)}）")
        except RuntimeRefError as exc:
            print(f"  安装不可用: {exc}")
        print(f"  安装代目录: {', '.join(layout.list_generations()) or '无'}")
    return 0


def _cmd_distribution_packages(args: argparse.Namespace) -> int:
    from ghrah_toolchain.distribution_packages import assemble_release, pack_release

    if args.subcommand == "pack":
        result = pack_release(
            Path(args.release),
            Path(args.out),
            args.revision,
            rolling=args.rolling,
            profile_revision=args.profile_revision,
            development_revision=args.development_revision,
        )
    else:
        result = assemble_release(
            Path(args.root),
            args.profile,
            Path(args.out),
            layout=Path(args.layout) if args.layout else None,
            requirements=Path(args.requirements) if args.requirements else None,
            revision=args.revision,
        )
    if args.json:
        _print_result(result)
    else:
        print(f"{result['id']}  {len(result['packages'])} 份归档  → {result['out']}")
    return 0


def _cmd_install_release(args: argparse.Namespace, *, update: bool) -> int:
    from ghrah_toolchain.init_generation import install_release

    name = _instance_name(args)
    result = install_release(
        DistroLayout(resolve_distro_root(name)),
        Path(args.release),
        update=update,
        requirements=Path(args.requirements) if args.requirements else None,
        check=getattr(args, "check", False),
    )
    if args.json or getattr(args, "check", False):
        _print_result(result)
    else:
        print(f"[{name}] 已选择安装代 {result['generation']}，使用 ghrah distro start 启动")
    return 0


def _cmd_install(args: argparse.Namespace) -> int:
    """安装已构建的正式发行版。"""
    return _cmd_install_release(args, update=False)


def _pin_label(pin: dict | None) -> str:
    if pin is None:
        return "无"
    revision = str(pin["revision"])
    if "development_revision" in pin:
        from mei.entity.revision import revision_text

        revision = revision_text(pin)
    return f"{pin['version']} r{revision}"


def _cmd_local_update(args: argparse.Namespace) -> int:
    from ghrah_toolchain.local_update import local_update

    if (
        args.from_repo is not None
        or args.profile_sha256 is not None
        or args.baseline_repo is not None
        or args.return_to_release
    ):
        from ghrah_toolchain.commands.repo import update_from_repo

        result = update_from_repo(_instance_name(args), args)
    else:
        result = local_update(
            _instance_name(args),
            plan=Path(args.plan) if args.plan else None,
            indexes=[Path(p) for p in args.index or []],
            operation=args.operation,
            confirm=args.confirm,
            recover=args.recover,
        )
    if args.json:
        _print_result(result)
    else:
        print(
            f"[{result['name']}] {result['state']}  "
            f"{result['baseline']['generation']} → {result['candidate']['generation']}"
        )
        if "transition" in result:
            transition = result["transition"]
            action = "回到正式组合" if transition["return_to_release"] else "跨源升级"
            print(f"{action}  {transition['baseline']} → {transition['candidate']}")
        for change in result["changes"]:
            before, after = _pin_label(change["before"]), _pin_label(change["after"])
            print(f"  {change['id']}  {before} → {after}")
        print(
            f"变化归档 {result['changed_archive_bytes']} 字节，"
            f"停机快照预计 {result['space_bytes']['data_copy']} 字节"
        )
    return 0


def _cmd_runtime_update(args: argparse.Namespace) -> int:
    """更新已停止实例：默认从源码构建正式发行版后安装，也可直接安装已构建发布目录。"""
    name = _instance_name(args)
    build_flags = (
        args.repo,
        args.ref,
        args.distribution_manifest,
        args.out,
        args.fetch,
        args.no_cache,
        args.cache_dir,
    )
    if args.release:
        if any(build_flags):
            raise ToolchainError("--release 不能与 --repo/--ref/--out 等源码构建参数同时使用")
        return _cmd_install_release(args, update=True)
    from ghrah_toolchain.instance_update import update_from_source

    result = update_from_source(
        name,
        repo=args.repo,
        ref=args.ref,
        distribution_manifest=args.distribution_manifest,
        out=args.out,
        requirements=args.requirements,
        check=args.check,
        fetch=args.fetch,
        cache_dir=args.cache_dir,
        no_cache=args.no_cache,
    )
    if args.json or args.check:
        _print_result(result)
    else:
        print(
            f"[{name}] 已使用 {_short(result['commit'])} 构建并选择安装代 "
            f"{result['generation']}，使用 ghrah distro start 启动"
        )
    return 0


def _cmd_build(args: argparse.Namespace) -> int:
    """从固定提交构建并验证组件或发行版。"""
    if args.distribution_manifest is None:
        return mei_cli.execute(args)
    if args.input:
        raise ToolchainError("--input 仅用于单组件构建")
    repo, commit = mei_cli.build_source(args)
    from ghrah_toolchain.distribution_build import build_distribution

    out_dir = Path(args.out).expanduser()
    cache = (
        None
        if args.no_cache
        else Path(args.cache_dir).expanduser()
        if args.cache_dir
        else ghrah_root() / ".cache" / "component-build-v1"
    )
    plan = build_distribution(repo, commit, args.distribution_manifest, out_dir, cache_dir=cache)
    print(f"发行版构建完成: {plan['id']} {plan['version']} → {out_dir / 'runtime-plan.json'}")
    print(f"增量构建回执: {out_dir / 'build-receipt.json'}")
    return 0


def _cmd_boot(args: argparse.Namespace) -> int:
    """通过同一具名管理会话启动当前代或正式恢复代。"""
    if args.restore_snapshot and args.ref != "last-good":
        raise ToolchainError("--restore-snapshot 需配合 --ref last-good")
    if args.ref and not args.foreground:
        raise ToolchainError("恢复启动需显式使用 --foreground")
    from ghrah_toolchain.instances import start_instance

    result = start_instance(
        _instance_name(args),
        foreground=args.foreground,
        version=args.version,
        ref=args.ref,
        restore_snapshot=args.restore_snapshot,
        yes=args.yes,
    )
    if isinstance(result, dict):
        _print_state(result, args.json)
        return 0
    return result


def _cmd_stop(args: argparse.Namespace) -> int:
    """请求会话监督者停止，等待 Init 确认关闭。"""
    from ghrah_toolchain.instances import stop_instance

    name = _instance_name(args)
    code = stop_instance(name, timeout=args.timeout)
    if code == 0:
        print(f"[{name}] 已停止")
    return code


def _instance_name(args: argparse.Namespace) -> str:
    positional = getattr(args, "name", None)
    optional = getattr(args, "distro", None)
    if positional and optional and positional != optional:
        raise ToolchainError("命令中的实例名与 --distro 指定的实例名不同，请保持一致")
    name = positional or optional or _default_distro(BootToml.load())
    if not name:
        raise ToolchainError("未指定实例名称，且未配置默认实例")
    resolve_distro_root(name)
    return name


def _print_state(state: dict, as_json: bool) -> None:
    if as_json:
        print(json.dumps({"schema": 1, "scope": "user", "data": state}, ensure_ascii=False))
    else:
        print(
            f"[{state['name']}] {_state_text(state['state'])}（进程编号: {state.get('pid', '-')}）"
        )
        if state.get("log"):
            print(f"日志: {state['log']}；使用 ghrah logs {state['name']} 查看")


def _cmd_list(args: argparse.Namespace) -> int:
    from ghrah_toolchain.instances import list_instances

    states = list_instances()
    if args.json:
        print(json.dumps({"schema": 1, "scope": "user", "data": states}, ensure_ascii=False))
    else:
        for state in states:
            _print_state(state, False)
    return 0


def _cmd_logs(args: argparse.Namespace) -> int:
    from ghrah_toolchain.instances import read_logs

    if args.tail < 0:
        raise ToolchainError("--tail 不能为负数")
    name = _instance_name(args)
    if args.follow:
        from ghrah_toolchain.instances import follow_logs

        try:
            for chunk in follow_logs(name, tail=args.tail):
                print(chunk, end="", flush=True)
        except KeyboardInterrupt:
            pass
    else:
        print(read_logs(name, tail=args.tail), end="")
    return 0


def _print_result(data: dict, scope: str = "user") -> None:
    print(
        json.dumps(
            {"schema": 1, "scope": scope, "data": data, "diagnostics": []}, ensure_ascii=False
        )
    )


def _cmd_service(args: argparse.Namespace) -> int:
    from ghrah_toolchain.instances import instance_status
    from ghrah_toolchain.layout import resolve_distro_root
    from ghrah_toolchain.service_control import request_service

    name = _instance_name(args)
    state = instance_status(name)
    if state["state"] != "running":
        raise ToolchainError(f"[{name}] 实例未运行")
    endpoint = state.get("init", {}).get("control_socket")
    if not isinstance(endpoint, str):
        raise ToolchainError(f"[{name}] 运行记录没有服务管理套接字")
    service = getattr(args, "service_id", None)
    try:
        result = request_service(
            endpoint, args.service_action, service, instance_root=resolve_distro_root(name)
        )
    except (ValueError, OSError, ToolchainError) as exc:
        raise ToolchainError(f"[{name}] {service + ': ' if service else ''}{exc}") from exc
    if args.json:
        _print_result({"instance": name, "service": service, "result": result})
    else:
        print(f"[{name}] {service or '服务状态'}")
        print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def _cmd_status(args: argparse.Namespace) -> int:
    from ghrah_toolchain.instances import instance_status

    name = _instance_name(args)
    state = instance_status(name, live=True)
    from ghrah_toolchain.init_generation import require_formal_generation

    try:
        entry = RuntimeRefManager().resolve(name)
        require_formal_generation(entry.path)
        state["installation"] = {
            "state": "ready",
            "generation": entry.version,
            "commit": entry.commit,
        }
    except (ToolchainError, OSError) as exc:
        state["installation"] = {"state": "incomplete", "error": str(exc)}
    addresses = {
        "observer": item["details"]["observer_url"]
        for item in state.get("init", {}).get("services", {}).values()
        if item.get("details", {}).get("observer_url")
    }
    state["addresses"] = addresses
    state["health"] = "not-probed"
    if args.json:
        _print_result(state)
    else:
        _print_state(state, False)
        installation = state["installation"]
        if installation["state"] == "ready":
            print(f"安装版本: {installation['generation']}（源码提交: {installation['commit']}）")
        else:
            print(f"安装不完整: {installation['error']}")
        if "observer" in addresses:
            print(f"Observer: {addresses['observer']}")
        if state.get("error"):
            print(f"最近错误: {state['error']}")
    return 0


def _cmd_restart(args: argparse.Namespace) -> int:
    from ghrah_toolchain.instances import start_instance, stop_instance

    name = _instance_name(args)
    from ghrah_toolchain.boot import resolve_boot_target
    from ghrah_toolchain.init_generation import require_formal_generation

    # 先确定目标可由当前工具链引导。停止后按原代号复核，禁止误启另一代。
    target = resolve_boot_target(name, None)
    require_formal_generation(target.tree)
    stop_instance(name, timeout=args.timeout)
    _print_state(start_instance(name, version=target.version), args.json)
    return 0


def _cmd_config(args: argparse.Namespace) -> int:
    from ghrah_toolchain.user_config import config_view, set_config

    name = _instance_name(args) if args.config_scope == "distro" else None
    scope = "user" if name else "toolchain"
    effective_labels = {
        "next-command": "下次运行命令时生效",
        "next-install-or-update": "下次安装或更新时生效",
        "next-update": "下次更新时生效",
        "next-start": "下次启动时生效",
    }
    if args.config_action == "set":
        item = set_config(args.key, args.value, name=name)
        if args.json:
            _print_result({args.key: item}, scope)
        else:
            print(f"已设置 {args.key} = {item['value']}（{effective_labels[item['effective']]}）")
        return 0
    values = config_view(name)
    if args.config_action == "get":
        if args.key not in values:
            raise ToolchainError(f"不支持的配置键: {args.key}")
        values = {args.key: values[args.key]}
    if args.json:
        _print_result(values, scope)
    else:
        for key, item in values.items():
            print(
                f"{key} = {json.dumps(item['value'], ensure_ascii=False)} "
                f"（来源: {'默认值' if item['source'] == 'default' else item['source']}；"
                f"{effective_labels[item['effective']]}）"
            )
    return 0


def _cmd_default(args: argparse.Namespace) -> int:
    from ghrah_toolchain.instances import _locked

    name = _instance_name(args)
    with _locked(resolve_distro_root(name)):
        with _locked(ghrah_root()):
            entry = RuntimeRefManager().resolve(name)
            from ghrah_toolchain.init_generation import require_formal_generation

            require_formal_generation(entry.path)
            boot = BootToml.load()
            boot.default = entry.label
            boot.save()
    print(f"默认实例: {name}（{entry.label}）")
    return 0


def _cmd_self_status(args: argparse.Namespace) -> int:
    import importlib.metadata

    data = {
        "version": __version__,
        "python": sys.executable,
        "prefix": sys.prefix,
        "home": str(ghrah_root()),
        "config": str(ghrah_root() / "config.toml"),
        "installation": str(importlib.metadata.distribution("ghrah-toolchain").locate_file("")),
    }
    if args.json:
        _print_result(data, "toolchain")
    else:
        labels = {
            "version": "工具链版本",
            "python": "Python 解释器",
            "prefix": "Python 环境目录",
            "home": "实例安装目录",
            "config": "工具链配置文件",
            "installation": "工具链安装位置",
        }
        for key, value in data.items():
            print(f"{labels[key]}: {value}")
    return 0


def _cmd_doctor(args: argparse.Namespace) -> int:
    """诊断：安装域布局、boot.toml、各发行版 current commit / last_good / 落后。"""
    del args
    boot = BootToml.load()
    print(f"ghrah-toolchain {__version__}")
    import shutil

    print(
        "源码构建依赖: "
        + ", ".join(f"{tool}={shutil.which(tool) or '缺失'}" for tool in ("git", "uv", "pnpm"))
    )
    print(f"默认启动项: {boot.default or '未设置'}")
    print(f"备用启动项: {boot.fallback or '未设置'}")
    print(f"上次成功启动: {boot.last_good or '无记录'}")
    manager = RuntimeRefManager()
    for distro in list_distros():
        layout = DistroLayout(root=resolve_distro_root(distro))
        distro_toml = DistroToml.load(layout.root)
        commit: str | None = None
        try:
            entry = manager.resolve(distro)
            current_target = str(entry.path)
            commit = entry.commit
        except (RuntimeRefError, OSError, RuntimeError) as exc:
            current_target = f"不可用（{exc}）"
        behind = "无法确定要使用的源码提交"
        try:
            repo = manager._resolve_repo(layout.root, distro_toml)
            candidate = manager._resolve_candidate(
                RefSource(kind="commit", value="HEAD"), fetch=False, repo=repo
            )
            behind = (
                "与所选源码提交相同"
                if (commit is not None and candidate == commit)
                else (f"与所选源码提交不同（{candidate[:7]}）")
            )
        except RuntimeRefError:
            pass
        identity_note = ""
        if commit is None:
            identity_note = "（无法确定已安装版本的源码提交，建议重新安装）"
        print(
            f"[{distro}]\n"
            f"  安装代目录: {', '.join(layout.list_generations()) or '无'}\n"
            f"  当前安装位置: {current_target}\n"
            f"  源码提交: {_short(commit)}{identity_note}\n"
            f"  更新检查（未同步远程源码）: {behind}\n"
        )
    return 0


# ── 命令行装配 ───────────────────────────────────────────────


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ghrah",
        description="ghrah 工具链：检查配置、构建源码、安装和管理实例",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="显示详细调试日志（放在子命令之前，如 ghrah -v status）",
    )
    subparsers = parser.add_subparsers(dest="command")

    for command in ("check", "metadata"):
        manifest = subparsers.add_parser(command, help="离线检查或查看清单")
        source = mei_cli.add_manifest_options(manifest)
        source.add_argument(
            "--distribution-manifest", type=Path, help="发行版源清单 Schema 4（兼容 3）"
        )
        manifest.set_defaults(func=mei_cli.execute, mei_action=command)

    from ghrah_toolchain.commands.ability import register_ability
    from ghrah_toolchain.commands.environment import register_environment
    from ghrah_toolchain.commands.repo import register_repo
    from ghrah_toolchain.commands.user import register_user_commands

    register_ability(subparsers)
    register_repo(subparsers)
    register_environment(subparsers)

    component = subparsers.add_parser("component", help="组件开发工具")
    component_commands = component.add_subparsers(dest="component_command", required=True)
    mei_cli.register_projects(component_commands)
    mei_cli.register_package_commands(component_commands)
    mei_cli.register_protocol(component_commands)

    register_user_commands(
        subparsers,
        {
            "packages": _cmd_distribution_packages,
            "install": _cmd_install,
            "update": _cmd_runtime_update,
            "local-update": _cmd_local_update,
            "start": _cmd_boot,
            "stop": _cmd_stop,
            "restart": _cmd_restart,
            "status": _cmd_status,
            "service": _cmd_service,
            "list": _cmd_distro_list,
            "logs": _cmd_logs,
            "config": _cmd_config,
            "default": _cmd_default,
            "self_status": _cmd_self_status,
            "doctor": _cmd_doctor,
        },
    )

    build = subparsers.add_parser("build", help="从源码构建 Python 和前端安装包")
    build_source = mei_cli.add_build_options(build)
    build_source.add_argument("--distribution-manifest", help="所选提交中相对仓根的发行版 TOML")
    build_cache = build.add_mutually_exclusive_group()
    build_cache.add_argument("--cache-dir", help="发行版的本地组件制品缓存")
    build_cache.add_argument("--no-cache", action="store_true", help="发行版强制全量构建")
    build.set_defaults(func=_cmd_build, mei_action="build")

    return parser


def _service_argv(argv: list[str]) -> list[str]:
    # 整实例命令允许实例名 service，后面的选项仍归原命令解析。
    prefix = next((index for index, arg in enumerate(argv) if arg not in ("-v", "--verbose")), 0)
    command = argv[prefix:]
    if len(command) >= 3 and command[0] == "distro" and command[2] == "service":
        target = command[1]
        whole = target in {
            "pack",
            "assemble",
            "install",
            "create",
            "update",
            "local-update",
            "start",
            "stop",
            "restart",
            "status",
            "logs",
            "list",
            "ps",
            "config",
            "default",
        }
        if not whole or (len(command) > 3 and not command[3].startswith("-")):
            return [*argv[:prefix], "service", f"--instance={target}", *command[3:]]
    return argv


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(_service_argv(sys.argv[1:] if argv is None else argv))
    logging.basicConfig(
        level=logging.DEBUG if getattr(args, "verbose", False) else logging.WARNING,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    )
    if getattr(args, "func", None) is None:
        parser.print_help()
        return 2
    try:
        if args.command in {"check", "metadata", "build", "component"}:
            from ghrah_toolchain.service import verify_contract

            verify_contract()
        # 显式 config 命令不依赖已有偏好，错误配置仍能逐键修正。
        if args.command not in {"env", "ability"} and getattr(args, "config_action", None) is None:
            from ghrah_toolchain.user_config import config_view

            preferences = config_view()
            if hasattr(args, "json") and not args.json:
                args.json = preferences["self.output"]["value"] == "json"
            if hasattr(args, "tail") and args.tail is None:
                args.tail = preferences["self.log_tail"]["value"]
        return args.func(args)
    except (ToolchainError, OSError, ValueError, subprocess.SubprocessError) as e:
        if getattr(args, "json", False):
            print(
                json.dumps(
                    {
                        "schema": 1,
                        "scope": (
                            mei_cli.manifest_scope(args)
                            if args.command in {"check", "metadata"}
                            else "toolchain"
                            if args.command == "self"
                            else args.command
                            if args.command in {"repo", "env"}
                            else "user"
                        ),
                        "data": getattr(e, "detail", None),
                        "diagnostics": [str(e)],
                    },
                    ensure_ascii=False,
                )
            )
        else:
            print(f"[错误] {e}", file=sys.stderr)
        return getattr(e, "exit_code", 1)


if __name__ == "__main__":
    sys.exit(main())
