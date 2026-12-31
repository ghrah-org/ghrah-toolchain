# SPDX-License-Identifier: Apache-2.0
"""只管理独立的开发桌面，保留原有实例命令的选择规则。"""

import json
import re
import subprocess
import time

from ghrah_toolchain.commands.repo import add_executor_options
from ghrah_toolchain.dev_environment import NotInitializedError, locate, open_environment
from ghrah_toolchain.dev_runtime import run_trial
from ghrah_toolchain.errors import LayoutError, ToolchainError


def register_environment(commands):
    group = commands.add_parser("env", help="初始化和管理持久开发桌面")
    actions = group.add_subparsers(dest="env_action", required=True)
    for action, help_text in (
        ("init", "从已登记的源或本地目录安装，已安装时只检查"),
        ("deploy", "从当前组件制包、发布到本地源并升级开发桌面"),
        ("publish", "从当前组件制包并发布到本地源，保留当前桌面"),
        ("update", "从本地源升级开发桌面，保留原来的启停状态"),
        ("start", "后台启动并等待桌面就绪"),
        ("status", "查看环境、安装代和桌面地址"),
        ("stop", "停止开发桌面并保留环境"),
    ):
        cmd = actions.add_parser(action, help=help_text, description=help_text)
        selector = cmd.add_mutually_exclusive_group()
        selector.add_argument("--env", help="开发环境名称，默认为 default")
        selector.add_argument("--env-dir", help="外置开发环境的绝对目录")
        if action == "init":
            source = cmd.add_mutually_exclusive_group()
            source.add_argument("--from-source", help="从已登记的签名源导入指定开发组合")
            cmd.add_argument("--profile-sha256", help="与 --from-source 一起指定完整组合摘要")
            source.add_argument("--from-repo", help="首次导入的本地累计目录源")
            source.add_argument(
                "--from-github", action="store_true", help="从签名主线建源并预热构建缓存"
            )
            cmd.add_argument("--wheels", help="首次导入的离线 wheel 目录")
            cmd.add_argument("--builder", help="可选，保存受信发行仓路径，供后续制包使用")
        if action in {"publish", "deploy"}:
            cmd.add_argument("--component", help="组件根目录或配方，默认从当前目录识别")
            cmd.add_argument(
                "--package", action="append", default=[], help="只构建指定成员，可重复"
            )
            cmd.add_argument("--builder", help="本次使用的受信发行仓，默认读取环境配置")
            add_executor_options(cmd)
        if action == "update":
            cmd.add_argument("--profile-sha256", help="要求当前源仍选中这份组合")
        if action in {"publish", "deploy", "update"}:
            cmd.add_argument("--dry-run", action="store_true", help="只预览，不制包、发布或升级")
        cmd.add_argument("--json", action="store_true")
        cmd.set_defaults(func=_command)


def _status(env):
    result = dict(root=str(env.root), name=env.name, id=env.id.hex, target=env.target)
    if not env.trial.current.exists() and not env.trial.current.is_symlink():
        return dict(result, state="incomplete")
    status = run_trial(env, "status")
    installation = status["installation"]
    generation = installation.get("generation")
    result.update(state=status["state"], generation=generation)
    if installation["state"] != "ready":
        result["state"] = "incomplete"
    if status.get("log"):
        result["log"] = status["log"]
    if result["state"] in {"starting", "running", "stopping"}:
        result["pid"] = status.get("pid")
    url = status.get("addresses", {}).get("observer")
    if (
        result["state"] == "running"
        and status.get("init", {}).get("live")
        and status.get("generation") == generation
        and url
        and re.fullmatch(r"http://127\.0\.0\.1:[0-9]+", url)
    ):
        result["desktop"] = url + "/desktop"
    return result


def _manage(args):
    location = locate(name=args.env, directory=args.env_dir)
    action = args.env_action
    if action == "init":
        from ghrah_toolchain.dev_init import initialize

        if args.from_source is not None:
            from ghrah_toolchain.dev_source import initialize_remote

            if args.wheels is not None:
                raise LayoutError("--from-source 不接受额外的 --wheels")
            env, selected = initialize_remote(
                location, args.from_source, args.profile_sha256, args.builder
            )
            return dict(_status(env), **selected)
        if args.profile_sha256 is not None:
            raise LayoutError("--profile-sha256 需要 --from-source")
        env = initialize(
            location,
            source=args.from_repo,
            wheels=args.wheels,
            builder=args.builder,
            from_github=args.from_github,
        )
    else:
        try:
            env = open_environment(location)
        except NotInitializedError:
            if action != "status":
                raise
            return dict(root=str(location.root), name=location.name, state="uninitialized")
    from ghrah_toolchain import dev_switch
    from ghrah_toolchain.dev_init import _lock

    if action in {"status", "init"}:
        state = _status(env)
        if intent := dev_switch.pending(env):
            state["pending_update"] = intent
        return state
    with _lock(env.root):
        state = _status(env)
        intent = dev_switch.pending(env)
        if action == "stop":
            if intent:
                dev_switch.record(env, dict(intent, running=False))
            if state["state"] != "incomplete":
                run_trial(env, "stop")
            return _status(env)
        if state["state"] == "incomplete" and not (intent and action == "update"):
            raise LayoutError(f"开发桌面安装未完成，请检查后重试初始化: {env.root}")
        if action in {"publish", "deploy", "update"}:
            return _deploy(env, args, state, intent)
        return _start(env, state)


def _start(env, state):
    if state.get("desktop"):
        return state
    if state["state"] not in {"starting", "running"}:
        run_trial(env, "start")
    deadline = time.monotonic() + 45
    while time.monotonic() < deadline:
        state = _status(env)
        if state.get("desktop"):
            return state
        if state["state"] not in {"starting", "running"}:
            raise LayoutError(f"开发桌面启动失败，请检查日志: {env.trial.root / 'logs'}")
        time.sleep(0.25)
    raise LayoutError("尚未取得桌面地址，请用相同环境的 env status 检查后台状态")


def _switch(env, report, *, restart=False):
    state = _status(env)
    if state["state"] not in {"running", "stopped"} or state["generation"] != report["previous"]:
        raise LayoutError("开发桌面状态已变化或尚未稳定，请稍后重试 update")
    running = state["state"] == "running"
    if running:
        run_trial(env, "stop")
    try:
        result = run_trial(env, "update")
    except ToolchainError, OSError, subprocess.SubprocessError:
        if running:
            old = _status(env)
            if old.get("generation") == report["previous"] and old["state"] == "stopped":
                _start(env, old)
        raise
    if result["generation"] != report["candidate"]:
        raise LayoutError("实际安装代与预检结果不符，请检查开发桌面")
    state = _status(env)
    if running or restart:
        state = _start(env, state)
    if state.get("generation") != report["candidate"]:
        raise LayoutError("目标安装代未生效，请检查开发桌面")
    report["status"] = "updated"
    return state


def _deploy(env, args, state, intent=None):
    from mei.package_contract import IDENTITY

    from ghrah_toolchain import dev_switch
    from ghrah_toolchain.dev_deploy import prepare_update, publish

    if "development_revision" not in IDENTITY:
        raise LayoutError("当前 mei 不支持开发修订，请使用开发版管理工具")
    result = {"source": str(env.project_source)}
    expected = getattr(args, "profile_sha256", None)
    if intent and args.env_action == "update":
        if expected is not None and expected != intent["profile_sha256"]:
            raise LayoutError("指定组合与未完成的切换记录不符")
        expected = intent["profile_sha256"]
    if args.env_action != "update":
        # 坏候选回退后，允许在已重新就绪的旧代上发布修复；失败或预览保留原记录。
        if intent and not (state.get("desktop") and state["generation"] == intent["previous"]):
            raise LayoutError(f"请先续办 update --profile-sha256 {intent['profile_sha256']}")
        receipt = publish(
            env,
            component=args.component,
            builder=args.builder,
            packages=args.package,
            lxc_exec=args.lxc_exec,
            wxc_exec=args.wxc_exec,
            dry_run=args.dry_run,
        )
        result["publication"] = receipt
        if intent and not args.dry_run and receipt["profile"]["sha256"] != intent["profile_sha256"]:
            (env.root / dev_switch.MARKER).unlink()
            intent = None
        if args.dry_run or args.env_action == "publish":
            return dict(state, **result)
        expected = receipt["profile"]["sha256"]
    try:
        report = prepare_update(env, expected=expected, dry_run=args.dry_run, resume=intent)
        if report["status"] == "ready":
            restart = state["state"] == "running" or bool(intent and intent["running"])
            if intent and report["candidate"] != intent["candidate"]:
                raise LayoutError("候选安装代与切换记录不符")
            dev_switch.record(
                env,
                dict(
                    previous=report["previous"],
                    candidate=report["candidate"],
                    profile_sha256=report["profile"]["sha256"],
                    running=restart,
                ),
            )
            state = _switch(env, report, restart=restart)
            (env.root / dev_switch.MARKER).unlink()
        elif intent and not args.dry_run:
            state = _status(env)
            if state.get("generation") != intent["candidate"]:
                raise LayoutError("目标安装代与切换记录不符")
            if intent["running"]:
                state = _start(env, state)
            (env.root / dev_switch.MARKER).unlink()
    except (ToolchainError, OSError, subprocess.SubprocessError) as exc:
        if "publication" not in result:
            raise
        error = LayoutError(
            f"本地源已有组合 {expected}，桌面升级未完成。请检查状态后用 "
            f"update --profile-sha256 {expected} 重试。{exc}"
        )
        error.detail = result
        raise error from exc
    return dict(state, **result, update=report)


def _changes(result):
    if "source" not in result:
        return
    from mei.entity.revision import revision_text

    print(f"本地源 {result['source']}")
    labels = {"planned": "预览", "published": "已发布", "unchanged": "无变化", "updated": "已升级"}
    for key, name in (("publication", "制包发布"), ("update", "开发桌面")):
        if key not in result:
            continue
        report = result[key]
        print(f"{name} · {labels[report['status']]}  ghrah r{revision_text(report['profile'])}")
        for member, item in report["members"].items():
            old = "无" if not item["before"] else "r" + revision_text(item["before"])
            new = "无" if not item["after"] else "r" + revision_text(item["after"])
            note = f"（配方 r{item['recipe_revision']}）" if "recipe_revision" in item else ""
            print(f"  {member}  {old} → {new}{note}")
        if key == "publication" and report["status"] == "planned":
            print("仅估算开发修订，未制包、发布或切换桌面")
        elif len({"publication", "update"} & result.keys()) == 1:
            print(f"组合 {report['profile']['sha256']}")


def _command(args):
    result = _manage(args)
    if args.json:
        print(json.dumps(dict(schema=1, scope="env", data=result), ensure_ascii=False))
    else:
        label = {
            "uninitialized": "尚未初始化",
            "incomplete": "安装未完成",
            "stopped": "已停止",
            "starting": "正在启动",
            "stopping": "正在停止",
            "running": "运行中",
            "failed": "启动或运行失败",
        }.get(result["state"], result["state"])
        _changes(result)
        print(f"[{result['name'] or '外置环境'}] {label}  {result['root']}")
        if intent := result.get("pending_update"):
            print(f"待续办 update --profile-sha256 {intent['profile_sha256']}")
        if result.get("generation"):
            print(f"安装代 {result['generation']}")
        if result.get("desktop"):
            print(result["desktop"])
        if result.get("log") and result["state"] == "failed":
            print(f"日志 {result['log']}")
    return 0
