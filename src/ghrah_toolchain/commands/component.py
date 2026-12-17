# SPDX-License-Identifier: Apache-2.0
"""组件开发命令。"""

import argparse
from pathlib import Path


def register_component_commands(groups) -> None:
    """注册单动作协议生成与离线检查。"""
    component = groups.add_parser("component", help="组件开发工具")
    sub = component.add_subparsers(dest="component_command", required=True)
    cmd = sub.add_parser(
        "protocol",
        help="从注册表和服务清单生成单动作 YAML",
        description="从处理器导出动作说明。--python 和 --node 在子进程中加载受信代码。",
    )
    source = cmd.add_mutually_exclusive_group(required=True)
    source.add_argument("--component-manifest", type=Path, help="组件清单，读取静态服务定义")
    source.add_argument("--service-manifest", type=Path, help="服务定义 TOML")
    source.add_argument("--distribution-manifest", type=Path, help="按发行版选中入口")
    cmd.add_argument("--service", help="组件的服务 ID 或发行版中的服务名")
    cmd.add_argument("--scheme", required=True, help="服务内的 Scheme 名")
    cmd.add_argument("--feature", help="仅显示指定的 Observer 配置")
    handlers = cmd.add_mutually_exclusive_group(required=True)
    handlers.add_argument("--python", type=Path, help="受信 Python 注册表文件")
    handlers.add_argument("--node", type=Path, help="受信 Node 注册表文件或 TypeScript 源文件")
    handlers.add_argument("--registry", type=Path, help="离线 JSON 注册表，不执行组件代码")
    cmd.add_argument("--symbol", default="handlers", help="导出符号名，默认 handlers")
    cmd.add_argument("--python-bin", help="组件的 Python 解释器，需安装 Pydantic 2")
    cmd.add_argument("--supplement", type=Path, help="补充语义和约束的 YAML 文件")
    cmd.add_argument("--action", help="只生成一个动作，省略 --out 时输出至标准输出")
    cmd.add_argument("--out", type=Path, help="生成目录，按服务名/Scheme/动作名.yaml 组织")
    cmd.add_argument("--check", action="store_true", help="只比对现有文件，不写入")
    cmd.add_argument("--complete", action="store_true", help="要求注册表覆盖整个 Scheme")
    cmd.set_defaults(func=_protocol)


def _protocol(args: argparse.Namespace) -> int:
    from ghrah_toolchain.protocol.generate import generate

    return generate(args)
