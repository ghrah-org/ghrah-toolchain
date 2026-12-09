# ghrah-toolchain

**已知的限制：**
- `stop` 目前无法检查 Agent 是否仍在工作，可能在 Agent 循环中造成中断。
- 面向开发者的 `dev` 已可用，`create` 等其余分发命令仍在实现中。
- `ability` 子命令已提供 `build`；安装、查看、校验、刷新与卸载需要目标运行时的 `ghrah-core` 提供统一入口，未提供时显式失败。

九夏／ghrah 的独立工具链 CLI：提供安装与配置、源码组合的离线校验、构建，以及实例的后台启停与日志查询。

> 本工具链取代已冻结的 [`ghrah-bootloader`](https://github.com/ghrah/ghrah-bootloader)。发行版构建、安装和启停均使用 `ghrah`。

工具链支持 Python **3.15.x**，开发环境默认使用 **3.15.2**。推荐使用 uv 进行开发与构建；前端构建还需要 pnpm 和 Node ≥26。工具链自身的 Python 版本与被部署发行版的 Python 环境分别管理。

**从源码仓库安装／更新需要系统 Git**，以及构建所需的 uv、pnpm 和 Node。Git 不需要成为所有用户命令的依赖：已安装实例的 start/stop/status/logs 直接使用安装产物。缺少 Git 时源码安装会给出提示，`self doctor` 可查看依赖路径；工具链不自动安装系统 Git。

## 安装已验收的 v0.3.0 候选

Linux x86_64 的产品和工具链共用 [验收批次 48369066572](https://github.com/ghrah-org/ghrah-monorepo/actions/runs/48369066572)。从同一次运行下载 `release-toolchain`、`release-summary` 和所选的 `release-<发行版 ID>`。可选 ID 为 `full`、`subject-project`、`agent-room`、`subject-abilities`。通过网页下载时，将三个 ZIP 分别解到下列同名目录。使用已登录的 GitHub CLI 时可执行以下命令。

```sh
distro=subject-project
gh run download 48369066572 -R ghrah-org/ghrah-monorepo \
  -n release-toolchain -n release-summary -n "release-$distro" -D candidate
summary=candidate/release-summary/release-summary.json
tool=candidate/release-toolchain
package="candidate/release-$distro"
wheel=$(jq -er '.toolchain.wheel' "$summary")
archive=$(jq -er --arg id "$distro" '.distributions[] | select(.id == $id) | .archive' "$summary")

printf '%s  %s\n' "$(jq -er '.toolchain.wheel_sha256' "$summary")" "$tool/$wheel" \
  "$(jq -er '.toolchain.requirements_sha256' "$summary")" "$tool/requirements.txt" \
  "$(jq -er --arg id "$distro" '.distributions[] | select(.id == $id) | .archive_sha256' "$summary")" "$package/$archive" \
  | sha256sum -c --strict

uv venv --python 3.15.1 candidate/tool-env
uv pip sync --python candidate/tool-env/bin/python --require-hashes "$tool/requirements.txt"
uv pip install --python candidate/tool-env/bin/python --no-deps "$tool/$wheel"
uv pip check --python candidate/tool-env/bin/python

mkdir "candidate/$distro"
tar -C "candidate/$distro" -xzf "$package/$archive"
ghrah=candidate/tool-env/bin/ghrah
"$ghrah" distro install "$distro" --release "candidate/$distro"
"$ghrah" distro start "$distro"
"$ghrah" distro status "$distro" --json
```

摘要检查失败时应停止安装。状态进入 `running` 后，访问 `data.addresses.observer`。使用 `"$ghrah" distro logs "$distro" --tail 100` 读取日志，使用 `"$ghrah" distro stop "$distro"` 停机。`full` 和 `agent-room` 首次启动需要在本机 Agentconf 中准备组件引用的模型端点。发行包安装还需要能够取得 `runtime-requirements.txt` 锁定的第三方依赖。Actions 候选制品按 GitHub 保留期限提供。

## 从源码安装工具链用于开发

先克隆本仓库并安装依赖。

```sh
git clone https://github.com/ghrah-org/ghrah-toolchain
cd ghrah-toolchain
uv sync
uv run ghrah --help
```

需要写 `~/.ghrah` 的命令（`install`／`start`／`dev`）请用装好的 `ghrah`，而不要用 `uv run ghrah`：

```sh
uv tool install --editable .   # 入口 ~/.local/bin/ghrah，工具 venv 在安装域外
ghrah --version
```

`uv run ghrah` 使用项目内 `.venv` 的解释器；在受限环境（沙箱、受控终端等）下它只能写工作区，写 `~/.ghrah` 会报 `Permission denied`——`dev` 起服失败时会直接给出这条提示。

从源码构建的发布目录同样可以安装。

```sh
ghrah distro install local --release /path/to/release
```

## 安装与开发

```sh
uv python install 3.15.2
uv sync --group dev
uv run ghrah --version
uv run python -m ghrah_toolchain --help
```
distribution 为 `ghrah-toolchain`，Python import 为 `ghrah_toolchain`，正式 CLI 为 `ghrah`。

需要写 `~/.ghrah` 的命令（`dev`／`install`／`start`）请使用隔离环境中装好的 `ghrah`；`uv run ghrah` 的写入限制见上文开发安装说明。

## 检查源码组合

在包含 ghrah.toml 的工作区运行：

```sh
ghrah check
ghrah metadata --json
ghrah check --manifest-path /path/to/ghrah-monorepo/ghrah.toml --json
```

解析器支持 TOML 1.1，向上发现工作区，校验字段、组件原生身份、受控路径、构建依赖、入口、实例、接口导入导出与局部命名空间引用。schema 资源随 wheel 分发，校验不访问远程 schema，也不执行组件代码。

旧工作区清单的组件来源支持本地 path。整版构建继续使用 `ghrah build --distro <id>`，包括原有工作区清单和发布目录。

新版清单可通过文件类型显式校验。以下三个参数与 `--manifest-path` 互斥，也可用于 `ghrah metadata`。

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
ghrah build --repo /path/to/runtime --ref commit:COMMIT \
  --distribution-manifest examples/subject-project-v2/distribution.toml \
  --out /path/to/output/subject-project
```

已登记源码输入的组件可跨提交复用。默认缓存位于 `GHRAH_HOME/.cache/component-build-v1`，用 `--cache-dir` 可指定其他目录。用 `--no-cache` 重新执行所有组件构建，适合与增量产物对照。每次发布都生成 `build-receipt.json`，包含逐组件的构建或复用判据、实际制品来源和本次选择的上游摘要。

## 安装、启动和管理发行版实例

### 安装带运行描述的发布目录

包含 `runtime-plan.json` 的新版发布目录可直接安装为具名代。对带 `uv.lock` 的发行版源码，构建会附带 `runtime-requirements.txt`。已有发布目录也可用 `--requirements` 指定外部锁定依赖清单。

```sh
ghrah distro install subject-project --release ./dist/subject-project
ghrah distro start subject-project
ghrah distro status subject-project --json
ghrah distro stop subject-project
ghrah distro update subject-project --release ./dist/subject-project-next --check
ghrah distro update subject-project --release ./dist/subject-project-next
ghrah distro start subject-project
```

正式发行版由 `ghrah start <实例名>` 或 `ghrah distro start <实例名>` 启动。工具链从安装代的运行描述校验并启动正式服务管理器。旧原型发行版可从正式源码重新构建，再用新实例名安装。

```sh
ghrah distro local service status --json
ghrah distro local service stop room-composer
ghrah distro local service disable room-composer
ghrah distro logs local --tail 100
ghrah distro stop local
```

`start/stop` 改变当次运行，`enable/disable` 持久化下次开机的选择。安装代可独立部署，预检读取实例数据根上的 SQLite 策略，校验发行版的有效开机图，再切换 `current`。空数据根可直接首装。

## 管理 Ability 包

`ghrah ability` 是**目标发行版** `ghrah-core` 的工具入口：工具链只负责参数、解释器与存储根解析、退出码和 JSON 透传；包的生成、安装、校验等领域实现全部在目标运行时里，工具链不复制任何包逻辑。

**安装位置跟随发行版**：`<安装域>/<发行版>/ability/<namespace>/<name>/<version>/`（POSIX 上即 `~/.ghrah/<发行版>/ability/...`）。同一发行版内的所有项目共享这份存储；**不同发行版之间不共享**，需要时各装一次。原先的用户级 `~/.ghrah/ability/` 方案已作废：新命令不读取、不迁移该目录，只在检测到时提示"未使用"；`~/.ghrah` 顶层的 `ability` 也因此保留，不能再用作发行版名。

该安装根由工具链负责闭环：首装即创建 `<发行版>/ability`，启动/重启时把 `GHRAH_SUBJECT_ABILITY_INSTALL_ROOT` 指向它。**装完只需重启实例**，不必手工配置环境变量；只有要多发行版共享一份存储根时，才在 `[runtime.env]` 里覆盖该项。

```sh
# 作者侧：生成索引并校验（不落安装，使用作者环境）
ghrah ability build ./my-ability --check

# 安装到默认发行版；或指定发行版与解释器
ghrah ability install ./my-ability
ghrah ability install ./my-ability --distro lab --python ~/.ghrah/lab/current/env/.venv/bin/python

# 查看与校验
ghrah ability list --json
ghrah ability show acme.reporting
ghrah ability verify acme.reporting

# 卸载必须显式给 @version 或 --all
ghrah ability uninstall acme.reporting@1.4.0
ghrah ability uninstall acme.reporting --all --yes
```

`--distro` 选择目标发行版：省略时取 `boot.toml` 默认项的发行版段；没有默认项会报错并列出可用发行版，不会"自动挑唯一一个"。`--python` 显式指定解释器：给定时不再回退，缺少所需模块直接报错；省略时按作者环境（`VIRTUAL_ENV`、当前目录的 `.venv`）或目标发行版的 `current/env/.venv` 逐级探测。`--json` 由目标运行时在 stdout 输出恰好一个 JSON 对象，工具链原样透传，不重排、不追加字段；提示与日志一律写 stderr。

当前进度：`build` 已可用（走 core P0 的 `ghrah.ability.tools.build`，只承诺 `<dir> [--check]`）。`install`/`list`/`show`/`verify`/`refresh`/`uninstall` 需要目标运行时提供 `ghrah.ability.tools.cli`（ghrah-core P2/P5）；未提供时命令显式失败并说明缺少的模块，不会退化成"看起来能用"的空实现。工具链自身的错误（找不到解释器、缺模块、缺默认发行版、保留名冲突）沿用统一错误信封，`scope` 为 `ability`；退出码约定为 0 成功、1 领域/校验失败、2 参数错误，core 的退出码原样返回。

## 更新已安装实例

```sh
ghrah distro update local --release /path/to/candidate --check
ghrah distro stop local
ghrah distro update local --release /path/to/candidate
ghrah distro start local
```

`--check` 仅比较安装代标识。实际更新在停机后校验候选代和实例策略，通过后保存快照并切换 `current`。候选未就绪时可回退到通过正式预检的 `last-good`。若候选已就绪，停机后可用先前固定的正式发布目录显式装回。正常换代共享实例数据根上的开机策略。

## 配置实例与 CLI

实例配置保存在 `<GHRAH_HOME>/<实例>/distro.toml`；CLI 偏好保存在 `<GHRAH_HOME>/config.toml`，缺省根为 `~/.ghrah`。业务模型、Project 和 Agent 设置仍由运行时自己的 API／UI 管理。

实例需要固定 Subject 启动环境时，可以在 `distro.toml` 中配置字符串表。下次启动和重启会读取该表，实例配置优先于启动 shell 中的同名变量。

```toml
[runtime.env]
GHRAH_SUBJECT_ABILITY_SOURCE = "builtin"
```

该表接受 `GHRAH_SUBJECT_` 前缀变量。数据路径、主机和端口由工具链的现有配置管理，同名冲突会报错。能力安装根（`GHRAH_SUBJECT_ABILITY_INSTALL_ROOT`）默认由工具链按实例注入，无需手写；只有要多实例共享一份存储根时才在此覆盖。编辑配置后重新启动实例即可应用。

```sh
ghrah distro config show generic
ghrah distro config get generic runtime.subject_port --json
ghrah distro stop generic
ghrah distro config set generic runtime.subject_port 4222
ghrah distro config set generic distro.ref.source branch:main
ghrah distro config set generic distro.ref.fetch_on_update true
ghrah self status
ghrah self config set self.log_tail 200
ghrah self config set self.output json
ghrah self config show
```

| 实例可写键 | 类型与含义 |
| --- | --- |
| runtime.subject_port／runtime.webui_port | 1–65535 整数，两端口不能相同，下次启动生效 |
| distro.ref.source | latest／branch:NAME／tag:NAME／commit:SHA；后续安装更新的候选来源 |
| distro.ref.gate | 当前只可写 basic |
| distro.ref.fetch_on_update | true／false，执行更新时的默认 fetch 行为 |
| data.root | 绝对路径或 ~ 路径，空字符串使用默认数据盘；只允许无已有数据时设置到空目标 |
| data.snapshot_keep | 0–10000 整数，更新时保留的快照数量；0 表示不保留 |

`get/show` 显示有效值、来源和生效时机，只展示支持的配置，不回显未知人工字段。`set` 要求实例停止，检查类型和范围、保留注释和无关内容，并保存上一份 `<文件>.bak` 后原子替换。检测到外部并发编辑则拒绝覆盖；已有数据根迁移和数据认领必须单独处理，不能通过改路径静默完成。

来源字段 `distro.repo.path/url` 可通过 get/show 只读查看，不通过 config set 改写；ref.source 也支持 tag:NAME。

CLI 首轮支持 `self.output = text/json`（支持 JSON 的命令默认输出格式）与 `self.log_tail = 0..10000`（日志默认尾行数）。显式 `--json/--tail` 优先；配置命令本身使用显式输出参数，以便修复已有偏好。self status 显示工具版本、解释器及安装路径，self doctor／doctor 检查安装域。CLI 自我更新尚未实施。

## 本地开发快环（dev）

dev 从**工作树**（含未提交改动）增量构建并本地起服，用于改完代码立刻看到效果。它只读写 `<安装域>/<实例>/.dev/`，不重指 `current`，也不改变 `install`／`runtime`／`start` 的既有行为。

前置：该实例已安装并重指过 `current`（`install`／`create` 的产物），且 `distro.toml` 的 `[distro.repo].path` 指向有效的源码仓工作树。远程 `url` 来源的实例没有本地工作树，dev 无法使用；请改用本地路径安装，或另建一个以本地检出为来源的实例。

```sh
ghrah dev status            # 对比工作树与上次 dev 构建，报「全量 / 增量（哪些包）」+ 会话状态
ghrah dev run               # 构建后前台起服；已在跑则先停、回收端口，再重启
ghrah dev run --no-restart  # 只构建／升级，不起服
ghrah dev run --full        # 忽略指纹强制全量重建
ghrah dev run --no-browser  # 起服但不自动打开浏览器
ghrah dev stop              # 停止 dev 会话（收束整棵进程树）
ghrah dev reset             # 清空 .dev（含产物），下次必然全量
```

动词沿用本仓既有词汇（`start`／`stop`）：`run` 表示"前台跑起来并监督"，`stop` 表示停止。
`up`／`down` 保留为别名（等价于 `run`／`stop`），旧脚本无需改动。

`dev run` 是**幂等**的「确保按当前工作树跑起来」：已有 dev 会话就先停止并**等端口真正释放**再起，不会出现「已在运行就跳过」的空操作，也不会因端口未回收而绑定失败。发布态会话占用同一对端口时同样会让位。

`dev run` 是**前台**命令：起服后在当前终端持续监督，直到 Ctrl-C（或在另一终端执行 `ghrah dev stop`）。就绪后控制台会打印访问地址：

```text
[dev] ===== 开发服务已就绪 =====
[dev]   前端页面  http://localhost:5173
[dev]   后端接口  http://127.0.0.1:4112
[dev]   服务检查  http://127.0.0.1:4112/health
[dev]   实时连接  ws://127.0.0.1:4112/ws
[dev]   运行日志  <安装域>/<实例>/.dev/dev.log
```

开发快环默认自动打开浏览器。可用 `--no-browser` 关闭。Subject 与前端子进程的 stdout/stderr（含 uvicorn 的就绪行与请求日志）和监督侧的 INFO 记录追加写入 `.dev/dev.log`。日志文件打不开时，子进程输出回到当前终端。日志跨会话追加，无自动轮转。`dev reset` 会连同构建产物一起删除日志。

声明 `release = 1` 的源码按默认发行版确定参与开发构建的组件。各 Python wheel 单独计算指纹，只改某个 Python 包时重编并重装对应 wheel。发行成员、构建声明、依赖锁、解释器版本或 Web 源码变化时，重建交付物和隔离的开发环境。首次运行会完整构建 Python 和 Web 产物。

dev 与发布态共用端口：起服前若存在 boot 会话会先停止它，同一时间只运行一个形态。dev 专用 venv 位于 `.dev/gen/env/.venv`，指纹基线在 `.dev/state.json`，会话 pid 在 `.dev/dev.pid`（与旧 `ghrah-bootloader` 的 dev 同路径、同格式，可直接互相接管）。

代内 Python 按**被构建源码的** `.python-version` 选解释器（`build` 把它写进产物 `manifest.json`，安装按产物选；`dev` 直接读源码），与工具链自身解释器各管各的。源码没有版本声明时才回退旧式 3.11 基线。不要用工具链解释器或旧基线去装新源码的 wheel：源码基线已抬到 3.15.1，用 3.11 建环境会因 `Requires-Python` 不满足而解不出依赖。

调试时把 `-v`／`--verbose` 放在子命令之前（`ghrah -v dev run`）。Windows 上运行中的 Python 持有 `.pyd`／`.pyc` 文件锁，因此「停旧 → 装 → 起新」的顺序不可颠倒；构建阶段可以让旧服继续跑。

## 源码构建与诊断

```sh
ghrah build --repo /path/to/ghrah-monorepo --ref commit:COMMIT --out /path/to/output
ghrah self doctor
```

`ghrah.toml` 中的 `workspace.default_distro` 选择默认发行版。`ghrah build --distro NAME` 可以显式选择同一份或另一份发行配置。对于声明 `release = 1` 的源码，构建、`distro install`、`distro update` 和 `dev` 共用组件解析规则。

每个选中的组件在 `component.toml` 的 `[build]` 中声明 `delivery = "wheel"`、`"tarball"` 或 `"web"`。Wheel 声明 `imports` 模块名，可用 `extras` 启用原生包的可选运行依赖。Web 页面组件声明 `assets` 相对路径。仅用于构建的组件通过 `depends_on` 引入。发行版的 `roots` 选择宿主的 Python 控制台入口。

产物的 `manifest.json` 记录制品及其摘要，`release.json` 记录所选成员、导入探针和宿主入口。物化和启动使用这些记录，历史产物继续走已有的兼容路径。

原 `runtime update/status` 仍保留兼容；新用法优先采用 distro 分组。dev 热重载、源码脚手架与通用 package 工作流属于后续迭代。

## 验证

```sh
uv run pytest -q
uv run ruff check .
uv run ruff format --check .
uv build
```

默认不运行 integration 标记的真实 monorepo 构建／全栈用例；需要时执行 uv run pytest -q -m integration，并准备相应依赖和环境。测试使用临时安装域，不以真实用户发行版作测试对象。
