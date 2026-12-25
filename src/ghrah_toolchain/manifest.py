# SPDX-License-Identifier: Apache-2.0
"""保留原有 Python 导入路径，实际实现由 mei 提供。"""

from mei.manifest import ManifestError, validate_toml
from mei.manifest import check_acyclic as _acyclic
from mei.manifest import load_document as _load
from mei.manifest import resolve_reference as _reference

__all__ = ["ManifestError", "_acyclic", "_load", "_reference", "validate_toml"]
