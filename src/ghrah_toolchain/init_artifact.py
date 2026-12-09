# SPDX-License-Identifier: Apache-2.0
"""从运行描述的制品锁选择服务管理器入口。"""

from pathlib import PurePosixPath

from packaging.utils import parse_wheel_filename

_MODULES = {
    "ghrah-init": "ghrah_init",
    "ghrah-service-manager": "ghrah_service_manager",
}


def locked_init(init: str, wheels: dict[str, str]) -> tuple[str, str]:
    """返回与引导路径和 wheel 锁一致的唯一发行包及其 Python 模块。"""
    try:
        name, _, _, _ = parse_wheel_filename(PurePosixPath(init).name)
    except (TypeError, ValueError) as exc:
        raise ValueError("system.init: 引导制品须为有效的 wheel 路径") from exc
    if name not in _MODULES:
        raise ValueError(f"system.init: 不支持的服务管理器 wheel {name}")
    if not isinstance(wheels, dict) or wheels.get(name) != init:
        raise ValueError(f"system.init: 引导 wheel {name} 未锁定到所选路径")
    if _MODULES.keys() & wheels.keys() != {name}:
        raise ValueError("system.init: 安装代只能包含一个服务管理器 wheel")
    return name, _MODULES[name]
