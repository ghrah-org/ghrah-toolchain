# SPDX-License-Identifier: Apache-2.0
"""复用已核验的本地组件交付目录。"""

import json
import shutil
import tempfile
from pathlib import Path

from mei.inputs import artifact_digest, build_environment, build_fingerprint, scope_snapshot

from ghrah_toolchain.build import _sha256_file
from ghrah_toolchain.component_build import verify_component_artifacts
from ghrah_toolchain.errors import BuildError, RuntimeRefError
from ghrah_toolchain.locks import acquire_distro_lock
from ghrah_toolchain.manifest import ManifestError
from ghrah_toolchain.native_artifact import host_target

__all__ = [
    "ComponentCache",
    "artifact_digest",
    "build_environment",
    "build_fingerprint",
    "scope_snapshot",
]


class ComponentCache:
    """本地构建缓存。锁只保护完整条目的替换与发布。"""

    def __init__(self, root: Path) -> None:
        self.root = root.resolve()

    def _read(self, key: str, component: str) -> tuple[dict | None, str]:
        entry = self.root / key
        if not entry.exists():
            return None, "missing-cache-entry"
        try:
            directory = entry / "delivery"
            if entry.is_symlink() or directory.is_symlink() or (entry / "cache.json").is_symlink():
                raise BuildError("缓存条目路径无效")
            receipt = json.loads((entry / "cache.json").read_text(encoding="utf-8"))
            record = verify_component_artifacts(directory)
            if (
                receipt.get("fingerprint") != key
                or receipt.get("manifest_sha256") != _sha256_file(directory / "manifest.json")
                or receipt.get("artifacts_sha256") != artifact_digest(directory, record)
                or record.get("id") != component
                or record.get("component_schema") not in (3, 4)
                or record.get("target") != host_target()
            ):
                raise BuildError("缓存制品与指纹记录不符")
        except OSError, ValueError, TypeError, KeyError, AttributeError, BuildError, ManifestError:
            return None, "invalid-cache-entry"
        return {
            "record": record,
            "artifacts_sha256": receipt["artifacts_sha256"],
        }, "verified-cache-entry"

    def materialize(self, key: str, component: str, out: Path) -> tuple[dict | None, str]:
        """从缓存复制经核验的交付目录，损坏或不可用时返回未命中。"""
        entry, reason = self._read(key, component)
        if entry is None:
            return None, reason
        try:
            shutil.copytree(self.root / key / "delivery", out, symlinks=True)
            materialized = verify_component_artifacts(out)
            if (
                materialized != entry["record"]
                or artifact_digest(out, materialized) != entry["artifacts_sha256"]
            ):
                raise BuildError("缓存物化改变了交付内容")
        except OSError, ValueError, TypeError, KeyError, BuildError, ManifestError:
            if out.exists():
                shutil.rmtree(out)
            return None, "invalid-cache-entry"
        return materialized, reason

    def publish(self, key: str, component: str, directory: Path, record: dict) -> None:
        """在同键锁内发布一个完整条目。同期写入可复用先发布的有效条目。"""
        try:
            with acquire_distro_lock(self.root / ".locks" / key):
                current, _ = self._read(key, component)
                if current is not None:
                    return
                with tempfile.TemporaryDirectory(prefix=".publish-", dir=self.root) as temporary:
                    stage = Path(temporary)
                    payload = stage / "new"
                    payload.mkdir()
                    shutil.copytree(directory, payload / "delivery", symlinks=True)
                    receipt = {
                        "fingerprint": key,
                        "manifest_sha256": _sha256_file(directory / "manifest.json"),
                        "artifacts_sha256": artifact_digest(directory, record),
                    }
                    (payload / "cache.json").write_text(
                        json.dumps(receipt, sort_keys=True), encoding="utf-8"
                    )
                    dest = self.root / key
                    if dest.exists() or dest.is_symlink():
                        dest.rename(stage / "invalid")
                    payload.rename(dest)
        except OSError, RuntimeRefError:
            return
