# SPDX-License-Identifier: Apache-2.0
"""已安装实例和 CLI 自身的用户入口。"""

from __future__ import annotations

from argparse import SUPPRESS


def _target(parser):
    parser.add_argument("name", nargs="?", help="实例名（省略时使用已配置的默认实例）")
    parser.add_argument("--distro", help="实例名（兼容参数）")


def _json(parser):
    parser.add_argument("--json", action="store_true", help="以 JSON 格式输出，便于脚本读取")


def _install(parser):
    _target(parser)
    _json(parser)
    parser.add_argument("--release", required=True, help="带正式运行描述的已构建发行版目录")
    parser.add_argument("--requirements", help="发布代的锁定 Python 依赖清单")


def _update(parser):
    _target(parser)
    _json(parser)
    parser.add_argument("--release", help="已构建的发行版目录；省略时从源码构建后再安装")
    parser.add_argument("--requirements", help="发布代的锁定 Python 依赖清单")
    parser.add_argument(
        "--repo",
        help=(
            "源码仓路径；省略时依次取 GHRAH_MONOREPO_ROOT、distro.repo.path/url、当前目录，"
            "都没有时在当前目录的一级子目录里找含所选清单的 Git 仓并写回实例配置"
        ),
    )
    parser.add_argument(
        "--ref",
        "--source",
        dest="ref",
        help="要构建的源码版本：分支、标签、提交编号或 HEAD（默认 HEAD）",
    )
    parser.add_argument(
        "--distribution-manifest",
        help="所选提交中相对仓根的发行版 TOML（默认 examples/ghrah/distribution.toml）",
    )
    parser.add_argument(
        "--out", help="构建交付目录（默认 <GHRAH_HOME>/.cache/update-build-v1/<实例>/<提交前7位>）"
    )
    build_cache = parser.add_mutually_exclusive_group()
    build_cache.add_argument("--cache-dir", help="新版发行版的本地组件制品缓存")
    build_cache.add_argument("--no-cache", action="store_true", help="强制全量构建")
    parser.add_argument("--fetch", action="store_true", help="构建前执行 git fetch --all")
    parser.add_argument(
        "--check", action="store_true", help="只比较候选源码提交与当前安装代，不构建、不切换"
    )


def _start(parser):
    _target(parser)
    _json(parser)
    parser.add_argument("--foreground", action="store_true", help="在当前终端运行并显示日志")
    parser.add_argument("--version", help="要启动的版本，必须与当前已选用的安装版本一致")
    parser.add_argument(
        "--ref", choices=["last-good"], help="使用上次成功启动的版本（需加 --foreground）"
    )
    parser.add_argument(
        "--restore-snapshot", action="store_true", help="恢复最近的数据备份，会丢失备份之后的改动"
    )
    parser.add_argument("--yes", action="store_true", help="确认恢复数据备份，不再询问")


def _stop(parser):
    _target(parser)
    parser.add_argument("--timeout", type=float, default=15.0, help="等待停止的秒数（默认 15）")


def _restart(parser):
    _stop(parser)
    _json(parser)


def _status(parser):
    _target(parser)
    _json(parser)


def _logs(parser):
    _target(parser)
    parser.add_argument(
        "--tail", type=int, help="显示日志末尾的行数（默认读取 self.log_tail，初始为 100）"
    )
    parser.add_argument(
        "--follow", "-f", action="store_true", help="持续显示新日志；Ctrl+C 结束查看，服务继续运行"
    )


def _config(parser, *, scope, handler):
    subs = parser.add_subparsers(dest="config_action", required=True)
    for action in ("get", "set", "show"):
        sub = subs.add_parser(action)
        if scope == "distro":
            _target(sub)
        if action != "show":
            sub.add_argument("key", help="配置项名称，例如 data.snapshot_keep 或 self.output")
        if action == "set":
            sub.add_argument("value", help="要保存的值；整数直接填写，布尔值使用 true/false")
        _json(sub)
        sub.set_defaults(func=handler, config_scope=scope)


def register_user_commands(subparsers, handlers):
    distro = subparsers.add_parser("distro", help="已安装实例：安装、更新、启停、配置、状态和日志")
    grouped = distro.add_subparsers(dest="subcommand", required=True)
    local = grouped.add_parser("local-update", help="用本地包接管、更新或恢复已有桌面")
    _target(local)
    _json(local)
    local.add_argument("--plan", help="已核验的发行端 runtime-plan.json，省略操作号时只预览")
    local.add_argument("--index", action="append", help="可信目录源，可重复。默认使用 mei 的活动源")
    local.add_argument("--from-repo", help="按名读取本地目录源，须同时指定 --profile-sha256")
    local.add_argument("--baseline-repo", help="跨源升级时用于独立重放当前代的目录源名")
    local.add_argument(
        "--return-to-release",
        action="store_true",
        help="显式回到同基线正式组合或等价低号组合，须同时指定两个目录源和目标摘要",
    )
    local.add_argument("--profile-sha256", help="锁定本次升级的完整组合包摘要")
    local.add_argument("--operation", help="本地操作号。单独指定可查询进度")
    action = local.add_mutually_exclusive_group()
    action.add_argument("--confirm", action="store_true", help="宿主验收后确认已就绪的候选")
    action.add_argument("--recover", action="store_true", help="取消切换或恢复并检查旧代服务")
    local.set_defaults(func=handlers["local-update"])
    pack = grouped.add_parser("pack", help="从已构建的发行版生成组件包和组合包")
    pack.add_argument("--release", required=True)
    pack.add_argument("--revision", type=int, default=1, help="本批次的包修订号")
    pack.add_argument("--profile-revision", type=int, help="仅组合包的修订号，默认同本批次")
    pack.add_argument(
        "--development-revision", type=int, metavar="N", help="在组合包基线修订上附加开发序号"
    )
    pack.add_argument(
        "--rolling",
        action="append",
        default=[],
        metavar="ID@RANGE",
        help="允许成员在指定 SemVer 范围滚动，可重复。其余成员保持固定",
    )
    assemble = grouped.add_parser("assemble", help="从外部 mei 实例的组合包还原发行版")
    assemble.add_argument("profile", help="已安装的发行版组合包 ID")
    assemble.add_argument("--root", required=True, help="mei 离线实例目录")
    assemble.add_argument("--layout", help="从包快照装配的 packages.toml")
    assemble.add_argument("--requirements", help="装配所需的精确 Python 依赖锁")
    assemble.add_argument("--revision", type=int, help="指定仍保留的安装库修订")
    for parser in (pack, assemble):
        parser.add_argument("--out", required=True)
        _json(parser)
        parser.set_defaults(func=handlers["packages"])
    commands = (
        ("install", ["create"], _install, "install", "按指定名称安装实例，完成后不自动启动"),
        ("update", [], _update, "update", "更新已停止的实例；先检查运行环境并备份已有数据"),
        ("start", [], _start, "start", "后台启动并立即返回"),
        ("stop", [], _stop, "stop", "停止实例及其相关进程；已停止时可重复执行"),
        ("restart", [], _restart, "restart", "停止成功后重新后台启动"),
        ("status", [], _status, "status", "查看安装版本、运行状态和访问地址"),
        ("logs", [], _logs, "logs", "查看最近一次启动的日志，或持续显示新日志"),
        ("list", ["ps"], _json, "list", "列出已安装实例的版本和运行状态"),
    )
    for name, aliases, configure, handler, help_text in commands:
        for parent in (grouped, subparsers):
            parser = parent.add_parser(name, aliases=aliases, help=help_text)
            configure(parser)
            parser.set_defaults(func=handlers[handler])
    for parent in (grouped, subparsers):
        _config(
            parent.add_parser("config", help="实例启动设置（不管理 Agent 业务配置）"),
            scope="distro",
            handler=handlers["config"],
        )
    default = grouped.add_parser("default", help="设置省略实例名时使用的默认实例")
    _target(default)
    default.set_defaults(func=handlers["default"])

    service = subparsers.add_parser("service", help="管理运行中实例的单个服务")
    service.add_argument("--instance", dest="name", help=SUPPRESS)
    service_ops = service.add_subparsers(dest="service_action", required=True)
    for action in ("status", "start", "stop", "enable", "disable"):
        operation = service_ops.add_parser(action)
        if action != "status":
            operation.add_argument("service_id")
        _json(operation)
        operation.set_defaults(func=handlers["service"])

    own = subparsers.add_parser("self", help="查看工具链信息、检查安装情况和修改默认设置")
    own_subs = own.add_subparsers(dest="self_command", required=True)
    status = own_subs.add_parser("status")
    _json(status)
    status.set_defaults(func=handlers["self_status"])
    _config(own_subs.add_parser("config"), scope="self", handler=handlers["config"])
    own_subs.add_parser("doctor").set_defaults(func=handlers["doctor"])
    subparsers.add_parser("doctor", help="检查安装目录和配置（兼容旧命令）").set_defaults(
        func=handlers["doctor"]
    )
