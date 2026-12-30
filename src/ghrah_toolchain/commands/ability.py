# SPDX-FileCopyrightText: 2026 chenxya <chenxya@ghrah.org>
# SPDX-License-Identifier: Apache-2.0
"""离线制作外部能力包。生成和语义检查由独立静态规则库负责。"""

import argparse
import logging
import sys
from pathlib import Path

from ghrah_toolchain.errors import ToolchainError
from ghrah_toolchain.toml_io import atomic_write


class _RetiredPython(argparse.Action):
    def __call__(self, parser, namespace, values, option_string=None):
        raise argparse.ArgumentError(self, "离线构建无需实例解释器，请删除 --python 及其参数")


def register_ability(commands: argparse._SubParsersAction) -> None:
    """登记能力包作者命令，无需连接实例。"""
    group = commands.add_parser("ability", help="离线制作和检查外部能力包")
    actions = group.add_subparsers(dest="ability_action", required=True)
    build = actions.add_parser(
        "build",
        help="生成或检查能力包的 ability.yaml",
        description=(
            "静态读取操作和 Skill，生成 v2 清单。写回会规范化 YAML，可能改变排版并移除注释。"
            "MCP 只检查声明。无需实例或操作运行依赖。"
        ),
        allow_abbrev=False,
    )
    build.add_argument("directory", type=Path, metavar="目录", help="能力包根目录")
    build.add_argument("--check", action="store_true", help="只检查清单，缺失或过期返回 1")
    build.add_argument("--python", nargs="?", action=_RetiredPython, help=argparse.SUPPRESS)
    build.set_defaults(func=_build)


def _revision(path: Path) -> tuple[int, ...] | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _build(args: argparse.Namespace) -> int:
    try:
        from ghrah_ability_format.authoring import build_source, check_source
    except ImportError as exc:
        raise ToolchainError(
            f"无法加载 ghrah-ability-format，请用配套的离线依赖重新安装工具链（{exc}）"
        ) from exc

    root = args.directory
    index = root / "ability.yaml"
    before = _revision(index)
    try:
        result = check_source(root) if args.check else build_source(root)
    except Exception as exc:
        # 规则库的 YAML、语法树和模型构造器各有异常类型。只在静态调用边界转换。
        logging.getLogger(__name__).debug("能力包静态检查失败", exc_info=True)
        hint = "。确认源码后可去掉 --check 重新生成清单" if args.check else ""
        raise ToolchainError(f"{index} 校验失败，{exc}{hint}") from exc

    if before != _revision(index):
        raise ToolchainError(f"{index} 在构建期间已改变，请确认内容后重试")
    for note in result.diagnostics:
        print(note, file=sys.stderr)
    if result.server is not None:
        print(f"{index} 的 MCP 服务声明通过检查（{result.server}）")
    elif args.check:
        print(f"{index} 与源码一致")
    elif before is not None and index.read_bytes() == result.manifest.encode("utf-8"):
        print(f"{index} 内容未变，跳过写入")
    else:
        atomic_write(index, result.manifest)
        print(f"已生成 v2 清单 {index}")
    return 0
