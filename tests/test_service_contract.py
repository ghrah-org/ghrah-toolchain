# SPDX-License-Identifier: Apache-2.0
"""检查工具链与所选管理器 wheel 交付的规则一致。"""

from pathlib import Path
from zipfile import ZipFile

import pytest
from mei import service_contract
from mei.manifest import ManifestError

from ghrah_toolchain import _service_pin
from ghrah_toolchain.errors import BuildError
from ghrah_toolchain.service import verify_contract, verify_manager_contract


def test_mismatched_build_rules(monkeypatch):
    verify_contract()
    monkeypatch.setattr(_service_pin, "SHA256", "0" * 64)
    with pytest.raises(ManifestError, match="摘要不一致"):
        verify_contract()


@pytest.mark.parametrize("variant", ["current", "legacy", "missing", "drift"])
def test_match_manager_rules(tmp_path, variant):
    wheel = tmp_path / "manager.whl"
    source = Path(service_contract.__file__).parent
    with ZipFile(wheel, "w") as archive:
        archive.writestr("ghrah_service_manager/__main__.py", "")
        if variant != "legacy":
            archive.writestr("ghrah_service_manager/service_preflight.py", "")
            for name in service_contract.CONTRACT_FILES:
                content = (source / name).read_bytes()
                if name.endswith("service-v2.json"):
                    if variant == "missing":
                        continue
                    if variant == "drift":
                        content += b" "
                archive.writestr("ghrah_service_manager/" + name, content)
    if variant in {"missing", "drift"}:
        with pytest.raises(BuildError, match="管理器离线服务规则"):
            verify_manager_contract(wheel)
    else:
        verify_manager_contract(wheel)
    if variant == "legacy":
        with pytest.raises(BuildError, match="管理器离线服务规则"):
            verify_manager_contract(wheel, require_current=True)
    if variant == "current":
        verify_manager_contract(wheel, require_current=True)
