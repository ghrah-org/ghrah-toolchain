# SPDX-License-Identifier: Apache-2.0
"""通过 mei 复用服务管理器的离线规则，并核对交付版本。"""

import zipfile
from pathlib import Path

from mei.service import (
    LIFECYCLE,
    RESERVED_ARGS,
    check_actions,
    check_artifact,
    check_service_artifacts,
    check_specifier,
    load_service,
    resolve_entry,
    route_actions,
)

from ghrah_toolchain import _service_pin
from ghrah_toolchain.errors import BuildError


def verify_contract() -> None:
    """确保当前 mei 提供工具链选定的离线服务规则。"""
    from mei import service

    if not hasattr(service, "verify_contract"):
        raise BuildError("当前 mei 未提供固定版本的离线服务规则，请更新配套工具")
    service.verify_contract(_service_pin.SCHEMA_VERSION, _service_pin.SHA256)


def verify_manager_contract(wheel: Path, *, require_current: bool = False) -> None:
    """核对随管理器交付的规则，兼容尚未携带离线规则的旧代。"""
    from mei.service_contract import CONTRACT_FILES, contract_digest

    from ghrah_toolchain.init_artifact import MANAGER_MODULE

    with zipfile.ZipFile(wheel) as archive:
        source = zipfile.Path(archive) / MANAGER_MODULE
        if not require_current and not any(
            (source / name).exists() for name in (*CONTRACT_FILES, "service_preflight.py")
        ):
            return
        if (
            not all((source / name).is_file() for name in (*CONTRACT_FILES, "service_preflight.py"))
            or contract_digest(source) != _service_pin.SHA256
        ):
            raise BuildError(f"{wheel.name}: 管理器离线服务规则不完整或摘要不一致")


__all__ = [
    "verify_contract",
    "resolve_entry",
    "verify_manager_contract",
    "LIFECYCLE",
    "RESERVED_ARGS",
    "check_actions",
    "check_artifact",
    "check_service_artifacts",
    "check_specifier",
    "load_service",
    "route_actions",
]
