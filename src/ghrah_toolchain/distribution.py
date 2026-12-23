# SPDX-License-Identifier: Apache-2.0
"""保留原有 Python 导入路径，实际实现由 mei 提供。"""

from mei.distribution import NAMESPACE, OBSERVER, RESERVED_SETTINGS, Distribution, load_distribution

__all__ = ["NAMESPACE", "OBSERVER", "RESERVED_SETTINGS", "Distribution", "load_distribution"]
