# 发行版装配输入契约

使用 [package_assembly](../src/ghrah_toolchain/package_assembly.py) 选择服务和资源。该接口只准备装配输入。生成运行代、授权、服务接纳以及正式启动仍由各自的执行入口完成。原有[组件和发行版 4 入口](component-manifest.md)继续独立读取。

## 按来源选择

以 [Observer 成员锁](../tests/fixtures/packaging/lock.json)和[装配输入](../tests/fixtures/packaging/inputs.json)为例。`desktop-demo` 为组合包名，`dashboard` 为实例键。服务声明的 ID 是 `observer`，其入口 `wheel` 仅供后端包内使用。

| 输入 | 检查与结果 |
| --- | --- |
| `distribution-lock/1` | 按包名排序的 `members` 各含 `id, version, revision, target, sha256`。精确核对同一安装快照及成员依赖闭包。组合包不锁自己 |
| `distribution-inputs/1.services` | 按实例键给出 `package, definition`。从已验服务定义 ID 表取值。同名服务可在不同包内共存。省略来源、写旧制品键或使用锁外包均失败 |
| `distribution-inputs/1.resources` | 每个用途给出 `package, export, format, members`。检查公开性、格式及全部必需成员。`members` 为按路径升序的消费下界，实际可见范围只取已验导出内容 |
| `AssemblySelection` | 保留发行版 ID、安装修订、成员锁、每个实例的来源和定义、每个资源的来源与文件副本。不会自动创建实例或登记资源包 |

组合包用两条无键单文件记录，格式分别为 `distribution-lock` 和 `distribution-inputs`。文件可移到任意合法包内路径。两份文件各自声明对应的 `kind` 与整数 `schema = 1`，`id` 必须相同且与组合包一致。通过 `select_distribution(snapshot, "desktop-demo")` 从同一快照读取两者。`select_inputs` 也可核对独立提供的候选字节，适合预检，调用者需要先确认来源。

[越权反例](../tests/fixtures/packaging/reject.json)试图通过公开资源读取后端的 `wheel`。即使知道私有名称也必须失败。`shell` 与 `style` 同为 `web-assets`，只有壳包含 `index.html` 和脚本。互换时成员检查可以拦截。

## 旧字段如何处理

- `components.*.manifest` 和仓库来源只供旧读取器构建交付。新选择来自成员锁与已装快照。
- `services.*.component`、`templates.*.component` 过去用于找到交付记录，再通过 `definition` 取制品。新服务按包与定义内 ID 选择。模板仍由旧版处理，新输入不接受未定义的模板字段。
- `system.kernel`、`projections` 中的制品以及 `integrations.observer.*.assets` 由各自消费者确认是否需要公开键。保留运行环境、引导、特性、挂载和授权检查。
- 服务 2 的 `dependencies.*.component` 是槽来源约束。运行计划中的 `definition.component` 指旧交付来源，Observer 发布描述中的 `component` 指登记者。它们不能凭字符串相同互换。旧定义、旧计划仍按原协议解析。

## 验证独立交付

开发和离线安装均使用 `mei==0.1.0a5` 的 wheel。按 [开发说明](../README.md) 准备本地 wheel 并执行 `uv sync --locked`。Schema 3 发行版通过 `ghrah distro assemble` 从已安装快照生成。

## 安装与恢复边界

`ghrah distro assemble NAME --root ROOT --out RELEASE` 从组合包所在的已安装根复原装配声明、成员锁、运行输入与 Python 锁。`ghrah distro install INSTANCE --release RELEASE` 在实例之外复核候选文件并创建独立安装代。更新和预览也复核传入目录，同名缓存代不能替代复核。

就绪前失败时，仅在可证明写入程序、依赖和数据投影一致的条件下自动选回上一正常代。跨格式保留原代和故障代，需单独验证数据可读后显式选代。安装代切换不会回写 mei 的安装数据库。

## 原生内核的装配和隔离启动

`package-distribution/1` 生成计划 3，继续从包内键选择 Python 内核。旧组件仍生成计划 2。`package-distribution/2` 只生成计划 4，允许在隔离安装域内核验原生入口。管理器独立包修订 12 支持 `kernel-only` 空图。修订 14 及带旧 Subject 适配器的兼容包修订 13 还支持 `core-minimal`、`agent-room`、`subject-project`、`subject-abilities` 和 `ghrah`。旧 Subject 组合须选兼容包。请保留现有实例与默认发行配置。

在原有包成员中加入 `ghrah-kernel-rs`，保留 `ghrah-kernel` 和 `ghrah-service-manager`。将顶层 `schema` 改为 2，使用以下两段替换原内核选择。非空图仍从 `ghrah-kernel` 包选择 `names` 定义。

```toml
[system.kernel]
resource = "native-kernel"

[resources.native-kernel]
package = "ghrah-kernel-rs"
export = "kernel-host"
format = "executable"
members = []
```

计划中的 `assembly.uses["system.kernel"]` 记录资源键。安装代保留布局、成员锁及输入，预检会重新核对原生包身份、目标、可执行文件、验收回执、Python SDK 和服务来源。原生组合包保留 `linux-x86_64-gnu` 目标，不能滚动替换成员。计划 4 只接受当前核验规则。旧管理器的受支持摘要只适用于计划 3。

在可信的独立安装域中分别安装 `kernel-only` 和 `core-minimal` 候选后，可显式设置 `GHRAH_NATIVE_TEST_HOME` 指向二者的父目录，运行 `uv run --locked pytest -m integration tests/test_native_kernel.py`。测试会调用各代的解释器，只在临时副本中改写输入。

## 跨内核停机重选与数据复核

在 Linux x86_64 GNU 隔离域中，工具链支持用同一实例的数据根双向重选 Python 和 Rust 安装代。当前兼容清单只收录前述六版中使用兼容管理器修订 13、同一业务包和已核验原生制品的固定组合。两侧的归档、依赖、服务和数据路径都须与清单一致。更换程序或增加新数据格式后需要重新验收。旧版工具链没有记录数据根身份，须先在原数据根上用本版工具链正常启停原代一次。

以恢复项目实例为例，先检查服务日志和外部写入结果，停止全部写入者。保留两份已核验的交付目录。将 `release` 指向要恢复的那一份，然后逐步执行以下命令。

```sh
ghrah distro stop demo
ghrah distro update demo --release "$release" --json
ghrah distro start demo
ghrah distro status demo --json
```

只在上一步成功后继续。换代返回的 `data.recovery` 记录原代、目标代、读写程序摘要、数据根和数据库检查结果。`--check` 仅比较代号。启动后核对实际内核、服务就绪情况和业务数据，按原请求号回读新写入。更新操作不会修改 mei 安装库的选择。

* 启动前或部分服务启动后失败时，保留故障代、日志与当前数据。跨实现不会自动退回 `last-good`，也不能通过 `start --ref last-good` 绕过检查。确认旧进程全部退出，再用同一流程切回。
* 工具链核验 SQLite 实际结构、版本、迁移记录和预写日志（WAL）。只接受已核验的格式，不执行升降级。发现未知文件、迁移中断、写入冲突或工具调用效果未知时，先在隔离副本上查清原因，保留原数据和日志。不要修改版本号、清空数据目录或重发效果未知的调用。
* 切换后首次启动会复核数据根和数据库摘要。跨内核快照只供隔离检查，禁止通过恢复快照覆盖此后的业务写入。

`subject-abilities` 首次访问模型配置后会创建实例内的 `agentconf.sqlite3`。兼容清单仅接纳该组合的 Agentconf 0.4.0、版本 6 和已核验的表结构。其他组合的用户级模型配置仍由用户环境维护。换代时保持同一用户目录，勿把用户级数据库复制到实例根。

集成测试需要设置 `GHRAH_RECOVERY_BATCH`，其中 `python/releases` 和 `rust/releases` 各含六个可信的交付目录。执行 `uv run --locked pytest -m integration tests/test_kernel_recovery_e2e.py`。测试在临时实例中模拟故障、核对真实进程和项目写入。可用 `GHRAH_RECOVERY_CLI` 指定要验证的独立工具链绝对路径，`GHRAH_RECOVERY_EVIDENCE` 指定回执目录。

## 已有桌面的本地包升级

`ghrah distro local-update` 把已安装的 Linux 或 Windows 主版实例接入本地包更新。适用于带组合包身份、Observer 和完整运行计划的桌面。它不会更新平台宿主、解释器或工具链自身。跨内核布局沿用[跨内核停机重选与数据复核](#跨内核停机重选与数据复核)。

### 准备和预览

先用独立渠道核对发行端提供的 `runtime-plan.json`。取齐旧版完整归档和新版变化的归档。只有解包后的安装代时，不能反推缺失的原包。工具链只读本地源。显式传入的 `--index` 必须是已核验的目录，可重复传入。省略时使用 mei 已同步的默认源，须确认没有被环境变量 `MEI_INDEX` 覆盖。为 uv 准备本机对应版本的 Python 和锁定的原生依赖，可通过 `UV_FIND_LINKS` 指定本地 wheel 目录。

示例中的 `local` 是已有实例名，`OLD` 和 `NEW` 是目录源，`PLAN` 是已确认的候选运行计划。先检查配置、数据根、停机和回退影响。

```sh
ghrah distro local-update local --plan "$PLAN" --index "$OLD" --index "$NEW" --json
```

不提供操作号时只在临时目录分别重建旧版和候选版。两次重放都从空的 mei 安装库开始，使用发行端的逻辑根 ID、执行目标和完整组合锁。工具链核验已安装的制品与业务模块，要求两份重建计划分别与当前代和发行端逐字节相同。计划中的 `source_commit` 是内容指纹。追溯 Git 提交须另查发行来源锁。

* `changes` 按包列出新旧选择，`changed_archive_bytes` 是新增或替换的归档大小之和。已缓存部分无需重新传输。`space_bytes` 给出重放目录、数据快照和上一安装代的字节估算，新环境实际大小取决于本地文件系统与依赖。
* `rollback=verify-data` 表示启用候选后仍需检查数据库格式。`manual-after-start` 表示写入程序或存储契约发生变化，候选开始运行后可能需要人工处理。预览不执行升级或自动批准维护脚本。
* 归档不足时非零退出，`--json` 返回 `data.code=MISSING_ARCHIVE` 和所需的包 ID、目标、源及归档摘要。可先执行 `mei sync 源名称 --archive 摘要` 补齐。已撤回包、同号替换、降级、组合锁冲突或未经授权的维护动作都会阻止接管。

### 跨源升级和受限回归

Linux x86_64 GNU 开发工具支持按名称选择两个独立的 unstable 目录源。先独立核对发行回执和来源，备份实例与外部配置库。目录名和正式修订号本身不能证明发布者身份。示例中 `project` 保存当前开发组合，`nightly` 保存已核验的发行组合，`PROFILE` 取目标版本的 `ghrah` 组合包摘要。

```sh
ghrah distro local-update trial --baseline-repo project \
  --from-repo nightly --profile-sha256 "$PROFILE" --json
```

两边在目录读锁下各自从空根精确重放。任一侧缺包时，都不能向另一侧借用。工具链同时检查两份索引的同身份异包和撤回记录。`transition` 给出当前源、目标源和回归方式，`baseline.index_sha256`、`candidate.index_sha256` 是各自的索引摘要。两边直接读取登记目录，不读取默认源和同步缓存。

| 目标 | 用法与条件 |
| --- | --- |
| 后续发行修订 | 按上例预览。组合与发生替换的成员分别比较版本、正式修订、开发序号。正式修订增加时，任意合法开发序号都能自然过渡。若成员从开发修订降到原基线，只有组合号前进仍会拒绝 |
| 同一正式基线 | 加 `--return-to-release`。目标组合须也在开发源中，成员集合和布局保持不变。每个变化的包都只能从开发修订回到相同版本、正式修订与平台的原包。沿用数据回退检查，写入程序、运行依赖或数据路径变化就停止 |
| 旧式高号组合 | 同样加 `--return-to-release`。当前组合没有开发标记，目标组合修订较低。两份运行计划只允许 `assembly.profile.revision`、`assembly.profile.sha256` 和派生指纹 `source_commit` 不同 |

回归目标必须是无开发修订的组合。回归也执行下节的停机、快照、启动验证和确认。首次提交和停机后续办须保留两个源名、目标摘要、回归选项和操作号。查询、确认或恢复仅使用实例名、操作号和对应动作。已确认的切换如需再换代，重新预览并使用新操作号。

### 停机、切换和确认

一次更新始终使用同一操作号，最多 64 个小写英文字母、数字、短横线或下划线，首字符须为字母或数字。首次执行会保存两份独立的包安装库及其回执。运行中的实例先停留在 `before-stop`，使用者可推迟停机。若实例原本已停止，命令会直接尝试切换。

```sh
ghrah distro local-update local --operation desk-01 --plan "$PLAN" --index "$OLD" --index "$NEW" --json
```

在 `before-stop` 时先让用户保存文档并退出窗口，再显式停机并重复同一命令。工具链复核源和精确计划，离线装配并预检候选，独占数据根后拍取快照。快照完成后先写入 `before-switch`，再切换 `current` 并记录 `switched`。

```sh
ghrah distro stop local
ghrah distro local-update local --operation desk-01 --plan "$PLAN" --index "$OLD" --index "$NEW" --json
```

只有返回 `switched` 后才启动候选。启动前进入 `validating`。在宿主连接 Observer、核对窗口和业务数据后调用确认。工具链会再次查询该安装代的实际服务状态，收到就绪回执后才更新 `last-good`，并按 `snapshot_keep` 清理旧快照。

```sh
ghrah distro start local
ghrah distro status local --json
# 宿主与业务验收通过后执行
ghrah distro local-update local --operation desk-01 --confirm --json
```

`confirmed` 表示确认完成，`unchanged` 表示已是相同内容。重复提交原操作不会再次切换或运行迁移。下一次升级使用新操作号。实例内的 `.local-update.json` 记录最近一次操作，`.local-updates/<操作号>/` 保存重放材料和历史回执。保留目录与旧安装代供恢复和审计。

### 失败和恢复

先单独传操作号查询状态、实际指针和快照位置。不要把最后写入的状态当作指针切换成功的唯一依据。切换后若有服务运行，先保存工作并正常停机，再调用恢复。

```sh
ghrah distro local-update local --operation desk-01 --json
ghrah distro stop local
ghrah distro local-update local --operation desk-01 --recover --json
```

* 指针仍在旧代时，`--recover` 取消待处理操作并返回 `cancelled`。快照失败后也可保留原操作，排除故障再传入原计划和索引重试。
* 指针已切换时，恢复操作核对两代身份及真实数据根。若候选已开始启动，还会检查两代写入程序和实际数据库。通过后恢复旧程序，重新启动并检查服务，返回 `restored`。恢复不会用旧快照覆盖当前数据。若中断在 `restoring`，用同一操作号再次请求恢复。
* 无法确认数据兼容时保留两代、现有数据和快照，返回非零状态。用原操作号查询 `manual` 原因。请在独立副本核实兼容性，排除问题后重试恢复。若决定修复候选并再次验收，应显式用 `ghrah distro start local --version 候选代号`，随后按正常流程核对业务并确认。
* 操作结束后不能用同一操作号逆转已经确认的结果。操作未结束时，其他安装、换代和 `start --ref last-good` 均不能绕过恢复检查。

### 系统设置模块

选择提供 `module-catalog` 路由的 `system-settings` 后，普通版和受管版均须为根应用选择 `settings` 绑定。每个直接子服务选择自身 Web 资源，必需成员包含 `settings-module.json` 及该特性的入口 JS。布局可写 `placement = { parent = "system-settings", slot = "auto" }`。mei 校验实际包、服务身份、描述、视图与父槽。生成计划时再次核对描述及挂载集合，将结果写入根应用的 `settings_module_catalog`。手工写入、覆盖或投影该字段会被拒绝。未激活的新包不影响运行中的目录。
