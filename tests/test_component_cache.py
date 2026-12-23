# SPDX-License-Identifier: Apache-2.0
"""增量构建的源码边界、制品身份与缓存故障恢复。"""

import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from ghrah_toolchain.component import load_component
from ghrah_toolchain.component_build import build_snapshot
from ghrah_toolchain.component_cache import (
    ComponentCache,
    artifact_digest,
    build_environment,
    build_fingerprint,
    scope_snapshot,
)
from ghrah_toolchain.errors import BuildError
from ghrah_toolchain.release_output import lock_release, publish_release, validate_replacement

MANIFEST = """
kind = "component"
schema = 3
id = "probe"
version = "1.0.0"

[build]
source_inputs = ["data"]
env_inputs = ["PROBE_INPUT"]

[artifacts.asset]
kind = "assets"
path = "data"
"""


@pytest.fixture
def source(tmp_path):
    root = tmp_path / "source"
    (root / "data").mkdir(parents=True)
    (root / "data/payload").write_text("input")
    (root / "component.toml").write_text(MANIFEST)
    return load_component(root / "component.toml", root=root)


def test_license_change_invalidates_scoped_source(source, tmp_path):
    _, original = scope_snapshot(source, tmp_path / "original")
    source.path.write_text('license = "MIT"\n' + MANIFEST)
    updated = load_component(source.path, root=source.root)
    _, changed = scope_snapshot(updated, tmp_path / "changed")
    assert changed != original


def test_snapshot_fingerprint_uses_selected_source_and_forwarded_environment(
    source, tmp_path, monkeypatch
):
    monkeypatch.setenv("PROBE_INPUT", "before")
    first, digest = scope_snapshot(source, tmp_path / "first")
    original_env = build_environment(first)
    assert original_env["PROBE_INPUT"] == "before"
    fingerprint = build_fingerprint(first, digest, {}, {}, original_env, {})
    (source.root / "unselected.txt").write_text("changed elsewhere")
    monkeypatch.setenv("UNRELATED_TEST_METADATA", "value")
    second, same = scope_snapshot(source, tmp_path / "second")
    assert not (second.root / "unselected.txt").exists()
    assert same == digest
    assert build_fingerprint(second, same, {}, {}, build_environment(second), {}) == fingerprint
    monkeypatch.setenv("PROBE_INPUT", "after")
    assert build_fingerprint(second, same, {}, {}, build_environment(second), {}) != fingerprint
    (source.root / "data/payload").write_text("changed input")
    _, changed = scope_snapshot(source, tmp_path / "third")
    assert changed != digest


def test_snapshot_requires_source_link_targets_in_scope(source, tmp_path):
    outside = source.root / "unselected.txt"
    outside.write_text("outside")
    try:
        (source.root / "data/link").symlink_to("../unselected.txt")
    except OSError:
        pytest.skip("当前文件系统无法创建符号链接")
    with pytest.raises(BuildError, match="源码链接目标须在选区内"):
        scope_snapshot(source, tmp_path / "scoped")


def test_artifact_identity_ignores_producer_commit(source, tmp_path):
    directory = tmp_path / "delivery"
    record = build_snapshot(source, "first", directory, tmp_path, inputs={})
    same = {**record, "commit": "next", "dependency_manifests": {"other": "new"}}
    assert artifact_digest(directory, record) == artifact_digest(directory, same)


def test_bad_cache_entry_rebuilds_and_publication_has_one_complete_winner(source, tmp_path):
    output = tmp_path / "first"
    record = build_snapshot(source, "first", output, tmp_path, inputs={})
    cache = ComponentCache(tmp_path / "cache")
    key = "f" * 64
    with ThreadPoolExecutor(2) as workers:
        list(workers.map(lambda _: cache.publish(key, "probe", output, record), range(2)))
    materialized = tmp_path / "cached"
    assert cache.materialize(key, "probe", materialized) == (record, "verified-cache-entry")
    asset = Path(record["artifacts"]["asset"]["path"]) / "payload"
    (materialized / asset).write_text("private candidate")
    assert (output / asset).read_text() == "input"
    (cache.root / key / "delivery" / asset).write_text("bad cache")
    assert cache.materialize(key, "probe", tmp_path / "invalid") == (None, "invalid-cache-entry")
    assert not (tmp_path / "invalid").exists()
    cache.publish(key, "probe", output, record)
    restored = tmp_path / "restored"
    assert cache.materialize(key, "probe", restored) == (record, "verified-cache-entry")
    assert (restored / asset).read_text() == "input"


def _release(source, stage, commit):
    release = stage / "release"
    component = release / "components" / "probe"
    component.parent.mkdir(parents=True)
    build_snapshot(source, commit, component, stage, inputs={})
    manifest_hash = hashlib.sha256((component / "manifest.json").read_bytes()).hexdigest()
    (release / "runtime-plan.json").write_text(
        json.dumps(
            {
                "kind": "runtime-plan",
                "schema": 2,
                "id": "probe",
                "source_commit": commit,
                "components": {
                    "probe": {"manifest": "components/probe/manifest.json", "sha256": manifest_hash}
                },
            }
        )
    )
    (release / "build-receipt.json").write_text(
        json.dumps(
            {
                "schema": 1,
                "source_commit": commit,
                "components": {"probe": {"manifest_sha256": manifest_hash}},
            }
        )
    )
    return release


@pytest.mark.parametrize("value", ["Apache-2.0", "", None])
def test_release_rejects_inconsistent_license(source, tmp_path, value):
    out = _release(source, tmp_path / "first", "a" * 40)
    path = out / "build-receipt.json"
    receipt = json.loads(path.read_text())
    receipt["components"]["probe"]["license"] = value
    path.write_text(json.dumps(receipt))
    with pytest.raises(BuildError, match="许可证"):
        validate_replacement(out, "probe")


def test_release_replacement_and_recovery(source, tmp_path, monkeypatch):
    out = tmp_path / "out"
    _release(source, tmp_path / "first", "a" * 40).rename(out)
    next_release = _release(source, tmp_path / "second", "b" * 40)
    real_rename = Path.rename

    def rename(path, target):
        if path == next_release and target == out:
            raise OSError("模拟发布失败")
        return real_rename(path, target)

    with lock_release(out):
        validate_replacement(out, "probe")
        with monkeypatch.context() as patch:
            patch.setattr(Path, "rename", rename)
            with pytest.raises(OSError, match="模拟发布失败"):
                publish_release(next_release, out)
        assert json.loads((out / "runtime-plan.json").read_text())["source_commit"] == "a" * 40
        publish_release(next_release, out)
        assert json.loads((out / "runtime-plan.json").read_text())["source_commit"] == "b" * 40

    out.rename(out.with_name(".out.ghrah-previous"))
    with lock_release(out, reading=True):
        assert json.loads((out / "runtime-plan.json").read_text())["source_commit"] == "b" * 40


def test_release_replacement_preserves_foreign_directory_and_extra_files(source, tmp_path):
    out = tmp_path / "out"
    _release(source, tmp_path / "first", "a" * 40).rename(out)
    with pytest.raises(BuildError, match="已有发行版 probe"):
        validate_replacement(out, "other")
    notes = out / "notes.txt"
    notes.write_text("用户文件")
    with pytest.raises(BuildError, match="含发行版交付之外的文件"):
        validate_replacement(out, "probe")
    assert notes.read_text() == "用户文件"
