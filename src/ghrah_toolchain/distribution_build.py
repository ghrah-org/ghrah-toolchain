# SPDX-License-Identifier: Apache-2.0
"""以固定的组件源码构建、校验和原子交付新版发行版。"""

import json
import sys
import tarfile
import tempfile
import tomllib
from contextlib import ExitStack
from graphlib import TopologicalSorter
from pathlib import Path

from ghrah_toolchain.build import _archive_source, _sha256_file, normalize_commit
from ghrah_toolchain.component import load_component, relative_path
from ghrah_toolchain.component_build import (
    build_component,
    build_snapshot,
    prepare_tasks,
    verify_component_artifacts,
)
from ghrah_toolchain.component_cache import (
    ComponentCache,
    artifact_digest,
    build_environment,
    build_fingerprint,
    scope_snapshot,
)
from ghrah_toolchain.distribution import Distribution, load_distribution
from ghrah_toolchain.errors import BuildError
from ghrah_toolchain.manifest import _acyclic, _reference
from ghrah_toolchain.process import run_command
from ghrah_toolchain.release_output import (
    PINS,
    PLAN,
    RECEIPT,
    lock_release,
    publish_release,
    validate_replacement,
)
from ghrah_toolchain.repository import RemoteRepository, RepositorySource
from ghrah_toolchain.runtime_plan import assemble_runtime_plan


def _snapshot(repo: Path, commit: str, directory: Path) -> Path:
    directory.mkdir()
    try:
        return _archive_source(repo, commit, directory)
    except tarfile.TarError as exc:
        raise BuildError(f"无法解包源码 {commit}: {exc}") from exc


def _sources(distribution: Distribution, repo: Path, commit: str, stage: Path, stack: ExitStack):
    components = distribution.components.copy()
    origins = {}
    remotes = {}
    for name, ref in sorted(distribution.data["components"].items()):
        if git := ref.get("git"):
            location = RepositorySource.parse(git["url"])
            if location not in remotes:
                cache = RemoteRepository(stage, location)
                remotes[location] = stack.enter_context(
                    cache.prepare(refresh=False, allow_clone=True)
                )
            source_repo = remotes[location]
            sha = normalize_commit(source_repo, git["commit"])
            if sha != git["commit"].lower():
                raise BuildError(f"components.{name}.git.commit: 要求完整提交 ID")
            source_root = _snapshot(source_repo, sha, stage / f"remote-{name}")
            relative = relative_path(ref["manifest"], f"components.{name}.manifest")
            component = load_component(source_root / relative, root=source_root)
            if component.data["schema"] != 3 or component.data["id"] != name:
                raise BuildError(f"components.{name}.manifest: 必须声明同名组件 Schema 3")
            components[name] = component
            origins[name] = (source_repo, sha)
        else:
            origins[name] = (repo, commit)
    return components, origins


def _component_groups(source: Path, components: dict) -> list[str]:
    """从发行方自己的锁中选入已声明的组件运行依赖组。"""
    project = source / "pyproject.toml"
    if not project.is_file():
        return []
    with project.open("rb") as file:
        groups = tomllib.load(file).get("dependency-groups", {})
    options = []
    for name in sorted(components):
        group = f"component-{name}"
        if group in groups:
            options.extend(("--group", group))
    return options


def build_distribution(
    repo: Path, ref: str, manifest: str, out: Path, *, cache_dir: Path | None = None
) -> dict:
    """构建所有已选组件，校验交付记录后发布运行描述及其相对路径。"""
    python = str(Path(sys.executable).resolve())
    relative = relative_path(manifest, "发行版清单")
    commit = normalize_commit(repo, ref)
    out = out.parent.resolve() / out.name
    if cache_dir is not None and cache_dir.resolve().is_relative_to(out):
        raise BuildError("组件缓存须位于发行版交付目录外")
    out.parent.mkdir(parents=True, exist_ok=True)
    with (
        lock_release(out),
        tempfile.TemporaryDirectory(prefix=f".{out.name}-", dir=out.parent) as temp,
        ExitStack() as stack,
    ):
        stage = Path(temp)
        source = _snapshot(repo, commit, stage / "local")
        distribution = load_distribution(source / relative, root=source)
        validate_replacement(out, distribution.data["id"])
        components, origins = _sources(distribution, repo, commit, stage, stack)
        dependencies = {}
        for name, component in sorted(components.items()):
            graph = set(component.data.get("build", {}).get("depends_on", []))
            for dependency in sorted(graph):
                _reference(components, dependency, f"{component.path}:build.depends_on")
            dependencies[name] = sorted(graph)
        _acyclic(dependencies, f"{distribution.path}:components")
        release = stage / "release"
        output_dirs = {name: release / "components" / name for name in components}
        digests = {}
        receipts = {}
        cache = ComponentCache(cache_dir) if cache_dir is not None else None
        binaries = {}
        for name in TopologicalSorter(dependencies).static_order():
            component = components[name]
            git_repo, sha = origins[name]
            inputs = {key: output_dirs[key] for key in dependencies[name]}
            upstream = {
                key: {
                    "manifest_sha256": digests[key],
                    "artifacts_sha256": receipts[key]["artifacts_sha256"],
                }
                for key in inputs
            }
            directory = output_dirs[name]
            record = None
            key = None
            reason = "unscoped-source"
            build = component.data.get("build", {})
            uses_uv = any(
                task["backend"] == "uv" for task in component.data.get("tasks", {}).values()
            )
            if build.get("source_inputs"):
                scratch = stage / "build" / name
                scratch.mkdir(parents=True)
                directory.parent.mkdir(parents=True, exist_ok=True)
                scoped, source_digest = scope_snapshot(component, scratch / "source")
                environment = build_environment(scoped)
                prepared = prepare_tasks(scoped, environment=environment)
                if uses_uv and not build.get("uv_constraints"):
                    reason = "unlocked-uv-build-dependencies"
                else:
                    key = build_fingerprint(
                        scoped,
                        source_digest,
                        prepared[2],
                        {key: data["artifacts_sha256"] for key, data in upstream.items()},
                        environment,
                        binaries,
                    )
                    reason = "cache-disabled"
                    if cache is not None:
                        record, reason = cache.materialize(key, name, directory)
                action = "reuse" if record is not None else "build"
                if record is None:
                    record = build_snapshot(
                        scoped,
                        sha,
                        directory,
                        scratch,
                        inputs=inputs,
                        prepared=prepared,
                        environment=environment,
                        python=python,
                    )
                    if cache is not None and key is not None:
                        cache.publish(key, name, directory, record)
            else:
                action = "build"
                record = build_component(
                    git_repo,
                    sha,
                    component.path.relative_to(component.root).as_posix(),
                    directory,
                    inputs=inputs,
                    python=python,
                )
            digests[name] = _sha256_file(directory / "manifest.json")
            receipts[name] = {
                "action": action,
                **({"license": record["license"]} if "license" in record else {}),
                "reason": reason,
                "fingerprint": key,
                "requested_commit": sha,
                "producer_commit": record["commit"],
                "manifest_sha256": digests[name],
                "artifacts_sha256": artifact_digest(directory, record),
                "dependencies": upstream,
            }
        deliveries = {}
        for name, directory in sorted(output_dirs.items()):
            if _sha256_file(directory / "manifest.json") != digests[name]:
                raise BuildError(f"components.{name}: 依赖制品记录在构建中发生变化")
            deliveries[name] = (directory, verify_component_artifacts(directory))
            if artifact_digest(*deliveries[name]) != receipts[name]["artifacts_sha256"]:
                raise BuildError(f"components.{name}: 依赖制品在构建中发生变化")
        built = Distribution(distribution.path, distribution.data, components, deliveries)
        built.check()
        plan = assemble_runtime_plan(built, release, commit, digests)
        if (source / "uv.lock").is_file():
            exported = run_command(
                [
                    "uv",
                    "export",
                    "--locked",
                    "--python",
                    python,
                    "--no-dev",
                    *_component_groups(source, components),
                    "--no-emit-workspace",
                    "--no-hashes",
                    "--no-header",
                    "--no-annotate",
                ],
                cwd=source,
            )
            (release / PINS).write_text(exported.stdout, encoding="utf-8")
        (release / RECEIPT).write_text(
            json.dumps(
                {"schema": 1, "source_commit": commit, "components": receipts},
                ensure_ascii=False,
                sort_keys=True,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        (release / PLAN).write_text(
            json.dumps(plan, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + "\n",
            encoding="utf-8",
        )
        try:
            publish_release(release, out)
        except OSError as exc:
            raise BuildError(f"无法发布发行版交付目录 {out}: {exc}") from exc
    return plan
