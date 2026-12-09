# SPDX-License-Identifier: Apache-2.0
"""以固定的组件源码构建、校验和原子交付新版发行版。"""

import json
import tarfile
import tempfile
from contextlib import ExitStack
from graphlib import TopologicalSorter
from pathlib import Path

from ghrah_toolchain.build import _archive_source, _sha256_file, normalize_commit
from ghrah_toolchain.component import load_component, relative_path
from ghrah_toolchain.component_build import build_component, verify_component_artifacts
from ghrah_toolchain.distribution import Distribution, load_distribution
from ghrah_toolchain.errors import BuildError
from ghrah_toolchain.manifest import _acyclic, _reference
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


def build_distribution(repo: Path, ref: str, manifest: str, out: Path) -> dict:
    """构建所有已选组件，校验交付记录后发布运行描述及其相对路径。"""
    relative = relative_path(manifest, "发行版清单")
    commit = normalize_commit(repo, ref)
    out = out.parent.resolve() / out.name
    if out.exists() or out.is_symlink():
        raise BuildError(f"发行版交付目录已存在: {out}")
    out.parent.mkdir(parents=True, exist_ok=True)
    with (
        tempfile.TemporaryDirectory(prefix=f".{out.name}-", dir=out.parent) as temp,
        ExitStack() as stack,
    ):
        stage = Path(temp)
        source = _snapshot(repo, commit, stage / "local")
        distribution = load_distribution(source / relative, root=source)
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
        for name in TopologicalSorter(dependencies).static_order():
            component = components[name]
            git_repo, sha = origins[name]
            build_component(
                git_repo,
                sha,
                component.path.relative_to(component.root).as_posix(),
                output_dirs[name],
                inputs={key: output_dirs[key] for key in dependencies[name]},
            )
            digests[name] = _sha256_file(output_dirs[name] / "manifest.json")
        deliveries = {}
        for name, directory in sorted(output_dirs.items()):
            if _sha256_file(directory / "manifest.json") != digests[name]:
                raise BuildError(f"components.{name}: 依赖制品记录在构建中发生变化")
            deliveries[name] = (directory, verify_component_artifacts(directory))
        built = Distribution(distribution.path, distribution.data, components, deliveries)
        built.check()
        plan = assemble_runtime_plan(built, release, commit, digests)
        (release / "runtime-plan.json").write_text(
            json.dumps(plan, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + "\n",
            encoding="utf-8",
        )
        try:
            release.rename(out)
        except OSError as exc:
            raise BuildError(f"无法发布发行版交付目录 {out}: {exc}") from exc
    return plan
