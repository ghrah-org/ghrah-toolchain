# SPDX-License-Identifier: Apache-2.0
"""用三份明确指定的主版发行物验证具名实例的接管、切换与故障恢复。"""

import json
import os
import shutil
import subprocess
import time
from pathlib import Path
from urllib.request import Request, urlopen

import pytest

from ghrah_toolchain import local_update
from ghrah_toolchain.errors import ToolchainError

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not os.getenv("GHRAH_LOCAL_UPDATES"), reason="需要三份旧版桌面组合"),
]


def _save(name, doc):
    if out := os.getenv("GHRAH_LOCAL_PROOF"):
        folder = Path(out)
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{name}.json").write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n")


class Desktop:
    def __init__(self, tmp_path, revision):
        self.old = Path(os.environ["GHRAH_LOCAL_UPDATES"]) / str(revision)
        self.new = self.old.parent / "7"
        self.plan = self.new / "release/runtime-plan.json"
        self.name = f"test-{revision}"
        self.root = tmp_path / self.name
        self.current = self.root / "current"
        self.good = self.root / "last-good"
        # 候选池只放变化的包，未变化的字节必须能从旧池复用。
        delta = tmp_path / "delta"
        (delta / "pool").mkdir(parents=True)
        shutil.copyfile(self.new / "index/index.json", delta / "index.json")
        for archive in (self.new / "index/pool").glob("*.ghpkg"):
            if not (self.old / "index/pool" / archive.name).exists():
                shutil.copyfile(archive, delta / "pool" / archive.name)
        assert len(list((delta / "pool").iterdir())) == {5: 3, 6: 1}[revision]
        self.indexes = [self.old / "index", delta]
        self.args = ["--index", self.indexes[0], "--index", self.indexes[1], "--plan", self.plan]
        self.cli("install", "--release", self.old / "release")
        self.original = self.current.resolve(strict=True)
        self.data = tmp_path / "outside" / "我的数据"
        self.data.mkdir(parents=True)
        self.config = self.root / "distro.toml"
        self.config.write_text(
            f'[distro]\nname = "{self.name}"\ncustom = "保留"\n[data]\n'
            f'root = "{self.data}"\nsnapshot_keep = 2\n'
        )
        self.raw = self.config.read_bytes()

    def cli(self, action, *args, error=None):
        cli = os.environ.get("GHRAH_PREVIOUS_CLI", "ghrah") if action == "install" else "ghrah"
        command = [cli, "distro", action, self.name, *args]
        if action != "stop":
            command.append("--json")
        r = subprocess.run(command, capture_output=True, text=True, timeout=100)
        if error:
            assert r.returncode and error in r.stdout + r.stderr, (r.stdout, r.stderr)
        else:
            assert not r.returncode, (r.stdout, r.stderr)
        if action != "stop":
            return json.loads(r.stdout)["data"]

    def update(self, *args, error=None):
        return self.cli("local-update", *args, error=error)

    def run(self, fail=False):
        self.cli("start")
        for _ in range(100):
            result = self.cli("status")
            if result["state"] == "failed" or result.get("init", {}).get("live"):
                assert result["state"] == ("failed" if fail else "running"), result
                return result
            time.sleep(0.1)
        pytest.fail("启动没有终态")

    def project(self, method, **body):
        endpoint = self.cli("status")["addresses"]["observer"] + "/api/subject/project/" + method
        req = Request(endpoint, json.dumps(body).encode(), {"Content-Type": "application/json"})
        with urlopen(req, timeout=10) as response:
            return json.load(response)

    def create(self):
        self.run()
        assert self.good.resolve() == self.original
        return self.project("project-create", request_id="before", name="升级前")["project_id"]

    def verify(self, project):
        projects = self.project("project-list")["items"]
        assert [row["project_id"] for row in projects] == [project]
        assert self.config.read_bytes() == self.raw
        assert self.original.is_dir()


@pytest.fixture
def desktop(tmp_path, monkeypatch, request):
    monkeypatch.setenv("GHRAH_HOME", str(tmp_path))
    monkeypatch.setenv("MEI_HOME", str(tmp_path / "mei"))
    monkeypatch.setenv("UV_OFFLINE", "1")
    app = Desktop(tmp_path, request.param)
    try:
        yield app
    finally:
        app.cli("stop")


@pytest.mark.parametrize("desktop", [5, 6], indirect=True)
def test_adopt_and_confirm(desktop):
    app = desktop
    project = app.create()
    first = set(app.root.iterdir())
    preview = app.update(*app.args)
    assert preview["state"] == "preview" and set(app.root.iterdir()) == first
    old = preview["baseline"]["profile"]["revision"]
    assert preview["changed_archive_bytes"] == {5: 165750, 6: 5244}[old]
    assert preview["rollback"] == {5: "manual-after-start", 6: "verify-data"}[old]
    _save(f"{old}-preview", preview)
    op = ["--operation", "upgrade"]
    staged = app.update(*app.args, *op)
    assert staged["state"] == "before-stop"
    assert app.cli("status")["state"] == "running"
    app.update(*app.args, "--operation", "parallel", error="确认或恢复本地更新 upgrade")
    app.cli("stop")
    app.config.write_bytes(app.raw + b"# changed")
    app.update(*app.args, *op, error="配置")
    assert app.current.resolve() == app.original
    app.config.write_bytes(app.raw)
    index = app.indexes[1] / "index.json"
    initial = index.read_bytes()
    index.write_bytes(initial + b"\n")
    app.update(*app.args, *op, error="source_sha256")
    assert app.current.resolve() == app.original
    index.write_bytes(initial)
    switched = app.update(*app.args, *op)
    assert switched["state"] == "switched"
    assert app.current.resolve() != app.original and app.good.resolve() == app.original
    assert (app.current / "runtime-plan.json").read_bytes() == app.plan.read_bytes()
    assert app.update(*app.args, *op) == switched
    _save(f"{old}-switched", switched)
    assert (Path(switched["snapshot"]) / "data/subject-project/project.sqlite3").is_file()
    app.update(*op, "--confirm", error="确认")
    app.cli("update", "--release", app.old / "release", error="确认或恢复")
    app.run()
    assert app.good.resolve() == app.original
    app.verify(project)
    done = app.update(*op, "--confirm")
    assert done["history"] == [
        "before-stop",
        "before-switch",
        "switched",
        "validating",
        "confirmed",
    ]
    assert app.good.resolve() == app.current.resolve()
    assert app.update(*op, "--confirm") == done
    assert app.update(*app.args, "--operation", "again")["state"] == "unchanged"
    assert len(list(Path(done["configuration"]["snapshots"]).glob("*/META.toml"))) == 1
    app.update(*op, "--recover", error="已结束")
    _save(f"{old}-confirmed", done)
    app.update("--plan", app.old / "release/runtime-plan.json", *op, error="另一份")


@pytest.mark.parametrize("desktop", [6], indirect=True)
def test_snapshot_and_interrupted_switch(desktop, monkeypatch):
    app = desktop
    project = app.create()
    app.cli("stop")
    base = app.data.parent / "snapshots"
    base.touch()
    op = ["--operation", "fault"]
    app.update(*app.args, *op, error="snapshots")
    assert app.current.resolve() == app.original
    assert app.update(*op)["state"] == "before-stop"
    app.run()
    app.verify(project)
    app.cli("stop")
    base.unlink()
    repoint = local_update.repoint_current

    def interrupt(root, name):
        repoint(root, name)
        raise InterruptedError("模拟 current 已切换，回执尚未更新")

    with monkeypatch.context() as m:
        m.setattr(local_update, "repoint_current", interrupt)
        with pytest.raises(InterruptedError):
            local_update.local_update(
                app.name, plan=app.plan, indexes=app.indexes, operation="fault"
            )
    assert app.current.resolve() != app.original
    receipt = app.update(*op)
    assert (
        receipt["state"] == "before-switch"
        and receipt["current"] == receipt["candidate"]["generation"]
    )
    _save("interruption", receipt)
    app.cli("start", error="回执")
    restored = app.update(*op, "--recover")
    assert restored["state"] == "restored" and app.current.resolve() == app.original
    app.verify(project)
    assert app.update(*op, "--recover") == restored
    _save("interruption-restored", restored)


@pytest.mark.parametrize("desktop", [6], indirect=True)
def test_unready_and_unknown_data(desktop):
    app = desktop
    project = app.create()
    app.cli("stop")
    op = ["--operation", "unready"]
    switched = app.update(*app.args, *op)
    interpreter = app.current / "env/.venv/bin/python"
    hidden = interpreter.with_suffix(".hidden")
    interpreter.rename(hidden)
    try:
        failed = app.run(fail=True)
        _save("unready", {"state": failed["state"], "error": failed["error"]})
    finally:
        hidden.rename(interpreter)
    assert app.good.resolve() == app.original
    assert app.current.resolve() != app.original
    app.cli("stop")
    unknown = app.data / "unknown.sqlite3"
    unknown.write_bytes(b"future")
    app.update(*op, "--recover", error="无法证明")
    assert unknown.read_bytes() == b"future" and app.current.resolve() != app.original
    assert app.original.exists() and Path(switched["snapshot"]).exists()
    manual = app.update(*op)
    assert manual["state"] == "manual"
    _save("manual", manual)
    unknown.rename(app.data.parent / "isolated")
    restored = app.update(*op, "--recover")
    assert restored["state"] == "restored" and app.current.resolve() == app.original
    assert app.good.resolve() == app.original
    app.verify(project)
    _save("unready-restored", restored)


@pytest.mark.parametrize("desktop", [5], indirect=True)
def test_reject_drift_and_missing_archive(desktop, tmp_path):
    app = desktop
    missing = tmp_path / "missing"
    missing.mkdir()
    shutil.copyfile(app.old / "index/index.json", missing / "index.json")
    err = app.update(
        "--plan", app.plan, "--index", missing, "--index", app.new / "index", error="缺少"
    )
    assert err["code"] == "MISSING_ARCHIVE" and len(err["sha256"]) == 64
    _save("missing", err)
    path = tmp_path / "changed.json"
    path.write_bytes((app.original / "runtime-plan.json").read_bytes() + b"\n")
    app.update("--plan", path, error="同修订")
    path.write_bytes(app.plan.read_bytes() + b"\n")
    app.update(*app.args[:-1], path, error="原文不一致")
    (app.original / "runtime-requirements.txt").write_text("changed")
    with pytest.raises(ToolchainError, match="摘要不一致"):
        local_update.local_update(app.name, plan=app.plan, indexes=app.indexes)
    assert app.current.resolve() == app.original
    assert not (app.root / ".local-update.json").exists()


@pytest.mark.parametrize("desktop", [6], indirect=True)
def test_rollback_keeps_new_writes(desktop):
    app = desktop
    old = app.create()
    app.cli("stop")
    op = ["--operation", "rollback"]
    app.update(*app.args, *op)
    app.run()
    after = app.project("project-create", request_id="during", name="验收期新增")["project_id"]
    app.cli("stop")
    result = app.update(*op, "--recover")
    assert result["state"] == "restored"
    assert {row["project_id"] for row in app.project("project-list")["items"]} == {old, after}
    assert (
        app.project("project-create", request_id="during", name="验收期新增")["project_id"] == after
    )
    assert app.config.read_bytes() == app.raw
    _save("writes-restored", {"projects": [old, after], "receipt": result})
