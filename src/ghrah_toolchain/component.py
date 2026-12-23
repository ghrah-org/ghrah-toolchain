# SPDX-License-Identifier: Apache-2.0
"""保留原有 Python 导入路径，实际实现由 mei 提供。"""

from mei.component import (
    PHASES,
    Component,
    check_delivery_spelling,
    component_license,
    delivery_path,
    load_component,
    relative_path,
    source_root,
)

__all__ = [
    "PHASES",
    "Component",
    "check_delivery_spelling",
    "component_license",
    "delivery_path",
    "load_component",
    "relative_path",
    "source_root",
]
