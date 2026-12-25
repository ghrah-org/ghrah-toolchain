# SPDX-License-Identifier: Apache-2.0
"""保留原有 Python 导入路径，实际实现由 mei 提供。"""

from mei.build import archive_source as _archive_source
from mei.build import normalize_commit
from mei.build import sha256_file as _sha256_file

__all__ = ["_archive_source", "_sha256_file", "normalize_commit"]
