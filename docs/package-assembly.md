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

开发和离线安装均使用 `mei==0.1.0a3` 的 wheel。按 [开发说明](../README.md) 准备本地 wheel 并执行 `uv sync --locked`。Schema 3 发行版通过 `ghrah distro assemble` 从已安装快照生成。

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

同一隔离实例可用 `ghrah distro stop <实例>` 停净进程，再用 `ghrah distro update <实例> --release <已核验目录>` 显式选择目标代。核对 `current` 和业务数据后再启动。失败时保留诊断，核实数据兼容性和在途效果后显式重选原代。跨实现没有自动回退保证。

在可信的独立安装域中分别安装 `kernel-only` 和 `core-minimal` 候选后，可显式设置 `GHRAH_NATIVE_TEST_HOME` 指向二者的父目录，运行 `uv run --locked pytest -m integration tests/test_native_kernel.py`。测试会调用各代的解释器，只在临时副本中改写输入。
