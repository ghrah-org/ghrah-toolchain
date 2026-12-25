# SPDX-License-Identifier: Apache-2.0
"""核对正式服务管理器的引导制品。"""

from pathlib import PurePosixPath

from packaging.utils import parse_wheel_filename

MANAGER = "ghrah-service-manager"
MANAGER_MODULE = "ghrah_service_manager"


def validate_manager(path: str, wheels: dict[str, str], *, packaged: bool = False) -> None:
    """验证引导 wheel 的身份、来源组件及代内锁定位置。"""
    filename = PurePosixPath(path)
    name, _, _, _ = parse_wheel_filename(filename.name)
    if name != MANAGER or filename.parts[:2] != ("packages" if packaged else "components", MANAGER):
        raise ValueError("system.manager: 须从 ghrah-service-manager 组件选择引导 wheel")
    if wheels.get(MANAGER) != path or "ghrah-init" in wheels:
        raise ValueError("system.manager: 须唯一锁定正式服务管理器 wheel")
