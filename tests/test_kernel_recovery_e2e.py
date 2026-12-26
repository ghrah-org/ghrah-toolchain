# SPDX-License-Identifier: Apache-2.0
"""在独立安装域中从真实发行物验证双向恢复、拒绝边界和业务回读。"""

import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import time
from contextlib import closing, contextmanager
from pathlib import Path
from urllib.request import Request, urlopen

import psutil
import pytest
from mei.package_runtime import NATIVE_SHA256

from ghrah_toolchain.errors import ToolchainError
from ghrah_toolchain.kernel_recovery import check_pair
from ghrah_toolchain.recovery_data import data_lease, inspect_data

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not os.getenv("GHRAH_RECOVERY_BATCH"), reason="需要可信的双实现发行物"),
]


def _project(row, method, **body):
    return _post(row, "subject/project/" + method, **body)


def _post(row, method, **body):
    url = row["addresses"]["observer"] + "/api/" + method
    request = Request(url, json.dumps(body).encode(), {"Content-Type": "application/json"})
    with urlopen(request, timeout=10) as response:
        return json.load(response)


def _digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


@contextmanager
def _missing(path):
    hidden = path.with_name(path.name + ".unavailable")
    path.rename(hidden)
    try:
        yield
    finally:
        hidden.rename(path)


class _Instance:
    def __init__(self, home, name):
        self.env = dict(os.environ, GHRAH_HOME=str(home), HOME=str(home), UV_OFFLINE="1")
        for key in ("VIRTUAL_ENV", "PYTHONPATH", "GHRAH_MONOREPO_ROOT"):
            self.env.pop(key, None)
        self.root = home / name
        self.current = self.root / "current"
        self.good = self.root / "last-good"
        self.data = self.root / "data"
        self.events = []
        self.name = name
        self.batch = Path(os.environ["GHRAH_RECOVERY_BATCH"]).resolve(strict=True)

    def command(self, action, *args, error=None):
        command = ["distro", action, self.name, *args]
        if action == "ref":
            command = ["start", self.name, "--ref", "last-good", "--foreground", *args]
        elif action != "stop":
            command.append("--json")
        process = subprocess.run(
            [os.environ.get("GHRAH_RECOVERY_CLI", "ghrah"), *command],
            env=self.env,
            cwd=self.root.parent,
            text=True,
            capture_output=True,
            timeout=90,
        )
        output = process.stdout + process.stderr
        if error:
            assert process.returncode and "Traceback" not in output and error in output, output
            self.events.append({"rejected": error, "current": self.current.resolve().name})
            return
        assert not process.returncode, output
        return json.loads(process.stdout)["data"] if action != "stop" else None

    def select(self, backend, error=None):
        release = self.batch / backend / "releases" / self.name
        action = "update" if self.current.exists() else "install"
        before = self.current.resolve()
        good = self.good.resolve()
        result = self.command(action, "--release", release, error=error)
        assert self.good.resolve() == good
        if error:
            assert before == self.current.resolve(strict=True)
            return
        tree = self.current.resolve(strict=True)
        assert tree.name == result["generation"] and not result["started"]
        assert _digest(tree / "runtime-plan.json") == _digest(release / "runtime-plan.json")
        if action == "update":
            review = result["recovery"]
            assert review["from"] == before.name and review["to"] == tree.name
            assert review["data_identity"][2] == self.data.stat().st_ino
            self.events.append(review)
        return tree

    def launch(self, fail=False):
        target = self.current.resolve(strict=True)
        self.command("start")
        for _ in range(100):
            row = self.command("status")
            if row["state"] == "failed" or row.get("init", {}).get("live"):
                assert row["generation"] == target.name
                assert row["state"] == ("failed" if fail else "running"), row.get("error")
                return row
            time.sleep(0.1)
        pytest.fail("未取得启动终态")

    @contextmanager
    def running(self, backend):
        try:
            row = self.launch()
            tree = self.current.resolve(strict=True)
            assert self.good.resolve(strict=True) == tree
            supervisor = psutil.Process(row["pid"])
            kernel = psutil.Process(row["init"]["kernel_pid"])
            assert kernel.parent().ppid() == supervisor.pid
            children = supervisor.children(recursive=True)
            assert all(
                psutil.Process(service["pid"]).ppid() == kernel.pid
                for service in row["init"]["services"].values()
                if service.get("pid")
            )
            image = Path(kernel.exe())
            if backend == "rust":
                assert image == tree / "packages/ghrah-kernel-rs/bin/ghrah-kernel-rs"
                assert _digest(image) == NATIVE_SHA256
            else:
                assert image.samefile(tree / "env/.venv/bin/python")
                assert kernel.cmdline()[1:4] == ["-m", "ghrah_kernel", "_kernel"]
            with pytest.raises(ToolchainError, match="独占"), data_lease(self.data):
                pytest.fail("运行期数据根可被重复占用")
            yield row
        finally:
            self.command("stop")
        assert self.command("status")["state"] == "stopped"
        assert not psutil.wait_procs([supervisor, *children], timeout=5)[1]
        self.events.append(
            {
                "backend": backend,
                "generation": tree.name,
                "exe": str(image),
                "kernel_pid": kernel.pid,
                "reaped": [p.pid for p in [supervisor, *children]],
                "exclusive": True,
            }
        )


def _boundaries(app, database, previous):
    import fcntl

    with data_lease(app.data):
        app.select("python", "独占")
    with (database.parent / "project.lock").open("rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        app.select("python", "写入者")
    with _missing(previous / "env/.venv/bin/python"):
        app.select("python", "预检")
    # 只改本测试独占的库。迁移标记留在 WAL，拒绝后由测试写回原值。
    with closing(sqlite3.connect(database, autocommit=True)) as db:
        assert db.execute("PRAGMA journal_mode").fetchone() == ("wal",)
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        db.execute("PRAGMA user_version=16")
        wal = database.with_name(database.name + "-wal")
        before = [_digest(p) for p in (database, wal)]
        app.select("python", "迁移版本")
        assert before == [_digest(p) for p in (database, wal)]
        db.execute("PRAGMA user_version=15")
    marker = app.data / "pending.migration"
    marker.write_text("interrupted")
    app.select("python", "迁移文件")
    marker.unlink()
    module = previous / "env/.venv/lib/python3.15/site-packages/ghrah_kernel/__init__.py"
    with _missing(module):
        app.select("python", "业务模块")
    app.command("ref", "--restore-snapshot", "--yes", error="禁止直接覆盖")


def _early_failure(app, previous):
    failed = app.select("rust")
    with _missing(app.root / ".kernel-recovery.json"):
        app.command("start", error="缺少对应安装代")
    with _missing(app.data):
        app.command("start", error="数据根已变化")
    migration = app.data / "migration.pending"
    migration.touch()
    row = app.launch(fail=True)
    assert "迁移文件" in row["error"]
    assert app.current.resolve() == failed and app.good.resolve() == previous
    migration.unlink()
    app.events.append({"rejected_after_selection": row["error"]})
    with _missing(failed / "env/.venv/bin/python"):
        row = app.launch(fail=True)
        assert "python" in row["error"]
        assert "上一安装代不能作为回退目标" in Path(row["log"]).read_text()
        assert app.current.resolve() == failed and app.good.resolve() == previous
        for _ in range(100):
            if not psutil.pid_exists(row["pid"]):
                break
            time.sleep(0.02)
        assert not psutil.pid_exists(row["pid"])
    app.command("ref", "--restore-snapshot", "--yes", error="跨内核恢复")
    assert app.current.resolve() == failed
    assert app.select("python") == previous
    assert Path(row["log"]).is_file() and failed.is_dir()
    app.events.append({"failed_before_init": failed.name, "diagnostic": row["error"]})


@pytest.mark.parametrize(
    "name",
    ["subject-project", "agent-room", "kernel-only", "core-minimal", "subject-abilities", "ghrah"],
)
def test_round_trip(tmp_path, name):
    """每版均验证真实内核身份、独占、回收和数据根。项目版另验迁移与业务写入。"""
    app = _Instance(tmp_path, name)
    project = name == "subject-project"
    previous = app.select("python")
    with app.running("python") as row:
        if project:
            first = _project(row, "project-create", request_id="before", name="切换前")
    original = {p: p.stat().st_ino for p in app.data.rglob("*.sqlite3")}
    assert original
    if project:
        _early_failure(app, previous)
        with app.running("python") as row:
            assert _project(row, "project-list")["items"][0]["project_id"] == first["project_id"]
    app.select("rust")
    with app.running("rust") as row:
        if project:
            created = _project(row, "project-create", request_id="during", name="新数据")
            assert created["project_id"] != first["project_id"]
    if name == "core-minimal":
        path = app.data / "managed-core/core.sqlite3"
        with closing(sqlite3.connect(path, autocommit=True)) as db:
            db.execute("UPDATE agent_schema_versions SET version=2")
            app.select("python", "迁移记录")
            db.execute("UPDATE agent_schema_versions SET version=1")
            db.execute("CREATE TABLE future(id INTEGER PRIMARY KEY)")
            app.select("python", "结构不兼容")
            db.execute("DROP TABLE future")
    if project:
        _boundaries(app, app.data / "subject-project/project.sqlite3", previous)
    assert app.select("python") == previous
    with app.running("python") as row:
        if project:
            ids = [first["project_id"], created["project_id"]]
            # 先读回，再复用请求号确认去重账本也保留了。
            assert sorted(
                i["project_id"] for i in _project(row, "project-list")["items"]
            ) == sorted(ids)
            repeated = _project(row, "project-create", request_id="during", name="新数据")
            assert repeated["project_id"] == ids[1]
            assert len(_project(row, "project-list")["items"]) == 2
            app.events.append({"projects": ids, "duplicate": repeated["project_id"]})
    assert original == {p: p.stat().st_ino for p in app.data.rglob("*.sqlite3")}
    if folder := os.getenv("GHRAH_RECOVERY_EVIDENCE"):
        path = Path(folder) / (name + ".json")
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_text(json.dumps(app.events, ensure_ascii=False, indent=2) + "\n")


def test_reject_changed_reader():
    """拒绝未核验的写入者、数据投影、额外程序或未知字段。"""
    batch = Path(os.environ["GHRAH_RECOVERY_BATCH"])
    py, rs = [
        json.loads((batch / side / "releases/core-minimal/runtime-plan.json").read_bytes())
        for side in ("python", "rust")
    ]
    check_pair(py, rs)
    with pytest.raises(ToolchainError):
        check_pair(py, {**rs, "future": True})
    with pytest.raises(ToolchainError):
        check_pair(py, {**rs, "services": {}})
    rs["assembly"]["lock"]["members"][0]["sha256"] = "1" * 64
    with pytest.raises(ToolchainError):
        check_pair(py, rs)


def test_instance_model_configuration(tmp_path):
    """从真实端点配置产生实例库，核对双向回读及仅限该组合的格式约束。"""
    app = _Instance(tmp_path, "subject-abilities")
    previous = app.select("python")
    with app.running("python") as row:
        _post(
            row,
            "agentconf/provider-create",
            config={
                "name": "local",
                "provider_type": "openai",
                "base_url": "http://127.0.0.1:1/v1",
            },
        )
    name = "agentconf.sqlite3"
    inode = (app.data / name).stat().st_ino
    assert inspect_data(app.data, app.name, initialized=True)[name]["user_version"] == 6
    with pytest.raises(ToolchainError, match="未核验"):
        inspect_data(app.data, "ghrah", initialized=True)
    for i, sql in enumerate(("PRAGMA user_version=7", "CREATE TABLE future (id INTEGER)")):
        copy = tmp_path / f"changed-{i}"
        shutil.copytree(app.data, copy)
        with closing(sqlite3.connect(copy / name, autocommit=True)) as db:
            db.execute(sql)
        with pytest.raises(ToolchainError, match="迁移版本或结构"):
            inspect_data(copy, app.name, initialized=True)
    app.select("rust")
    with app.running("rust") as row:
        _post(
            row,
            "agentconf/endpoint-create",
            config={
                "name": "consumer",
                "provider_name": "local",
                "model_name": "local",
                "api_format": "openai.chat_completions",
            },
        )
    assert app.select("python") == previous
    with app.running("python") as row:
        endpoints = _post(row, "agentconf/endpoint-list", provider_name="local")["items"]
        assert [item["name"] for item in endpoints] == ["consumer"]
    assert (app.data / name).stat().st_ino == inode
