# SPDX-License-Identifier: Apache-2.0
"""已发布正式安装代的指纹和元数据读取边界。"""

import pytest

from ghrah_toolchain.materialize import (
    GENERATION_TOML,
    GenerationSpec,
    generation_fingerprint,
    read_generation,
    render_generation_toml,
)


def test_formal_generation_keeps_published_fingerprint(tmp_path):
    spec = GenerationSpec("plan-01", "a" * 40, "b" * 64, "c" * 64)
    assert generation_fingerprint(spec) == (
        "c623198283742c5fcdd827fe1c6dcad0a3815bdc3ccb3205712cb87d478280b4"
    )
    (tmp_path / GENERATION_TOML).write_text(render_generation_toml(spec, built_at="now"))
    info = read_generation(tmp_path)
    assert info.base_commit == spec.base_commit
    assert info.runtime_plan_sha256 == spec.runtime_plan_sha256


@pytest.mark.parametrize("field", ["runtime_plan_sha256", "pins_sha256", "schema_version"])
def test_incomplete_generation_is_not_a_boot_target(tmp_path, field):
    content = GenerationSpec("old", "a" * 40, "b" * 64, "c" * 64).canonical_content()
    (tmp_path / GENERATION_TOML).write_text(content.replace(field, "unknown"))
    assert read_generation(tmp_path) is None
