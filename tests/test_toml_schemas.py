# SPDX-License-Identifier: Apache-2.0

import json
from importlib.resources import files

import pytest
from jsonschema import Draft202012Validator
from mei.cli import main as mei

from ghrah_toolchain.cli import main
from ghrah_toolchain.component import load_component
from ghrah_toolchain.distribution import load_distribution
from ghrah_toolchain.errors import BuildError
from ghrah_toolchain.manifest import ManifestError
from ghrah_toolchain.runtime_plan import _service_plan
from ghrah_toolchain.service import load_service

COMPONENT = """
kind = "component"
schema = 3
id = "demo"
version = "0.3.0-alpha.0"

[artifacts.kernel]
kind = "package"
format = "wheel"
path = "wheels/ghrah_kernel-*.whl"

[artifacts.names]
kind = "assets"
format = "ghrah-service"
path = "services/names.toml"

[artifacts.catalog]
kind = "assets"
format = "ghrah-service"
path = "services/catalog.toml"

[artifacts.client]
kind = "assets"
format = "ghrah-service"
path = "services/client.toml"
"""

NAMES = """
kind = "service"
schema = 1
id = "names"
provider = "namespace"
service_kind = "namespace"
entry = { type = "python-module", artifact = "kernel", module = "ghrah_kernel.integration.entry" }
schemes.ns = { contract = "ghrah.namespace/v1", actions = ["bind", "unbind", "inspect"] }
"""

CATALOG = """
kind = "service"
schema = 1
id = "catalog"
provider = "catalog"
service_kind = "agentconf"
entry = { type = "python-module", artifact = "kernel", module = "catalog" }
schemes.directory = { contract = "demo.catalog/v1", actions = ["list_models", "write_model"] }
exports.models = { scheme = "directory", actions = ["list_models"] }
"""

CLIENT = """
kind = "service"
schema = 1
id = "client"
provider = "client"
service_kind = "client"
entry = { type = "python-module", artifact = "kernel", module = "client" }
schemes.lifecycle = { contract = "ghrah.service-lifecycle/v1", actions = ["ready"] }

[imports.models]
contract = "demo.catalog/v1"
actions = ["list_models"]
mount_setting = "/model_directory"
"""

DISTRIBUTION = """
kind = "distribution"
schema = 3
id = "demo"
version = "0.3.0"
components.demo.manifest = "component.toml"
components.ghrah-service-manager.manifest = "service-manager.toml"
system.kernel = { component = "demo", artifact = "kernel" }
system.names = "name-service"
boot.enabled = ["name-service", "client"]
services.name-service = { component = "demo", definition = "names" }

[services.catalog]
component = "demo"
definition = "catalog"
bindings.directory = { scheme = "directory", path = "/scheme/catalog/default" }

[services.client]
component = "demo"
definition = "client"
imports.models = { service = "catalog", binding = "directory", export = "models" }
"""


@pytest.fixture
def edition(tmp_path):
    (tmp_path / "services").mkdir()
    for filename, content in {
        "component.toml": COMPONENT,
        "service-manager.toml": (
            'kind = "component"\nschema = 3\nid = "ghrah-service-manager"\n'
            'version = "0.3.0"\n[artifacts.wheel]\nkind = "package"\n'
            'format = "wheel"\npath = "wheels/ghrah_service_manager-*.whl"\n'
        ),
        "services/names.toml": NAMES,
        "services/catalog.toml": CATALOG,
        "services/client.toml": CLIENT,
        "distribution.toml": DISTRIBUTION,
    }.items():
        (tmp_path / filename).write_text(content, encoding="utf-8")
    return tmp_path


@pytest.mark.parametrize("loader", ["executable", "node-script"])
def test_non_python_loader_assembly(edition, loader):
    program = (
        'kind="executable"\ntarget="linux-x86_64"\nabi="gnu"'
        if loader == "executable"
        else 'kind="assets"\nformat="node-script"'
    )
    (edition / "component.toml").write_text(
        COMPONENT.replace("schema = 3", "schema = 4")
        + f'\n[artifacts.program]\n{program}\npath="server"\n'
    )
    (edition / "services/catalog.toml").write_text(
        CATALOG.replace("schema = 1", "schema = 2").replace(
            'type = "python-module", artifact = "kernel", module = "catalog"',
            f'artifact="program", loader.id="{loader}", loader.schema=1, '
            'loader.options.args=["run"]',
        )
    )
    dist = load_distribution(edition / "distribution.toml")
    dist.deliveries["demo"] = (edition, {"artifacts": {"program": {"path": "server"}}})
    if loader == "node-script":
        with pytest.raises(BuildError, match="Node"):
            _service_plan(dist, "catalog", edition)
    else:
        service = _service_plan(dist, "catalog", edition)
        assert service["entry"] == {"type": "executable", "path": "server", "args": ["run"]}


def test_versioned_runtime_options(edition):
    path = edition / "distribution.toml"
    source = (
        DISTRIBUTION.replace(
            "schema = 3",
            """schema = 4
system.runtime.id = "python"
system.runtime.schema = 1
system.runtime.options.version = "==3.15.*"
system.runtime.options.caller_ipc = "threaded"
""",
        )
        + """
runtime.id = "python"
runtime.schema = 1
runtime.options.caller_ipc = "nonblocking"
"""
    )
    path.write_text(source)
    dist = load_distribution(path)
    assert dist.system_plan()["python_version"] == "==3.15.*"
    assert dist.system_plan()["python_caller_ipc"] == "threaded"
    assert "runtime" not in dist.system_plan()
    assert "python_version" not in dist.data["system"]
    assert dist.runtime_options("client") == {"python_caller_ipc": "nonblocking"}
    assert dist.runtime_options("catalog") == {}
    for invalid in (
        source + 'python_caller_ipc = "threaded"',
        source.replace("system.runtime.options.version", "system.python_version"),
        source.replace("system.runtime.schema = 1", "system.runtime.schema = 1.0"),
        source.replace("==3.15.*", "bad"),
        source.replace('"python"', '"other"'),
        source.replace("schema = 4", "schema = 3"),
    ):
        path.write_text(invalid)
        with pytest.raises(ManifestError):
            load_distribution(path)


def test_packaged_schemas_and_offline_entry_points(edition, capsys, monkeypatch):
    for name in (
        "component-v3",
        "service-v1",
        "distribution-v3",
        "component-v4",
        "service-v2",
        "distribution-v4",
    ):
        resource = files("mei").joinpath("schemas", f"{name}.json")
        Draft202012Validator.check_schema(json.loads(resource.read_text()))

    def no_exec(*_args, **_kwargs):
        pytest.fail("离线校验不应执行构建或获取 Git 来源")

    monkeypatch.setattr("subprocess.run", no_exec)
    for name, flag, version, kind in (
        ("component.toml", "--component-manifest", 3, "component"),
        ("services/client.toml", "--service-manifest", 1, "service"),
        ("distribution.toml", "--distribution-manifest", 3, "distribution"),
    ):
        assert main(["metadata", flag, str(edition / name)]) == 0
        metadata = json.loads(capsys.readouterr().out)
        assert metadata["scope"] == kind
        assert metadata["data"]["schema"] == version
    assert metadata["data"]["unresolved_service_definitions"] == []
    assert metadata["data"]["component_licenses"] == {}


def test_metadata_reports_only_declared_component_licenses(edition, capsys):
    path = edition / "component.toml"
    path.write_text('license = "mit OR agpl-3.0-only"\n' + COMPONENT)
    expected = "MIT OR AGPL-3.0-only"
    assert main(["metadata", "--component-manifest", str(path)]) == 0
    assert json.loads(capsys.readouterr().out)["data"]["license"] == expected
    assert main(["metadata", "--distribution-manifest", str(edition / "distribution.toml")]) == 0
    assert json.loads(capsys.readouterr().out)["data"]["component_licenses"] == {"demo": expected}


@pytest.mark.parametrize("command", ["check", "metadata"])
@pytest.mark.parametrize(
    ("flag", "name", "code"),
    [
        ("--component-manifest", "component.toml", 0),
        ("--service-manifest", "services/catalog.toml", 0),
        ("--component-manifest", "missing.toml", 3),
        ("--service-manifest", "component.toml", 3),
    ],
)
def test_mei_and_ghrah_manifest_results_match(edition, capsys, command, flag, name, code):
    args = [command, flag, str(edition / name), "--json"]
    assert mei(args) == code
    expected = capsys.readouterr()
    assert main(args) == code
    assert capsys.readouterr() == expected
    assert bool(json.loads(expected.out)["diagnostics"]) == bool(code)


@pytest.mark.parametrize("source", ["distribution", "component", "service"])
def test_mei_and_ghrah_protocol_sources_match(edition, capsys, source):
    registry = edition / "registry.json"
    registry.write_text(
        json.dumps(
            {
                "list_models": {
                    "description": "查询",
                    "input": {"type": "object"},
                    "output": {"type": "array"},
                }
            }
        )
    )
    path = edition / ("services/catalog.toml" if source == "service" else f"{source}.toml")
    args = [
        "protocol",
        f"--{source}-manifest",
        str(path),
        "--service",
        "catalog",
        "--scheme",
        "directory",
        "--action",
        "list_models",
        "--registry",
        str(registry),
    ]
    assert mei(args) == 0
    expected = capsys.readouterr()
    assert "demo.catalog/v1" in expected.out
    assert main(["component", *args]) == 0
    assert capsys.readouterr() == expected
    assert main(["component", *args, "--check", "--out", str(edition / "missing")]) != 0
    assert not (edition / "missing").exists()


@pytest.mark.parametrize("value", ['""', '"unknown-license"', '"GPL-3.0-only OR"', "42"])
def test_invalid_component_license(edition, value):
    path = edition / "component.toml"
    path.write_text(f"license = {value}\n" + COMPONENT)
    with pytest.raises(ManifestError, match="license"):
        load_component(path)


@pytest.mark.parametrize(
    ("filename", "old", "new", "error"),
    [
        ("component.toml", 'version = "0.3.0-alpha.0"', 'version = "0.3.0a0"', r":version:"),
        ("component.toml", 'kind = "component"', 'kind = "service"', r":kind:"),
        ("component.toml", "schema = 3", "schema = 3.0", r":schema:"),
        (
            "services/client.toml",
            'service_kind = "client"',
            'service_kind = "client"\nunknown = 1',
            "unknown",
        ),
        (
            "services/client.toml",
            'module = "client"',
            'module = "client", args = ["debug"]',
            "entry",
        ),
        ("services/names.toml", "schemes.ns", "schemes.other", "system.names"),
        (
            "services/names.toml",
            'actions = ["bind", "unbind", "inspect"] }',
            'actions = ["bind", "unbind", "inspect"] }\n[restart]\npolicy = "on-failure"',
            "system.names",
        ),
        (
            "services/client.toml",
            'mount_setting = "/model_directory"',
            'mount_setting = "/model_directory"\n[lifecycle]\nstart_timeout_ms = 30.0',
            "lifecycle.start_timeout_ms",
        ),
        (
            "services/names.toml",
            'service_kind = "namespace"',
            'service_kind = "ordinary"',
            "system.names",
        ),
        (
            "services/catalog.toml",
            'actions = ["list_models"]',
            'actions = ["missing"]',
            "exports.models.actions",
        ),
        (
            "services/client.toml",
            'actions = ["list_models"]',
            'actions = ["write_model"]',
            "imports.models",
        ),
        ("distribution.toml", '["name-service", "client"]', '["client"]', "system.names"),
        (
            "distribution.toml",
            'path = "/scheme/catalog/default"',
            'path = "/scheme/../default"',
            "path",
        ),
        ("distribution.toml", 'export = "models"', 'export = "missing"', "imports.models"),
        ("distribution.toml", 'component.toml"', '../component.toml"', "路径越界"),
    ],
)
def test_invalid_local_declarations(edition, filename, old, new, error):
    path = edition / filename
    content = path.read_text()
    assert old in content
    path.write_text(content.replace(old, new, 1))
    with pytest.raises(ManifestError, match=error):
        load_distribution(edition / "distribution.toml")


def test_cross_scheme_grant_requires_explicit_exception(edition):
    catalog = edition / "services/catalog.toml"
    content = CATALOG.replace(
        "exports.models",
        'schemes.alternate = { contract = "demo.alternate/v1", actions = ["list_models"] }\n'
        "exports.models",
    )
    catalog.write_text(content)
    path = edition / "distribution.toml"
    with pytest.raises(ManifestError, match="还会授予 Scheme alternate"):
        load_distribution(path)
    path.write_text(
        DISTRIBUTION
        + """
[[access]]
subject = "client"
resource = "catalog"
actions = ["list_models"]
reason = "两种资源遵循同一许可"
"""
    )
    load_distribution(path)


def test_component_rejects_a_source_artifact_outside_its_root(edition, tmp_path):
    outside = tmp_path.parent / f"{tmp_path.name}-outside.toml"
    outside.write_text(NAMES)
    link = edition / "services/names.toml"
    link.unlink()
    link.symlink_to(outside)
    with pytest.raises(ManifestError, match=r"artifacts.names.path.*路径越界"):
        load_component(edition / "component.toml")


def test_hard_dependency_projects_separately_from_import(edition):
    source = edition / "services/client.toml"
    source.write_text(CLIENT + '\n[dependencies.models]\ncomponent = "demo"\n')
    path = edition / "distribution.toml"
    path.write_text(DISTRIBUTION + '\ndependencies.models = "catalog"\n')
    with pytest.raises(ManifestError, match="boot.enabled.*catalog"):
        load_distribution(path)
    path.write_text(
        path.read_text().replace('"name-service", "client"', '"name-service", "client", "catalog"')
    )
    load_distribution(path)


def test_static_check_marks_pinned_external_sources_as_pending(edition, monkeypatch):
    def no_fetch(*_args, **_kwargs):
        pytest.fail("静态校验不应拉取 Git")

    monkeypatch.setattr("subprocess.run", no_fetch)
    path = edition / "distribution.toml"
    path.write_text(
        DISTRIBUTION.replace(
            'components.demo.manifest = "component.toml"',
            'components.demo = { manifest = "component.toml", git = { '
            f'url = "https://example.invalid/repo", commit = "{"1" * 40}" }} }}',
        )
    )
    metadata = load_distribution(path).metadata()
    assert metadata["unresolved_components"] == ["demo"]
    assert metadata["unresolved_service_definitions"] == ["catalog", "client", "name-service"]


def test_projection_cannot_overwrite_an_import_or_use_system_keys(edition):
    path = edition / "distribution.toml"
    projection = """
[projections.client.model]
to = "/model_directory/nested"
kind = "artifact"
component = "demo"
artifact = "kernel"
"""
    path.write_text(DISTRIBUTION + projection)
    with pytest.raises(ManifestError, match="重叠"):
        load_distribution(path)
    path.write_text(DISTRIBUTION + projection.replace("/model_directory/nested", "/identities"))
    with pytest.raises(ManifestError, match="保留字段 identities"):
        load_distribution(path)


def test_service_rejects_kernel_supplied_command_arguments(edition):
    path = edition / "services/client.toml"
    path.write_text(
        CLIENT.replace(
            'type = "python-module", artifact = "kernel", module = "client"',
            'type = "node-script", artifact = "kernel", args = ["--provider-fd=7"]',
        )
    )
    with pytest.raises(ManifestError, match="Kernel 注入"):
        load_service(path)


def test_component_checks_task_origin_and_cycles(edition):
    path = edition / "component.toml"
    path.write_text(
        COMPONENT
        + """
[tasks.a]
phase = "build"
backend = "command"
argv = ["true"]
depends_on = ["b"]
[tasks.b]
phase = "build"
backend = "command"
argv = ["true"]
depends_on = ["a"]
"""
    )
    with pytest.raises(ManifestError, match="依赖成环"):
        load_component(path)
