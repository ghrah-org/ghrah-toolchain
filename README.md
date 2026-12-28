# ghrah-toolchain

工具链提供 `ghrah` 命令，用于校验组件、服务和发行版清单，构建发布目录，以及管理具名实例。一次安装得到一个独立的版本目录，称为安装代。每个实例的 `current` 指向当前选用的安装代。

`main` 面向 ghrah v0.3。维护 v0.2 的工作区、`dev`、`ability` 和旧版容器部署请使用 `maint/v0.2`。两条线的命令同名，并行使用时请分别安装工具，使用独立的 `GHRAH_HOME`。旧实例请用原工具链停机，新版请用新实例名安装。

**运行边界**

- Supervisor 仍负责后台会话。安装代内的 Init 负责启动系统并报告就绪和停机结果。
- 单个服务可以在系统运行时控制。更换整个安装代仍需先停止实例，停机前请先确认 Agent 已经完成工作。

工具链需要 Python **3.15.x**，推荐使用 uv 进行开发与构建；前端构建还需要 pnpm 和 Node ≥26。工具链自身的 Python 版本与被部署发行版的 Python 环境分别管理。

**从源码仓库安装／更新需要系统 Git**，以及构建所需的 uv、pnpm 和 Node。Git 不需要成为所有用户命令的依赖：已安装实例的 start/stop/status/logs 直接使用安装产物。缺少 Git 时源码安装会给出提示，`self doctor` 可查看依赖路径；工具链不自动安装系统 Git。

新安装代在依赖校验通过后、Init 预检前，使用目标虚拟环境的解释器预编译服务及依赖。字节码按源文件内容校验，移除暂存路径。编译失败会中止安装或更新，原安装代保持不变。预览、启动和复用已有安装代不补编译。

## 从源码安装工具链用于开发

本地预览 `0.3.0a7` 使用 `mei==0.1.0a4`。在仓库根运行以下命令，`MEI_REPO` 指向选定的 mei 源码绝对路径。也可以把已核验的同一 wheel 放入 `wheelhouse/`。锁文件记录 wheel 的摘要，普通安装不会重锁。

```sh
export SOURCE_DATE_EPOCH=315532800
uv build --no-sources --wheel --build-constraints "$MEI_REPO/uv-build-constraints.txt" --out-dir wheelhouse "$MEI_REPO"
uv sync --locked
uv run --locked ghrah distro assemble --help
```

离线交付时一并提供两个 wheel 和导出的锁定依赖。以下示例在 Linux 的独立安装域中运行，后续命令沿用同一个环境变量。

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

组件使用 Schema 4，服务使用 Schema 2，发行版使用 Schema 4。旧版 3、1、3 保留独立读取规则。发行版的离线校验读取本地组件和随源码交付的服务定义。远端固定提交和构建生成的服务定义会在 `metadata` 中列为待解析引用，实际构建时解析并核验这些引用。

独立组件可从固定提交构建，支持组件 Schema 2 原型、3 和 4。构建成功后发布带摘要的制品目录。 [组件清单与构建](docs/component-manifest.md)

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

## 从已安装的七包生成发行版

Linux x86_64 上，`subject-project` 示例选择 Kernel、服务管理器、Core、Subject、Observer 后端、带主题的 Observer 界面和项目界面。`packages.toml` 指定成员、服务定义 ID、公开资源及其用途。原生 Python 依赖另由 uv 从同一源码版本的锁文件导出。运行时使用已安装的 wheel 和代内资源。

以下命令在运行时仓库根目录执行，假设已安装配套的 mei、ghrah，且 `MEI_ROOT` 指向装有上述七包的独立新格式安装根。离线运行需预先备好 Python 3.15 和 uv 依赖缓存。每次装配使用新的输出目录。

```sh
work=$(mktemp -d)
export UV_CACHE_DIR="$(uv cache dir)" UV_OFFLINE=1
uv export --offline --locked --no-dev --no-emit-workspace --no-hashes --no-header --no-annotate \
  --package ghrah-service-manager --package ghrah-kernel --package ghrah-observer-backend \
  --package ghrah-core --package ghrah-subject > "$work/runtime-requirements.txt"
ghrah distro assemble subject-project --root "$MEI_ROOT" \
  --layout examples/subject-project-v2/packages.toml \
  --requirements "$work/runtime-requirements.txt" --out "$work/release"
ghrah distro install demo --release "$work/release"
ghrah distro start demo
ghrah distro status demo --json
ghrah distro stop demo
```

可用 `--revision N` 选择安装库仍保留的修订。输出包含 `distribution-lock.json`、`distribution-inputs.json`、装配声明、原生依赖锁、`packages/` 和 `runtime-plan.json`。安装时校验文件与依赖，在切换前执行管理器预检。装配和更新均不自动启动服务。

若要把本次选择交给另一台机器，可执行 `ghrah distro pack --release "$work/release" --profile-revision 1 --out "$work/profile"`。这一命令只生成一份组合包，源中还需保留精确锁定的七份原始归档。装好组合包后执行 `ghrah distro assemble subject-project --root "$MEI_ROOT" --out "$work/restored"`，工具链从组合包读取声明、原生锁及运行输入，并逐项复核当前快照。变更成员时从新快照重新选择，按需提高组合包修订号。新格式暂不接受 `--rolling`。

## 通过外部 mei 装配固定发行版

本节和下一节适用于仍交付组件清单的旧格式发行版。新格式包与旧 ZIP 使用各自的安装根和索引。

`ghrah distro pack` 读取已有的完整发布目录，用 mei 将各组件分别封装为 `.ghpkg`，再生成一个以发行版 ID 命名的组合包。组合包的依赖覆盖清单选中的全部组件，载荷保留运行描述、构建回执、可用的 Python 依赖锁和每个组件的归档摘要。仅将发行版中已有提供方的 Python 运行依赖转换为组件包关系。

在构建机上先按上节构建到 `dist/ghrah`。以下示例为一个新批次生成包，输出目录须尚未创建。已有同版本包的修订号发生冲突时，选择一个更高的修订号。示例假设 `ghrah-index` 已在 `unstable` 分支。

```sh
ghrah distro pack --release dist/ghrah --revision 2 --out dist/packages
mei index build --out ghrah-index dist/packages/*.ghpkg
mei index verify --index ghrah-index
```

在索引仓库中核对改动并将索引和新增归档一起提交。以下步骤只需要已提交的软件源和管理机上的命令。`MEI_HOME` 存管理端配置和缓存，`MEI_ROOT` 存选择的包，`GHRAH_HOME` 存可启动实例。

```sh
work=$(mktemp -d)
unset MEI_INDEX
export MEI_HOME="$work/client" MEI_ROOT="$work/packages" GHRAH_HOME="$work/runtime"
mei source add local ./ghrah-index
mei sync
mei add -s ghrah
mei add ghrah
ghrah distro assemble ghrah --root "$MEI_ROOT" --out "$work/release"
ghrah distro install demo --release "$work/release"
ghrah distro start demo
ghrah distro demo service status
ghrah distro stop demo
```

`assemble` 只读取已安装的归档。它按组合包逐一核对摘要，复核组件、构建回执和 wheel 集合，校验成功后替换交付目录。额外安装的独立包不会自动进入该发行版。固定成员的归档摘要在 mei 的预览、写入和 Toolchain 装配时都会校验。装配完成后仍须执行实例安装或更新。离线安装要求管理机具备相应的 Python 解释器与 uv 依赖缓存。使用已预热的用户缓存时，在安装前执行 `export UV_CACHE_DIR="$(uv cache dir)" UV_OFFLINE=1`。

对 `examples/ghrah` 的默认数据布局，新的空实例在首次启动时可能显示“外部能力安装目录不可用”。这指向 Core 的可选能力目录。若要启用它，在启动前创建空目录 `mkdir -p "$GHRAH_HOME/demo/data/abilities"`。已随组件交付的能力不依赖该目录。

## 允许指定成员独立升级

默认组合固定所有归档。下面沿用修订 2 的原始交付，仅把组合包修订提高到 3，允许 Agentconf Client 在指定区间滚动。`--rolling` 可重复传入，Kernel 和 Service Manager 仍固定。分别维护固定和滚动通道时，把新组合包放在独立的实验索引中，避免固定用户全量更新时自动切换策略。

```sh
ghrah distro pack --release dist/ghrah --revision 2 --profile-revision 3 \
  --rolling 'ghrah-agentconf-client@>=0.3.0-alpha.0,<0.3.1' --out dist/rolling
mei inspect dist/rolling/ghrah.ghpkg
mei index build --out ./experimental-index dist/rolling/ghrah.ghpkg
```

请使用与原组合完全一致的交付目录，确认成员归档未变。后续单独发布新版组件时，按原构建输入和服务定义构建，用 `mei pack` 声明运行依赖，只追加新版成员归档即可。每次发布都需把索引和新增归档一起提交到本地源。示例假设客户端已选用这个源，安装了原始组合包，具名实例为 `demo`。

```sh
mei sync
mei update -s ghrah
mei update ghrah
mei update -s ghrah-agentconf-client
mei update ghrah-agentconf-client
ghrah distro assemble ghrah --root "$MEI_ROOT" --out "$work/candidate"
ghrah distro update demo --release "$work/candidate" --check
ghrah distro stop demo
ghrah distro update demo --release "$work/candidate"
ghrah distro start demo
```

装配会复核约束，按实际选择的 wheel 更新服务和模板入口、运行描述中的组件摘要，并把组合包摘要、各成员归档摘要及更换组件的来源写入 `build-receipt.json`。服务定义、启动策略、权限、Python 外部依赖锁保持不变。变更这些内容需要发行方重新生成兼容的组合。版本仍须满足所有保留组件的依赖。

`--check` 比较安装代标识。正式更新才会创建环境并预检。需要退回旧版时，可在停机后对保留的旧交付目录执行 `ghrah distro update demo --release "$work/release"` 再启动。该操作只切换运行实例，mei 安装数据库仍记录新版选择，请保留新旧目录并独立核对数据兼容性。

## 安装、启动和管理发行版实例

### 安装带运行描述的发布目录

包含 `runtime-plan.json` 的新版发布目录可直接安装为具名代。发行版的 Python 组件和依赖锁导出都使用运行 `ghrah build` 的解释器。`system.runtime.options.version` 声明构建兼容范围，`system.python` 记录本次构建的完整版本。安装和更新用这个完整版本创建代内虚拟环境。如果 uv 找不到该版本，可先用 `uv python install` 安装对应补丁，或用目标解释器重新构建发行版。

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

Linux 和 Windows 桌面可用 [已有桌面的本地包升级](docs/package-assembly.md#已有桌面的本地包升级) 接管旧实例。准备已核验的发行计划和本地归档，用 `ghrah distro local-update local --plan "$PLAN" --index "$OLD" --index "$NEW" --json` 预览。确认变更后再指定操作号，按停机、切换、启动、确认的顺序执行。失败时可按操作号核对状态并恢复，当前数据和原配置保留在原位置。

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

上述 `distro update` 换代会预检候选代，保存数据快照并切换 `current`。同一内核实现的候选未就绪时，只有通过兼容检查与预检才会自动回退到 `last-good`。若候选已就绪，可在停机后用保留的正式发布目录显式装回。正常换代共享实例数据根上的开机策略。Python 与 Rust 之间须按[停机重选和数据复核](docs/package-assembly.md#跨内核停机重选与数据复核)显式操作。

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
