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
