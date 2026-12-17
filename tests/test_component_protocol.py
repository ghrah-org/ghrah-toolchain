# SPDX-License-Identifier: Apache-2.0
"""单动作说明的命令行验收。"""

import json
import shutil
import subprocess

import pytest
import yaml
from jsonschema import Draft202012Validator

from ghrah_toolchain.cli import main

SERVICE = """
kind="service"
schema=1
id="demo"
provider="demo"
service_kind="demo"
entry={type="python-module", artifact="wheel", module="demo"}
[schemes.item]
contract="demo.item/v1"
actions=["get","save"]
[schemes.lifecycle]
contract="ghrah.service-lifecycle/v1"
actions=["publish_ui"]
[observer.web]
module="demo.js"
node="demo.view"
scheme="item"
resource="/browser"
[observer.web.routes]
get={method="POST",path="/api/demo/get",action="get"}
"""
PYTHON = '''
from typing import Annotated, TypedDict, Literal
from pydantic import Field

class Result(TypedDict):
    state: Literal["ready", "pending"]

async def get(principal: str, /, *, limit: Annotated[int, Field(ge=1, le=20)] = 10) -> Result:
    """读取条目。"""
    raise AssertionError("不得执行处理器")

handlers = {"get": {"handler": get, "context": ["principal"]}}
'''
NOTES = """
actions:
  get:
    kind: query
    semantics: 按编号排序。
    preconditions: [已登录]
    errors: {NOT_FOUND: 条目不存在。}
    idempotency: 只读。
    retry: 可以重试。
    constraints: [仅限本人。]
    input_constraints: {limit: {description: 每页条数}}
    example: {limit: 3}
"""


@pytest.fixture
def command(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "demo.toml").write_text(SERVICE)
    (tmp_path / "demo.py").write_text(PYTHON)
    (tmp_path / "notes.yaml").write_text(NOTES)

    def run(*args):
        return main(
            ["component", "protocol", "--service-manifest", "demo.toml", "--scheme", "item", *args]
        )

    return run


def test_python_handler(command, capsys):
    assert command("--python", "demo.py", "--action", "get", "--supplement", "notes.yaml") == 0
    doc = yaml.safe_load(capsys.readouterr().out)
    assert doc["action"] == "get" and doc["contract"] == "demo.item/v1"
    assert doc["description"] == "读取条目。"
    assert doc["context"] == ["principal"] and doc["retry"] == "可以重试。"
    assert doc["http"] == [
        dict(
            feature="web",
            route="get",
            resource="/browser",
            action="get",
            method="POST",
            path="/api/demo/get",
        )
    ]
    assert doc["errors"] == {"NOT_FOUND": "条目不存在。"}
    inputs = doc["input"]
    assert list(inputs["properties"]) == ["limit"]
    limit = inputs["properties"]["limit"]
    assert (limit["default"], limit["description"]) == (10, "每页条数")
    validator = Draft202012Validator(inputs)
    assert validator.is_valid({}) and validator.is_valid({"limit": 20})
    for invalid in [{"limit": 0}, {"limit": 21}, {"principal": "fake"}]:
        assert not validator.is_valid(invalid)
    assert not Draft202012Validator(doc["output"]).is_valid({"state": "bad"})


def test_component_and_feature_selection(command, tmp_path, capsys):
    (tmp_path / "component.toml").write_text("""
kind = "component"
schema = 3
id = "sample"
version = "1.0.0"
[artifacts.service]
kind = "assets"
format = "ghrah-service"
path = "demo.toml"
""")
    (tmp_path / "demo.toml").write_text(
        SERVICE
        + """
[observer.admin]
module = "panel.js"
node = "panel.view"
scheme = "item"
routes.read = {method="GET",path="/api/admin/get",action="get"}
"""
    )
    args = [
        "component",
        "protocol",
        "--component-manifest",
        "component.toml",
        "--scheme",
        "item",
        "--python",
        "demo.py",
        "--action",
        "get",
    ]
    assert main(args) == 0
    assert [r["feature"] for r in yaml.safe_load(capsys.readouterr().out)["http"]] == [
        "admin",
        "web",
    ]
    assert main([*args, "--feature", "admin"]) == 0
    (route,) = yaml.safe_load(capsys.readouterr().out)["http"]
    assert route["method"] == "GET" and route["resource"] == "/"


def test_upload_steps(command, tmp_path):
    (tmp_path / "demo.toml").write_text(
        SERVICE.replace('["get","save"]', '["get","save","add","done","cancel"]')
        + """
[observer.web.routes.upload-file]
method="POST"
path="/api/demo/upload"
action="save"
upload={append="add",finish="done",abort="cancel",max_bytes=512}
"""
    )
    record = dict(description="上传", input={"type": "object"}, output={"type": "object"})
    names = ["save", "add", "done", "cancel"]
    (tmp_path / "data.json").write_text(json.dumps(dict.fromkeys(names, record)))
    assert command("--registry", "data.json", "--out", "out") == 0
    for name, step in zip(names, ["begin", "append", "finish", "abort"], strict=True):
        doc = yaml.safe_load((tmp_path / f"out/demo/item/{name}.yaml").read_text())
        (route,) = doc["http"]
        assert route["step"] == step and route["upload"]["max_bytes"] == 512


def test_one_action_can_precede_annotation_of_others(command, tmp_path, capsys):
    (tmp_path / "demo.py").write_text(PYTHON + "\nhandlers['save'] = lambda data: data\n")
    assert command("--python", "demo.py", "--action", "get") == 0
    assert yaml.safe_load(capsys.readouterr().out)["action"] == "get"
    assert command("--python", "demo.py", "--out", "out") != 0
    assert "save" in capsys.readouterr().err
    assert not (tmp_path / "out").exists()


def test_check_is_readonly(command, tmp_path, capsys):
    args = ["--python", "demo.py", "--out", "out"]
    assert command(*args, "--complete") != 0
    assert "save" in capsys.readouterr().err
    assert command(*args, "--check") != 0
    assert not (tmp_path / "out").exists()
    assert command(*args) == command(*args, "--check") == 0
    path = tmp_path / "out/demo/item/get.yaml"
    path.with_name("old.yaml").write_text("old")
    assert command(*args, "--check") != 0
    assert command(*args, "--check", "--action", "get") == 0
    path.write_text("changed")
    assert command(*args, "--check", "--action", "get") != 0
    assert path.read_text() == "changed"


@pytest.mark.parametrize(
    ("bad", "message"),
    [
        ("get: {http: []}", "自动维护"),
        ("get: {input_constraints: {limit: {maximum: 50}}}", "冲突"),
        ("get: {example: {limit: 0}}", "example"),
        ("get: {retry: a, retry: b}", "重复"),
        ("typo: {}", "处理器"),
    ],
)
def test_supplement_errors(command, tmp_path, capsys, bad, message):
    (tmp_path / "notes.yaml").write_text("actions:\n  " + bad)
    assert command("--python", "demo.py", "--supplement", "notes.yaml", "--out", "out") != 0
    assert message in capsys.readouterr().err
    assert not (tmp_path / "out").exists()


def test_public_output(command, tmp_path, capsys):
    (tmp_path / "demo.py").write_text(PYTHON.replace("-> Result", "-> dict"))
    args = ["--python", "demo.py", "--action", "get"]
    assert command(*args) != 0
    assert "output" in capsys.readouterr().err
    (tmp_path / "notes.yaml").write_text("actions: {get: {output: {type: boolean}}}")
    assert command(*args, "--supplement", "notes.yaml") == 0
    assert yaml.safe_load(capsys.readouterr().out)["output"] == {"type": "boolean"}


def test_offline_registry(command, tmp_path, capsys):
    path = tmp_path / "handlers.json"
    args = ["--registry", path.name, "--out", "out", "--complete"]
    record = dict(description="查询", input={"type": "object"}, output={"type": "string"})
    for key, output, error in [
        ("typo", {}, "未声明"),
        ("save", {"$ref": "#/missing"}, "未解析"),
        ("save", {"$ref": "https://example.org/type"}, "文档内引用"),
        ("save", {"type": "oops"}, "无效"),
    ]:
        path.write_text(json.dumps({"get": record, key: {**record, "output": output}}))
        assert command(*args) != 0
        assert error in capsys.readouterr().err
        assert not (tmp_path / "out").exists()
    nested = {
        "type": "object",
        "properties": {"$ref": {"$ref": "#/$defs/identifier"}},
        "$defs": {"identifier": {"type": "string"}},
    }
    path.write_text(json.dumps({"get": record, "save": {**record, "output": nested}}))
    assert command(*args) == 0
    doc = yaml.safe_load((tmp_path / "out/demo/item/save.yaml").read_text())
    assert doc["http"] == [] and doc["output"] == nested


@pytest.mark.skipif(not shutil.which("node"), reason="需要 Node")
@pytest.mark.parametrize("extension", ["mjs", "ts"])
def test_node_handler(command, tmp_path, capsys, extension):
    if extension == "ts":
        if subprocess.run(
            ["node", "-p", "require.resolve('typescript')"], capture_output=True
        ).returncode:
            pytest.skip("需要组件本地的 TypeScript")
        code = """
        /** 读取条目。 */
        async function get(body: {limit?: number}): Promise<{state: "ready" | "pending"}> {
            throw new Error("不执行");
        }
        export const handlers = {get};
        """
    else:
        code = """
        export async function handlers() {
          return new Map([["get", {
            handler() { throw Error("不执行"); },
            description: "读取条目。",
            input: {type:"object",properties:{limit:{type:"integer"}},additionalProperties:false},
            output: {toJSONSchema({io}) {
              if (io !== "output") throw Error("方向错误");
              return {type:"object",properties:{state:{enum:["ready","pending"]}},
                      required:["state"]};
            }}
          }]]);
        }
        """
    path = tmp_path / f"handlers.{extension}"
    path.write_text(code)
    for flag, name in [("--node", path.name), ("--python", "demo.py")]:
        assert command(flag, name, "--action", "get") == 0
        doc = yaml.safe_load(capsys.readouterr().out)
        assert doc["description"] == "读取条目。"
        inputs = Draft202012Validator(doc["input"])
        outputs = Draft202012Validator(doc["output"])
        assert inputs.is_valid({}) and inputs.is_valid({"limit": 2})
        assert not inputs.is_valid({"limit": "2"})
        assert outputs.is_valid({"state": "ready"})
        assert not outputs.is_valid({"state": "bad"})
