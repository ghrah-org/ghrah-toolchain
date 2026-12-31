# ghrah-toolchain

工具链提供 `ghrah` 命令，用于离线制作外部能力包，校验组件、服务和发行版清单，构建发布目录，以及管理具名实例。一次安装得到一个独立的版本目录，称为安装代。每个实例的 `current` 指向当前选用的安装代。

`main` 面向 ghrah v0.3。维护 v0.2 的工作区、`dev`、已安装能力包和旧版容器部署请使用 `maint/v0.2`。两条线的命令同名，并行使用时请分别安装工具，使用独立的 `GHRAH_HOME`。旧实例请用原工具链停机，新版请用新实例名安装。

**运行边界**

- Supervisor 仍负责后台会话。安装代内的 Init 负责启动系统并报告就绪和停机结果。
- 单个服务可以在系统运行时控制。更换整个安装代仍需先停止实例，停机前请先确认 Agent 已经完成工作。

工具链需要 Python **3.15.x**，推荐使用 uv 进行开发与构建；前端构建还需要 pnpm 和 Node ≥26。工具链自身的 Python 版本与被部署发行版的 Python 环境分别管理。

**从源码仓库安装／更新需要系统 Git**，以及构建所需的 uv、pnpm 和 Node。Git 不需要成为所有用户命令的依赖：已安装实例的 start/stop/status/logs 直接使用安装产物。缺少 Git 时源码安装会给出提示，`self doctor` 可查看依赖路径；工具链不自动安装系统 Git。

新安装代在依赖校验通过后、Init 预检前，使用目标虚拟环境的解释器预编译服务及依赖。字节码按源文件内容校验，移除暂存路径。编译失败会中止安装或更新，原安装代保持不变。预览、启动和复用已有安装代不补编译。

## 从源码制作可导入的能力包

`0.3.0a11` 提供完整的离线作者命令。在空工作目录执行以下命令，可以创建一个含单位换算操作和使用说明的混合能力包。

```sh
ghrah ability init demo.units --template mixed
ghrah ability build demo.units
ghrah ability build demo.units --check
ghrah ability pack demo.units --output demo.units-1.0.0.zip
ghrah ability verify demo.units-1.0.0.zip
```

初始化会生成可直接检查的 v2 清单。修改源码后重新运行 `build`。将验证过的 ZIP 交给九夏的能力包导入入口。核对接收文件时用 `zip_digest`，核对安装回执时用 `package_digest`。实际安装摘要保留导入后的清单字节，注释或排版也可能影响它。重复安装同一版本时应保留相同内容，发布改动请提高 `identity.version` 后重新生成和打包。

| 输入 | 用法与检查范围 |
| --- | --- |
| Skill | `ghrah ability init demo.guide` 默认生成说明与参考资料。授权后 Agent 可读取 |
| 混合 | `--template mixed` 生成 `operations/convert.py` 与 `skills/unit-guide/SKILL.md`。Python 操作还需目标系统核准执行摘要并完成授权与绑定 |
| MCP | `ghrah ability init mcp.demo --template mcp` 只写一个引用 `demo` 的声明文件。连接地址和密钥由目标系统管理。发现前无成员数和运行快照摘要 |
| 裸 Skill | 根目录仅含 `SKILL.md` 和可选的 `references/`、`assets/`、`scripts/`，可以直接打包。保留裸布局，导入身份由 ZIP 文件名推导，改名后须重新核对 |

`init` 接受新目录或空目录，拒绝覆盖现有文件。原生包名可用小写字母开头的名称或 `命名空间.名称`。模板初始版本为 `1.0.0`。

`pack` 要求文件名以 `.zip` 结尾，输出位于源目录之外且尚不存在。它从临时副本检查清单，打包声明入口、`operations/_*.py` 辅助模块、Skill 与随附资源。常见版本库、缓存、虚拟环境和构建目录会跳过。未知文件、安装锁、链接或疑似凭据文件会阻止交付。路径检查无法发现写在正文和源码里的密钥，交付前请审查输出的文件清单及其内容。

打包使用不压缩的 ZIP，固定文件顺序、时间与权限，按导入规则规范化文本。交付前逐文件回读比对，通过后用同一文件系统的硬链接发布，文件系统需支持硬链接。ZIP 上传上限为 256 MiB。`verify` 同时检查路径、解压预算、定义、资源及可推导的源码，拒绝过期清单。它不安装、不发现 MCP 工具、不检验执行许可，也不证明包来源可信。

## 离线生成和检查能力包

从 `0.3.0a8` 开始，使用安装好的 `ghrah` 从能力包根目录生成 `ability.yaml`。仅需 Python 3.15 和工具链配套依赖。命令不读取实例配置，不导入包内 Python，不要求安装 Core、Kernel、模型或操作依赖。旧命令中的 `--python <实例解释器>` 请直接删除。

已有带身份的清单、`operations/*.py` 或 `skills/<名称>/SKILL.md` 时，先在本地生成，再核对变更。显式生成会规范化 YAML，可能移除注释。生成结果通过校验后才会原子替换原清单，字节相同时跳过写入。

```sh
ghrah ability build ability/ghrah-workbench.pint-units
ghrah ability build ability/ghrah-workbench.pint-units --check
```

夜间任务和 CI 只运行第二条。先运行生成会掩盖过期清单。`--check` 重新推导成员，不写源树，忽略映射顺序与排版，保留列表顺序和字段类型差异。比如将输入由整数改为字符串会报告 `members[0].data.input_schema.properties.metres.type`。检查过代码后再显式生成，提交更新的清单。成功返回 0，校验或读写失败返回 1，用法错误返回 2。诊断写入标准错误。

- 清单缺失时，生成可从 `demo.units` 这样的目录名取得身份，初始版本为 `0.1.0`。有明确版本时先写 `identity`、`title`、`description`。可重建的 v1 清单在生成时升为 v2。
- 操作使用静态可读的 `Input`、`Output` 模型并设置 `model_config = ConfigDict(extra="forbid")`。复杂模型可提供字面量 `INPUT_SCHEMA` 或 `OUTPUT_SCHEMA`。可推导时两者须一致。仅能校验显式索引时会打印提示。
- 裸 Skill 可直接归档。要生成清单，先整理到 `skills/<名称>/SKILL.md`。MCP 包的两个命令均只检查单文件服务声明，不改写，也不连接服务。
- 检查通过只说明清单与可推导声明一致，不能证明运行依赖已安装、操作已获授权或代码可执行。修改操作实现和 Skill 正文也可能保持清单不变。

### 使用 Linux 离线安装包

在已准备 CPython 3.15.2 和 uv 的 Linux x86_64 主机上，核对交付包摘要并解压，在解压目录运行。虚拟环境应放在能力源码目录之外。之后可从任意目录用该环境的 `bin/ghrah`。

```sh
sha256sum -c SHA256SUMS
uv venv --offline --python 3.15.2 .venv
uv pip install --offline --python .venv/bin/python --no-index --require-hashes \
  --find-links wheels -r requirements.txt
uv pip check --python .venv/bin/python
.venv/bin/ghrah --version
.venv/bin/ghrah ability --help
```

## 从源码安装工具链用于开发

`uv.lock` 按摘要锁定 `mei==0.1.0a6` 和 `ghrah-ability-format==0.3.0a0`。将配套 wheel 放入本仓 `wheelhouse/`，文件名见 [pyproject.toml](pyproject.toml)。这两个输入不随源码提交。已有同批 wheel 和本机依赖缓存时，从 `uv sync --offline --locked` 开始即可。

需要自行重建时，将 `MEI_REPO` 指向 mei 提交 `856bee1f1bd02b62efc7f300b32cba1023d23b21` 的干净检出，`CORE_REPO` 指向 ghrah-core 提交 `9fbc8c16b9f22cb2776ad7704d18b3ad636e80f6` 的干净检出。提前准备所需的 uv 构建缓存。仅构建输入时使用这两个路径，安装后的命令不查找源码仓。

```sh
export SOURCE_DATE_EPOCH=315532800
uv build --offline --no-sources --wheel --build-constraints "$MEI_REPO/uv-build-constraints.txt" --out-dir wheelhouse "$MEI_REPO"
python3.15 -I -B "$CORE_REPO/tools/build_ability_format.py" --out build/author
cp build/author/ghrah_ability_format-*.whl wheelhouse/
uv sync --offline --locked
.venv/bin/ghrah ability build --help
.venv/bin/ghrah distro assemble --help
```

离线交付时，用下面的命令构建 Toolchain wheel 并导出其余依赖。连同上述两份输入共三份项目 wheel，另备目标平台与导出锁匹配的所有第三方 wheel。对项目 wheel 也记录版本和 SHA-256，合并成离线安装清单。保留既有安装环境可供回退。

```sh
uv build --offline --no-sources --wheel --build-constraints uv-build-constraints.txt --out-dir dist
uv export --offline --locked --no-dev --no-emit-project --no-emit-package mei \
  --no-emit-package ghrah-ability-format --no-header --no-annotate > dist/dependencies.txt
```

下面的实例命令在 Linux 的独立安装域中运行，后续命令沿用同一个环境变量。

```sh
export GHRAH_HOME="$HOME/.ghrah-v03"
```

## 从 GitHub 建立 Linux 开发软件源

使用包含 `repo create` 的本地工具链和受信的九夏发行仓。下例在工具链仓根执行，假定发行仓位于 `../ghrah`。首次试用单独设置 `MEI_HOME`，避免影响日用源。

```sh
export MEI_HOME="$HOME/.local/share/ghrah-dev/mei"
export GHRAH_REPO_BUILDER="$(realpath ../ghrah)"
unset MEI_ROOT MEI_INDEX
uv run --locked ghrah repo create linux --at "$MEI_HOME/repos/linux" --include text-editor
uv run --locked mei sync linux --select ghrah --select text-editor
uv run --locked mei add ghrah text-editor -s --index "$MEI_HOME/repos/linux"
```

仅支持 Linux x86_64 GNU 本机构建。发行仓提供 `scripts/repo_create.py` 和验签公钥，也可用 `--builder` 指定。默认从 `ghrah-org/ghrah` 的 GitHub 主线取发行清单并拉取各组件的签名提交。需要 Python 3.15.2、Git、GnuPG、curl、uv、Node、pnpm 和所选 mei 的配方隔离环境。已有锁定 wheel 目录和预热好的 uv、pnpm 缓存时可传 `--wheels 目录`。

默认构建主版和独立的管理包索引。选装编辑器入源后，单独请求 `ghrah` 仍只选择主版。源名和目录均要求未占用。创建完成才登记，首个登记自动成为默认源，已有默认源保持原样。最后两条命令分别同步和预览，不安装或更新实例。`--json` 返回来源提交、包数量、版本、修订和摘要。完整记录保存在源内的 `build-report.json`。

## 从 Windows 原生制品建立开发软件源

Windows x64 使用同批原生制品、干净开发快照和独立的运行依赖目录。按受信发行仓 `BUILDING.md` 中的 Windows 建源步骤准备 `$inputs`、外部核对的 `$pin`、包含 `wheels` 和 `tool-deps` 的 `$deps`，并在装有同批工具的 PowerShell 会话中执行。使用新目录，避免更改日用软件源。

```powershell
$env:MEI_HOME = "$work\client"
ghrah repo create w2 --at "$work\source" --builder $builder --from-native $inputs --input-sha256 $pin --wheels $deps
if ($LASTEXITCODE -ne 0) { throw "建源失败" }
mei sync w2 --select ghrah
if ($LASTEXITCODE -ne 0) { throw "同步失败" }
```

运行源包含十个开发成员和精确组合，管理工具在单独索引中。新源使用开发序号 1，保留提交构建原件的身份。登记前核对输入清单、包索引、成员锁、目标和运行计划。此命令不启动桌面。可用下文的本地源初始化命令安装开发桌面。

## 自动准备开发桌面

新开发者可以使用发行仓提供的 Linux x86_64 GNU 引导包。核对可信摘要后运行 `python3 -IS ghrah-dev.pyz`，把 `~/.local/bin` 加入 PATH，即可执行 `ghrah-dev start`。进入组件仓修改源码后，执行 `ghrah-dev deploy`。快捷命令调用的是随引导包安装的独立工具链，等价于下文的 `ghrah env`。

Windows x64 在普通权限 PowerShell 中核对可信清单后运行 `python -IS ghrah-dev.pyz`。需要可用的 Git、GnuPG 和 curl。初始化完成后将 `$env:LOCALAPPDATA\ghrah\bin` 加入用户 PATH，打开新终端执行 `ghrah-dev status`。使用与本机兼容的引导包，首次运行需要联网。

在 Linux x86_64 GNU 或 Windows x64 上，已安装支持开发修订的管理工具及构建依赖时，也可直接执行 `ghrah env init --from-github --builder /path/to/ghrah`。它会按受信发行仓脚本验签 GitHub 来源（默认 main）、预热当前开发环境的 uv 与 pnpm 缓存、构建本地源，并保留同一批运行依赖用于安装。该入口与手动提供 `--from-repo`、`--wheels` 互斥。已完成初始化时不会拉取新主线或重置桌面。

## 从已登记的签名源建立开发桌面

Linux x86_64 GNU 或 Windows x64 上，先用配套的 mei 登记提供开发清单的远程 unstable 源。公钥和引导工具要通过可信途径单独核实。使用私网 HTTP 时，在 `mei source add-remote` 登记命令中添加 `--allow-insecure-http`。该授权仅对登记的完整地址有效，仍须验签。使用发布方给出的完整组合摘要，开发资料、运行归档、离线 wheel 和设置页构建缓存都从同一源取得。

```sh
ghrah env init --env lan-trial --from-source lan --profile-sha256 "$PROFILE" --json
ghrah env start --env lan-trial --json
# 从初始化结果读取 settings_commit，检出对应的设置仓并完成修改
ghrah env deploy --env lan-trial --component ./ghrah-agentconf-client --package agentconf-settings-web --dry-run
ghrah env deploy --env lan-trial --component ./ghrah-agentconf-client --package agentconf-settings-web --json
ghrah env stop --env lan-trial
```

Windows 需在普通权限交互会话中运行，目标为 `windows-x86_64`。使用同平台的离线 wheel、pnpm 存储和元数据，确保 PATH 包含受信的 `wxc-exec.exe`、Node、pnpm 和 uv。

默认使用引导工具安装目录下的 `share/ghrah/builder`，也可用 `--builder` 指定已审核的发行脚本。仅接受当前有效清单列出的组合，下载期间渠道变化会中止导入。已部署的桌面可离线启动。要试用另一基线，另取环境名。开发修订保存在本地。

## 从本地源初始化持久开发桌面

Windows x64 和 Linux x86_64 GNU 都可以从本机源离线安装。准备 Python 3.15.2、uv、带有 `env` 子命令的工具链、受信任的本地累计目录源和同一平台的运行依赖 wheel。初始化期间不会下载解释器或从包索引获取 Python 依赖。

Windows 在普通权限 PowerShell 中使用上文的 `$work`、`$deps` 和 `$builder`。传给 `--wheels` 的是运行依赖子目录。下面选用独立路径，新终端中沿用同一工具链和相同的 `$dev` 值。

```powershell
$dev = Join-Path $HOME '九夏 开发桌面'
ghrah env status --env-dir $dev
ghrah env init --env-dir $dev --from-repo "$work\source" --wheels "$deps\wheels" --builder $builder
if ($LASTEXITCODE -ne 0) { throw "开发桌面安装失败" }
ghrah env start --env-dir $dev
# 可关闭此终端，在新终端执行后续命令
$dev = Join-Path $HOME '九夏 开发桌面'
ghrah env status --env-dir $dev
ghrah env init --env-dir $dev
ghrah env stop --env-dir $dev
```

Linux 可在工具链源码仓内将下列命令中的 `ghrah` 换成 `.venv/bin/ghrah`。

```sh
ghrah env init --from-repo /path/to/linux --wheels /path/to/wheels
ghrah env start
ghrah env status
ghrah env stop
```

首次初始化会复制运行源、历史、发行计划和 wheel，向独立的 mei 登记并同步 `project`，再安装 `trial`。可加 `--builder /path/to/ghrah` 保存受信发行仓路径。启动和查看状态不需要发行仓、原始输入目录或手工设置环境变量。初始化不自动启动，重复执行 `ghrah env init` 会检查已有环境。缺少依赖时用 `ghrah env init --wheels /path/to/complete-wheels` 补齐后续装。同名不同内容的 wheel、不同索引和非空无标识目录会被拒绝。

默认数据目录在 Windows 上为 `%LOCALAPPDATA%\ghrah\dev\default`，在 Linux 上为 `~/.local/share/ghrah/dev/default`，遵循宿主 XDG 设置。每条命令均可用 `--env NAME` 选择另一环境，或用 `--env-dir ABS` 指定外置绝对目录。外置目录每次都要指定。不要移动安装目录或直接修改 `environment.toml` 中的身份字段。用 `--json` 获取环境 ID、状态和安装代。尚未初始化时 `status` 不创建目录。

启动完成后打开命令输出的本机桌面链接。关掉终端后服务继续运行，新终端执行 `ghrah env start` 可复用当前进程或启动已停止的桌面。端口动态分配，重新启动后请使用新链接。停机保留模型与 MCP、项目和工作区。开发桌面的数据与日用实例分开，首次使用为空。原有 `ghrah start`、`ghrah distro` 和 `mei` 命令仍使用各自选定的安装域。

## 从当前组件一键升级开发桌面

Windows x64 和 Linux x86_64 GNU 支持 `env deploy`、`env publish` 和 `env update`。在已初始化的开发环境中，使用支持开发修订的 mei、带试验组合派生入口的受信发行仓和本机 MXC。进入组件仓根目录，例如 `ghrah-agentconf-client`，日常迭代只需执行以下命令。

```sh
ghrah env deploy
```

工具链从当前目录识别配方，按发行仓的 `.github/nightly.toml` 选择同仓输出。例如设置仓根目录会构建设置页和服务。只改页面时可执行 `ghrah env deploy --package agentconf-settings-web`。工作目录存在多份上级配方时，显式传入 `--component /path/to/ghrah-agentconf-client`。若初始化时未保存发行仓，本次传入 `--builder /path/to/ghrah`。

| 你想做的事 | 命令 |
| --- | --- |
| 核对会构建哪些成员、预计分配什么修订 | `ghrah env deploy --dry-run` |
| 只制包并发布到当前开发环境的 project 源 | `ghrah env publish` |
| 对比本地源与桌面实际安装的成员 | `ghrah env update --dry-run` |
| 应用本地源的当前组合 | `ghrah env update` |
| 只在源仍选中指定组合时升级 | `ghrah env update --profile-sha256 <组合摘要>` |

三条命令都支持 `--env NAME`、`--env-dir ABS` 和 `--json`。发布只写环境内的本地目录源。重复构建会比较包内容，未改变的成员保留原锁。若只发布过，重复部署仍会比较桌面和包根。升级中断后先查 `env status`。切换开始后，`pending_update` 记录目标摘要、前后安装代和原启停状态。更早中断时从发布回执取摘要。使用相同环境的 `env update --profile-sha256 <组合摘要>` 续办，无需再制包。若源已推进，指定旧摘要会被拒绝。

开发修订以源中选中的正式修订为基线。例如源为 r5、同版本配方已准备 r6 时，开发桌面将本次构建标为 r5-dev.N，保留磁盘上的 r6 和原始配方摘要。配方低于基线、超前多于一版、版本或目标不符时拒绝。原有 `repo derive` 仍要求正式修订完全一致。

制包、解析和候选检查期间桌面可继续运行。只有需要切代时才短暂停机，沿用实例更新事务的快照和启动检查。原来运行的桌面会重新启动并输出新地址，原来停止的桌面继续停机。请先保存界面中未提交的编辑。没有变更时不创建安装代或重启。

首次制包需按配方准备工具和离线缓存。Linux 上将已核验的 MXC 1.3.0 `lxc-exec` 放在环境的 `tools/bin` 或 PATH，也可传 `--lxc-exec /absolute/path/to/lxc-exec`。模型与 MCP 双包还需要 Python 3.15、uv、Node 和 pnpm。运行依赖 wheel 与制包缓存分开。预热时只给预热进程设置 `UV_CACHE_DIR=C/uv`、`XDG_CACHE_HOME=C`、`PNPM_HOME=C/pnpm`，其中 C 是 `~/.cache/ghrah/dev-cache/<环境 ID>`（遵循 XDG 缓存设置）。按组件的 `uv-build-constraints.txt` 在临时虚拟环境中安装构建依赖，按 Web 锁文件在受信源码副本中运行 `pnpm install --frozen-lockfile --ignore-scripts`。正式制包由 mei 在 MXC 内离线完成。保留 pnpm 的包文件和版本元数据。

### Windows 设置双包

在非提权交互会话使用本地目录，预留一个空闲盘符。工具链、mei 和发行仓都要支持 Windows 开发修订。在 `$dev\tools\Scripts` 放入带完整运行库的 Python 3.15.2（可执行名含 `python3.15.exe`）、uv、Node、pnpm 的原生 exe 与已核验的 MXC 1.3.0 x64 `wxc-exec.exe`。可用 `--wxc-exec` 指定其他绝对路径。与 Linux 的 `--lxc-exec` 互斥，执行器不匹配时停止。

首次制包前在独立 PowerShell 会话预热。进入与基线同提交的干净设置仓副本，下面的 `$dev` 指向上文已初始化的开发目录。临时目录只存构建依赖和锁文件，预热结束后关闭这个会话。

```powershell
$state = ghrah env status --env-dir $dev --json | ConvertFrom-Json
if ($LASTEXITCODE -ne 0 -or !$state.data.id) { throw "开发环境未就绪" }
$cache = Join-Path $env:LOCALAPPDATA "ghrah\Cache\dev-cache\$($state.data.id)"
$env:PATH = "$dev\tools\Scripts;$env:PATH"
$env:UV_CACHE_DIR = "$cache\uv"
$env:pnpm_config_store_dir = "$cache\pnpm\store"
$env:pnpm_config_cache_dir = "$cache\pnpm\meta"
$env:pnpm_config_node_linker = "hoisted"
$env:pnpm_config_package_import_method = "copy"
$temp = Join-Path $env:TEMP ([guid]::NewGuid().ToString("N"))
New-Item -ItemType Directory "$temp\web\src" | Out-Null
uv.exe pip install --no-config --only-binary :all: --python "$dev\tools\Scripts\python3.15.exe" `
    --target "$temp\deps" -r uv-build-constraints.txt
if ($LASTEXITCODE -ne 0) { throw "Python 构建依赖预热失败" }
Copy-Item web\package.json,web\pnpm-lock.yaml "$temp\web"
Copy-Item -Recurse web\src\vendor "$temp\web\src"
Push-Location "$temp\web"
try {
    pnpm.exe install --ignore-scripts --frozen-lockfile
    if ($LASTEXITCODE -ne 0) { throw "页面依赖预热失败" }
} finally { Pop-Location }
```

新终端进入设置仓根，沿用相同的 `$dev` 和受信发行仓 `$builder`。日常用 `ghrah env deploy --env-dir $dev --builder $builder`。分开发布和升级时可逐步检查。

```powershell
ghrah env deploy --env-dir $dev --builder $builder --dry-run
if ($LASTEXITCODE -ne 0) { throw "预览失败" }
$result = ghrah env publish --env-dir $dev --builder $builder --json | ConvertFrom-Json
if ($LASTEXITCODE -ne 0) { throw "本地发布失败" }
$hash = $result.data.publication.profile.sha256
ghrah env status --env-dir $dev
ghrah env update --env-dir $dev --profile-sha256 $hash
```

若 Windows 在替换目录联接时中断，`status` 可能同时显示安装未完成和待续办摘要。带原摘要执行升级可在停机核验后补回旧指针，再继续切换。预览不会改指针。候选启动失败后先检查日志和安装代，若已回退到兼容旧代，可用 `env start` 恢复旧桌面，然后重试或发布修复。不要删除快照、修改切换记录或重新初始化数据。

## 从本地源码更新开发源

按[从源码安装工具链用于开发](#从源码安装工具链用于开发)安装的 mei 已支持开发修订。在 Linux x86_64 GNU 下激活工具链虚拟环境，设置 `GHRAH_REPO_BUILDER` 指向包含 `scripts/repo_derive.py` 的受信发行仓。准备好配方所需的原生工具、离线缓存和官方 MXC 执行器。

以下示例使用已经通过 `ghrah repo create` 或 `mei source add-directory` 登记的独立开发源 `settings`。先预览，只发布设置页面时去掉第二个 `--package`。

```sh
ghrah repo derive settings --component ../ghrah-agentconf-client \
  --package agentconf-settings-web --package ghrah-agentconf-client --dry-run
ghrah repo derive settings --component ../ghrah-agentconf-client \
  --package agentconf-settings-web --package ghrah-agentconf-client --json
```

命令读取工作树，包括选区中的未提交修改。省略 `--package` 时只构建 `--component` 入口本身的单包配方，例如 `--component ../ghrah-agentconf-client/web`。点名时按发行仓的组件映射解析入口。可用 `--base` 指定预期父组合的完整摘要，`--builder` 指定发行仓，按平台用 `--lxc-exec` 或 `--wxc-exec` 指定官方执行器的绝对路径。

开发序号分别按组合及成员的历史递增。预览不构建、不占号。未变包保留原归档，全部相同时返回 `unchanged`。发布不切换默认源、同步缓存或操作实例。取返回值的 `data.profile.sha256` 作为 `PROFILE`，在对应的隔离实例中先预览。

```sh
ghrah distro local-update trial --from-repo settings --profile-sha256 "$PROFILE" --json
```

按名模式直接读取本地源，用显式摘要锁定目标，不能同时传入 `--plan` 或 `--index`。采用候选时给预览命令加上新的 `--operation` 操作号。若返回 `before-stop`，先保存工作并停止该实例，再以相同参数提交。进入 `switched` 后启动实例，检查服务及数据，最后用 `ghrah distro local-update trial --operation "$OP" --confirm` 确认。查询、确认和恢复只需实例名与操作号。

## 从开发组合切回发行组合

保留当前代的完整开发源 `settings`，另将已核验的发行目录源登记为 `nightly`。先从发行回执取得目标组合包的完整 SHA-256，存入 `PROFILE`。两份源各自提供所需原包。以下命令只预览。

```sh
ghrah distro local-update trial --baseline-repo settings \
  --from-repo nightly --profile-sha256 "$PROFILE" --json
```

后续正式修订走普通升级，例如 `r5-dev.12 → r6`。组合及每个发生替换的成员都须独立前进。若要撤掉同一基线上的开发改动，例如只把界面从 `r5-dev.1` 还原到 `r5`，在上述命令中加 `--return-to-release`。该选项也能纠正早期的手填高组合号，要求运行内容完全一致。服务写入程序变化时不能直接退回旧程序。

按[跨源升级和受限回归](docs/package-assembly.md#跨源升级和受限回归)核对预览，再用相同参数和新操作号执行。选取目标不会改变 mei 默认源，也不会让实例自动跟踪后续发行。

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

使用支持开发修订的 mei 时，可为组合包单独指定开发序号。例如 `ghrah distro pack --release "$work/release" --profile-revision 7 --development-revision 2 --out "$work/dev2"` 生成 `r7-dev.2`。每个成员保留自身版本、修订、可选开发序号和归档摘要。组合包的依赖下界包含成员开发序号，安装和装配仍须逐项匹配精确锁。含开发成员时必须指定组合开发序号。旧组件包和旧版 mei 不支持此参数。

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

默认测试使用临时安装域。集成测试额外执行 uv 与 pnpm 的真实组件构建。将 `GHRAH_DESKTOP_SOURCE` 和 `GHRAH_DESKTOP_WHEELS` 分别设为本机目录源与运行依赖目录，执行 `uv run pytest -q -m integration tests/test_dev_desktop_e2e.py` 可在临时环境中复验离线安装、重复初始化和跨进程启停。
