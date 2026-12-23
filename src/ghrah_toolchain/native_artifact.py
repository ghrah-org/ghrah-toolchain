# SPDX-License-Identifier: Apache-2.0
"""保留原有 Python 导入路径，实际实现由 mei 提供。"""

from mei.native_artifact import host_target, target_parts, verify_native

__all__ = ["host_target", "target_parts", "verify_native"]
