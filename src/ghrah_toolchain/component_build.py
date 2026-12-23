# SPDX-License-Identifier: Apache-2.0
"""保留原有 Python 导入路径，实际实现由 mei 提供。"""

from mei.component_build import (
    SOURCE_EPOCH,
    build_component,
    build_snapshot,
    prepare_tasks,
    verify_component_artifacts,
)

__all__ = [
    "SOURCE_EPOCH",
    "build_component",
    "build_snapshot",
    "prepare_tasks",
    "verify_component_artifacts",
]
