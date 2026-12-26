# SPDX-License-Identifier: Apache-2.0
"""原生锁和失败回退的保守边界。"""

from copy import deepcopy

import pytest
from mei.errors import MeiError

from ghrah_toolchain.package_release import check_requirements
from ghrah_toolchain.rolling import check_package_rollback


@pytest.mark.parametrize(
    "line",
    [
        "ghrah_kernel==1",
        "dep>=2",
        "dep==2.*",
        "dep @ file:///tmp/x.whl",
        "-r other",
        "dep==1\ndep==2",
        "--find-links=/tmp",
    ],
)
def test_invalid_native_pins(line):
    with pytest.raises((MeiError, ValueError)):
        check_requirements(line.encode(), {"ghrah-kernel": "kernel.whl"})


def test_rollback_needs_matching_data_writers():
    before = {
        "schema": 3,
        "id": "demo",
        "assembly": {
            "inputs": {"services": {}},
            "requirements_sha256": "pins",
            "lock": {
                "members": [{"id": "subject", "sha256": "code"}, {"id": "shell", "sha256": "style"}]
            },
        },
        "packages": {
            "subject": {"package": {"artifacts": [{"format": "wheel"}]}},
            "shell": {"package": {"artifacts": [{"format": "web-assets"}]}},
        },
        "services": {"subject": {"projections": [{"kind": "instance-path", "path": "db"}]}},
        "templates": {},
    }
    after = deepcopy(before)
    after["assembly"]["lock"]["members"][1]["sha256"] = "new-style"
    check_package_rollback(after, before)
    after["assembly"]["lock"]["members"][0]["sha256"] = "new-code"
    with pytest.raises(MeiError, match="数据"):
        check_package_rollback(after, before)
    after = deepcopy(before)
    after["services"]["subject"]["projections"][0]["path"] = "new-db"
    with pytest.raises(MeiError, match="数据"):
        check_package_rollback(after, before)
    with pytest.raises(MeiError, match="数据"):
        check_package_rollback(after, {"schema": 2})


def test_rule_digest_is_versioned(tmp_path, monkeypatch):
    from pathlib import Path
    from zipfile import ZipFile

    from mei import package_runtime
    from mei.package_contract import digest

    from ghrah_toolchain import package_release

    current = Path(package_runtime.__file__).read_bytes()
    legacy = b"older supported verifier"
    monkeypatch.setitem(package_release._RUNTIME_RULES, 3, {digest(legacy), digest(current)})
    plan = {"schema": 3, "system": {"manager": "manager.whl"}}
    for source in (current, legacy, b"unknown"):
        with ZipFile(tmp_path / "manager.whl", "w") as archive:
            archive.writestr("ghrah_service_manager/package_runtime.py", source)
        for version in (3, 4):
            plan["schema"] = version
            if source == current or (source == legacy and version == 3):
                package_release.verify_runtime_rules(tmp_path, plan)
            else:
                with pytest.raises(MeiError, match="核验规则"):
                    package_release.verify_runtime_rules(tmp_path, plan)


def test_package_bootstrap_uses_locked_role_and_disallows_rolling():
    from ghrah_toolchain.rolling import bootstrap, ranges

    plan = {
        "schema": 4,
        "system": {"kernel": "components/decoy/path"},
        "assembly": {
            "uses": {"system.kernel": "host"},
            "inputs": {"resources": {"host": {"package": "ghrah-kernel-rs"}}},
        },
    }
    assert bootstrap(plan) == {"ghrah-kernel", "ghrah-service-manager", "ghrah-kernel-rs"}
    with pytest.raises(MeiError, match="精确组合锁"):
        ranges(["ghrah-kernel-rs@>=0.1.0"], plan)
    with pytest.raises(MeiError, match="数据"):
        check_package_rollback(plan, {"schema": 3})
