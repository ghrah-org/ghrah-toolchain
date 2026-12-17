# ghrah-toolchain

工具链提供 `ghrah` 命令，用于校验组件、服务和发行版清单，构建发布目录，以及管理具名实例。一次安装得到一个独立的版本目录，称为安装代。每个实例的 `current` 指向当前选用的安装代。

`main` 面向 ghrah v0.3。维护 v0.2 的工作区、`dev`、`ability` 和旧版容器部署请使用 `maint/v0.2`。两条线的命令同名，并行使用时请分别安装工具，使用独立的 `GHRAH_HOME`。旧实例请用原工具链停机，新版请用新实例名安装。

**运行边界**

- Supervisor 仍负责后台会话。安装代内的 Init 负责启动系统并报告就绪和停机结果。
- 单个服务可以在系统运行时控制。更换整个安装代仍需先停止实例，停机前请先确认 Agent 已经完成工作。

工具链需要 Python **3.15.x**，推荐使用 uv 进行开发与构建；前端构建还需要 pnpm 和 Node ≥26。工具链自身的 Python 版本与被部署发行版的 Python 环境分别管理。

**从源码仓库安装／更新需要系统 Git**，以及构建所需的 uv、pnpm 和 Node。Git 不需要成为所有用户命令的依赖：已安装实例的 start/stop/status/logs 直接使用安装产物。缺少 Git 时源码安装会给出提示，`self doctor` 可查看依赖路径；工具链不自动安装系统 Git。

## 安装 v0.3.0 Linux x86_64 候选

产品和工具链共用 [验收批次 48369066572](https://github.com/ghrah-org/ghrah-monorepo/actions/runs/48369066572)。请从同一次运行取得 `release-toolchain`、`release-summary` 和对应发行包，按汇总中的摘要安装 wheel 及发行版。 [候选的完整安装步骤](https://github.com/ghrah-org/ghrah-toolchain/tree/ci/t2-release#安装已验收的-v030-候选)

## 从源码安装工具链用于开发

克隆本仓库的默认分支并安装依赖。要构建 v0.3.0 发行版，请确认安装后的 `ghrah build --help` 列出 `--distribution-manifest`。

```sh
git clone https://github.com/ghrah-org/ghrah-toolchain
cd ghrah-toolchain
uv sync
uv run ghrah --help
```

在仓库外使用命令时，可以执行 `uv tool install --editable .` 安装开发版本。以下示例在 Linux 的独立安装域中运行，后续命令沿用同一个环境变量。

```sh
export GHRAH_HOME="$HOME/.ghrah-v03"
```

## 检查清单和构建发行版

`ghrah check` 与 `ghrah metadata` 都需要显式选择一份清单。校验所需的 Schema 随 wheel 分发。以下示例中的相对路径从运行时源码仓计算。

```sh
ghrah check --component-manifest ./component.toml
ghrah check --service-manifest ./services/names.toml
ghrah check --distribution-manifest ./distribution.toml --json
```

组件使用 Schema 3，服务使用 Schema 1，发行版使用 Schema 3。发行版的离线校验读取本地组件和随源码交付的服务定义。远端固定提交和构建生成的服务定义会在 `metadata` 中列为待解析引用，实际构建时解析并核验这些引用。

独立组件可从固定提交构建，支持组件 Schema 2 原型和新版 Schema 3。构建成功后发布带摘要的制品目录。 [组件清单与构建](docs/component-manifest.md)

```sh
ghrah build --repo . --ref commit:HEAD --component-manifest component.toml --out ./dist/component
```

新版发行版生成 `runtime-plan.json` 和它引用的组件交付目录。构建按跨组件依赖排序，任务从 `GHRAH_BUILD_INPUTS` 指定的索引读取已核验的依赖制品。启用新版运行描述的 Init 可以用 `--runtime-plan` 启动交付目录。安装代和具名实例管理继续沿用现有入口。

```sh
ghrah build --repo . --ref commit:HEAD \
  --distribution-manifest examples/ghrah/distribution.toml \
  --out ./dist/ghrah
```

已登记源码输入的组件可跨提交复用。默认缓存位于 `GHRAH_HOME/.cache/component-build-v1`，用 `--cache-dir` 可指定其他目录。用 `--no-cache` 重新执行所有组件构建，适合与增量产物对照。每次发布都生成 `build-receipt.json`，包含逐组件的构建或复用判据、实际制品来源和本次选择的上游摘要。

可以把同一发行版再次构建到原来的 `--out`。工具链按本次输入复用组件缓存，在暂存目录装配完整发行版，校验通过后替换旧交付。输出目录只放构建产物，其他文件请放在目录外。构建或校验出错时保留先前交付。

## 安装、启动和管理发行版实例

### 安装带运行描述的发布目录

包含 `runtime-plan.json` 的新版发布目录可直接安装为具名代。发行版的 Python 组件和依赖锁导出都使用运行 `ghrah build` 的解释器。`system.python_version` 声明构建兼容范围，`system.python` 记录本次构建的完整版本。安装和更新用这个完整版本创建代内虚拟环境。如果 uv 找不到该版本，可先用 `uv python install` 安装对应补丁，或用目标解释器重新构建发行版。

对带 `uv.lock` 的发行版源码，构建会附带 `runtime-requirements.txt`。已有发布目录也可用 `--requirements` 指定外部锁定依赖清单。

重复安装同一运行描述和依赖清单时复用当前安装代。重新构建后，两者有变化时可在实例停止后安装到原实例名，由工具链预检、保留数据并切换到新代。

```sh
ghrah distro install local --release ./dist/ghrah
ghrah distro start local
ghrah distro status local --json
ghrah distro logs local --tail 100
ghrah distro local service status --json
```

后台启动先返回会话记录。等实例进入 `running` 后，可在状态中查看 Observer 地址，用服务状态命令列出服务标识。

服务级的 `start/stop` 改变当次运行，`enable/disable` 持久化下次开机的选择。安装代可独立部署，预检读取实例数据根上的 SQLite 策略，校验发行版的有效开机图，再切换 `current`。空数据根可直接首装。

## 更新已安装实例

从已有发布目录更新时，`--check` 比较运行描述和依赖清单共同决定的安装代身份。

```sh
ghrah distro update local --release ./dist/ghrah-next --check
ghrah distro stop local
ghrah distro update local --release ./dist/ghrah-next
ghrah distro start local
```

也可以从源码更新。`--check` 仅比较源码提交，不执行构建。

```sh
ghrah distro update local --repo . --check
ghrah distro stop local
ghrah distro update local --repo .
ghrah distro start local
```

省略 `--release` 时，`update` 先解析候选提交（省略 `--ref` 时用 `HEAD`），按 `examples/ghrah/distribution.toml` 构建发行版交付目录（默认落在 `GHRAH_HOME/.cache/update-build-v1/<实例>/<提交前 7 位>`，`--out` 可覆盖），再走同一条安装流程切换。源码仓依次取 `--repo`、环境变量 `GHRAH_MONOREPO_ROOT`、实例 `distro.toml` 的 `distro.repo.path`／`distro.repo.url`；都没有时，当前目录是 Git 仓就用当前目录，否则在当前目录的一级子目录里找唯一含所选清单的 Git 仓（例如工作区根目录下的 `ghrah-monorepo/`），命中后把该路径写回实例的 `distro.repo.path`，之后在任意目录更新都不再需要参数。`--ref` 接受分支、标签、提交编号和 `HEAD`，`--fetch` 在构建前执行 `git fetch --all`，`--cache-dir`／`--no-cache` 控制组件缓存，`--distribution-manifest` 指定所选提交中相对仓根的清单。实例须先停止；未安装的实例名会直接报错。

实际换代会预检候选代，保存数据快照并切换 `current`。候选未就绪时可回退到通过预检的 `last-good`。若候选已就绪，可在停机后用保留的正式发布目录显式装回。正常换代共享实例数据根上的开机策略。

## 配置实例与 CLI

实例配置保存在 `<GHRAH_HOME>/<实例>/distro.toml`；CLI 偏好保存在 `<GHRAH_HOME>/config.toml`，缺省根为 `~/.ghrah`。业务模型、Project 和 Agent 设置仍由运行时自己的 API／UI 管理。

实例需要固定 Subject 启动环境时，可以在 `distro.toml` 中配置字符串表。下次启动和重启会读取该表，实例配置优先于启动 shell 中的同名变量。

```toml
[runtime.env]
GHRAH_SUBJECT_ABILITY_SOURCE = "builtin"
```

该表只接受 `GHRAH_SUBJECT_` 前缀的字符串变量。运行时的服务配置由发行版提供。工具链不再注入旧版 Ability 安装根，也不再设置 Subject 与 WebUI 的监听端口。

```sh
ghrah distro config show local
ghrah distro config get local data.snapshot_keep --json
ghrah distro stop local
ghrah distro config set local data.snapshot_keep 4
ghrah distro default local
ghrah self config show
ghrah self doctor
```

## 验证

```sh
uv run pytest -q
uv run pytest -q -m integration
uv run ruff check src tests
uv run ruff format --check src tests
uv build
```

默认测试使用临时安装域。集成测试额外执行 uv 与 pnpm 的真实组件构建。
