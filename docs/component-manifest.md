# 组件清单与构建

> 本文适用于组件清单和发行版 4 的现有入口。系统包快照使用单独的[发行版装配输入契约](package-assembly.md)，不改变旧字段的含义。

组件清单描述一份交付物的构建任务和制品。新文件声明 `kind = "component"`、`schema = 4` 和 SemVer 版本。用作服务定义的 TOML 以 `kind = "assets"`、`format = "ghrah-service"` 交付，可单独离线校验。 字段定义位于 mei 包的 `schemas/component-v4.json` 和 `schemas/service-v2.json`。

## 发行版选用的运行环境

发行版 Schema 4 用下列字段指定引导环境。服务定义声明 `entry.artifact` 和加载器，例如 `entry.loader.id = "python-module"`、`entry.loader.schema = 1`、`entry.loader.options.module = "probe"`。构建后端、服务加载器与系统引导环境独立校验，各有自己的版本。

```toml
[system]
runtime.id = "python"
runtime.schema = 1
runtime.options.version = "==3.15.*"
runtime.options.caller_ipc = "threaded"
```

当前内核和服务管理器通过 Python wheel 引导。旧发行版 3 的 `system.python_version` 和 `system.python_caller_ipc` 分别迁到上述版本范围和可选的调用模式。服务实例和模板仅可为 Python 模块设置 `runtime.id`、`runtime.schema`、`runtime.options.caller_ipc`，模式可选 `threaded` 或 `nonblocking`。工具链将声明编译为运行计划，保留计划原有字段。旧版清单按版本校验，新版拒绝混入旧字段。

## 与 mei 的关系

服务声明由服务管理器维护。工具链通过 mei 复用版本和摘要均已核定的离线规则，`_service_pin.py` 由管理器的 `tools/export_service_contract.py` 生成。新管理器 wheel 内的规则必须完整并与构建期一致。未交付这套规则的旧代沿用原配管理器的校验能力，不能据此认定旧代具备新的启动前校验。构建后端、服务入口、目标解释器分开核对。例如 `node-script` 能通过声明检查，目标没有锁定 Node 解释器时仍拒绝装配。

开发和离线安装均使用 `mei==0.1.0a6` 的 wheel。按 [开发说明](../README.md) 准备本地 wheel 并执行 `uv sync --locked`。Schema 3 发行版通过 `ghrah distro assemble` 从已安装快照生成。

| 保留的入口 | 独立命令 |
| --- | --- |
| `ghrah component new`、`ghrah component init` | `mei new`、`mei init`，参数相同 |
| `ghrah check`、`ghrah metadata` 配合 `--component-manifest` 或 `--service-manifest` | `mei check`、`mei metadata`，参数相同 |
| `ghrah build --component-manifest` | `mei build --component-manifest` |
| `ghrah component protocol` | `mei protocol` |
| `ghrah component pack`、`inspect`、`verify` | `mei pack`、`mei inspect`、`mei verify`，参数相同 |

打包以 Schema 4 或 3 交付目录为输入，当前仅支持普通文件。用 `--package-manifest package.toml` 显式添加修订号、安装关系和维护脚本。`verify --sha256` 可核对独立取得的归档摘要。三个包命令都不执行脚本，不改变实例。

工具链在当前进程复用 mei 的命令解析与执行逻辑，保留 `ghrah` 的输出偏好。发行版构建仍由工具链组织。若发行项目的 `pyproject.toml` 声明了 `component-<组件 ID>` 依赖组，仅选入该组件的发行版才会从本项目的 `uv.lock` 导出这组运行依赖。例如 `component-mei` 用于选装 mei。发行项目负责更新对应的锁，目标安装按锁定清单安装并检查兼容性。

```sh
ghrah check --component-manifest ./component.toml --json
ghrah check --service-manifest ./services/gateway.toml
ghrah metadata --component-manifest ./component.toml
ghrah build --repo . --ref commit:HEAD --component-manifest component.toml --out ./dist/component
ghrah component pack ./dist/component --out ./dist/demo.ghpkg
ghrah component inspect ./dist/demo.ghpkg
ghrah component verify ./dist/demo.ghpkg
```

只读命令检查声明并输出按阶段排列的任务。构建命令从固定 Git 提交归档源码，在临时目录执行声明中的命令。对执行源码构建的信任范围与直接执行该仓的构建脚本相同。构建成功后发布完整目录。已有交付目录须另选落点。

## 组件许可证

根表的 `license` 表示作者对这份组件交付物声明的许可证，取值为一个 [SPDX 许可证表达式](https://packaging.python.org/en/latest/specifications/license-expression/)。例如 `Apache-2.0`、`GPL-3.0-only` 或 `AGPL-3.0-only`。如果接收者可任选一种授权，写 `MIT OR Apache-2.0`。同时适用多项义务时用 `AND`，特定例外用 `WITH`。自定义许可可用 `LicenseRef-Internal` 这样的标识，并应另附相应条款。

Schema 2、3 和 4 都允许省略该字段，省略表示未声明。工具链不会从仓库、发行版、wheel 或依赖推断授权。空值、未知的标准标识符或不完整的表达式会在读取时被拒绝。添加此字段前，请先升级负责读取清单的工具链，旧版严格校验会拒绝陌生字段。

`ghrah metadata --component-manifest` 输出规范化后的 `license`。`ghrah metadata --distribution-manifest` 的 `data.component_licenses` 只列出已解析且明确声明的组件。构建时，组件的 `manifest.json` 保留该声明，发行版的 `build-receipt.json` 在 `components.<id>.license` 汇总相同值。运行计划沿用交付记录的摘要。声明不代替许可证正文、版权声明、第三方通知和适用的源码提供义务。

## Schema 4 任务输出

工具链在首次执行任务前汇总工具缺失与版本不符。每个任务获得一个空的独立目录，路径由 `GHRAH_BUILD_OUTPUT` 提供。Schema 4 的 `command` 任务还可在 `backend.options.argv` 参数中单独写 `${GHRAH_BUILD_OUTPUT}`，执行时将这一项替换为输出目录的完整路径，不经过 shell，不替换其他变量或字符串片段。声明 `task` 的制品从该任务的输出目录收集，即使多个任务共用 `cwd`。uv 构建自动将 wheel 写入此目录，命令和 pnpm 脚本应将产物写入此目录。省略 `task` 的制品从源码仓根收集。

```toml
kind = "component"
schema = 4
id = "probe"
version = "0.1.0"
license = "Apache-2.0"

[tasks.wheel]
phase = "build"
backend.id = "uv"
backend.schema = 1
backend.options.member = "probe"

[artifacts.wheel]
kind = "package"
format = "wheel"
task = "wheel"
path = "*.whl"
```

声明 `build.depends_on` 的组件通过发行版构建取得依赖制品。工具链先校验直接依赖的交付目录，并通过 `GHRAH_BUILD_INPUTS` 提供只读 JSON 索引。索引按组件 ID 和制品 ID 返回本次构建的文件或目录路径。依赖交付记录的 SHA-256 写入 `dependency_manifests`，可随发布目录一起复核。

## 按动作生成协议说明

`ghrah component protocol` 读取一个 Scheme 的处理器注册表，结合服务定义中的 Observer 路由和可选的人工说明，每个动作生成一份独立的 UTF-8 YAML。可先查询一个动作，再将同组动作写入目录。

```sh
ghrah component protocol --service-manifest services/demo.toml --scheme item \
  --python handlers.py --supplement notes.yaml --action get
ghrah component protocol --service-manifest services/demo.toml --scheme item \
  --python handlers.py --supplement notes.yaml --out dist/protocol
```

第一条命令将 YAML 写入标准输出。第二条写出 `dist/protocol/demo/item/get.yaml` 等文件。加上 `--check` 可以只读比对，批量检查还会报告同一目录多出的 YAML。生成时覆盖同名文件，保留其他文件，建议每个目录由一个注册表维护。默认允许只导出 Scheme 的部分动作，`--complete` 要求注册表包含全部声明的动作。

### 选择服务与路由

服务名、Scheme 和动作名共同定位一个动作。命令校验动作名是否在服务的 Scheme 中声明。三种入口任选一种。

- `--service-manifest services/demo.toml` 读取服务定义。也可用 `--component-manifest component.toml --service demo` 选择组件声明的静态服务制品。对于由构建任务生成的服务定义，直接传构建后的服务文件。
- 上述两种入口默认保留该 Scheme 下所有 Observer 配置，可用 `--feature web` 过滤。
- `--distribution-manifest distribution.toml --service demo` 使用发行版选定的配置和挂载位置。没有发布到 Observer 的动作保留 `http: []`。分段上传的动作还标明 `step`。

### 从代码读取注册表

默认读取名为 `handlers` 的导出符号，可用 `--symbol` 改名。Python 和 JavaScript 在子进程中加载模块、调用无参注册表工厂，仅限受信代码。工具不会调用业务处理器。Python 可通过 `--python-bin` 指定装有 Pydantic 2 和业务依赖的组件解释器。

```python
from typing import Annotated, TypedDict
from pydantic import Field


class Result(TypedDict):
    name: str


def get(principal: str, /, *, index: Annotated[int, Field(ge=0)]) -> Result:
    """读取指定条目。"""
    return {"name": str(index)}


handlers = {"get": {"handler": get, "context": ["principal"]}}
```

普通函数可直接放入 `{"get": get}`。上例把运行时注入的 `principal` 单独标为上下文，只有 `index` 来自请求正文。生成器按函数签名、默认值和类型标注提取入参，按返回类型提取结果。若返回内部写入回执，应在注册项中用 `"output": Result` 指定调用方看到的公开类型。`input` 和 `output` 均可直接提供 JSON Schema。

Node 使用 `--node handlers.ts` 或 `--node handlers.mjs`。以下两种声明分别演示编译期类型和运行时元数据。

```ts
/** 读取指定条目。 */
async function get(body: {index: number}): Promise<{name: string}> {
  return {name: String(body.index)};
}
export const handlers = {get};
```

`.ts` 和 `.mts` 使用组件安装的 TypeScript 编译器静态读取函数表和 JSDoc。首版处理零参数或单对象参数、标量、字面量、可选属性、数组、普通对象、联合和 Promise。使用严格类型检查和 NodeNext 模块解析。重载、递归、索引签名、类或自定义编译配置可使用显式 Schema。TypeScript 的 `number` 只表示数值，整数和范围需要额外声明。

```js
export const handlers = {
  get: {
    handler: ({index}) => ({name: String(index)}),
    description: "读取指定条目。",
    input: {type: "object", properties: {index: {type: "integer", minimum: 0}},
            required: ["index"], additionalProperties: false},
    output: {type: "object", properties: {name: {type: "string"}}, required: ["name"]}
  }
};
```

JavaScript 可导出对象或 Map。也可以将 `input` 和 `output` 设为实现 `toJSONSchema({target, io})` 的对象。动态函数需要提供类型数据，单个通用分派器需要先列出动作映射。其他语言可用 `--registry handlers.json` 提交同形的 JSON 对象，去掉函数字段，工具只读取数据。

### 人工补充业务信息

`notes.yaml` 仅维护无法直接提取的内容。以下例子适用于上面的 Python 函数。

```yaml
actions:
  get:
    kind: query
    semantics: 编号从零开始。
    preconditions: [已登录]
    input_constraints:
      index: {maximum: 99}
    example: {index: 3}
    errors: {NOT_FOUND: 条目不存在。}
    idempotency: 只读。
    retry: 可重复查询。
    constraints: [仅查询当前用户的条目。]
```

文档格式为 `ghrah-action/v1`。`description`、`input`、`output` 缺失时须补齐，已提取的值不能用不同内容覆盖。两个 Schema 分别按 JSON Schema Draft 2020-12 校验，各自保留本地引用。手写的 `input_constraints` 只能补到已有参数上。`example` 是输入正文，会按标准关键字校验。UTF-8 字节数、保留整数字面量等业务规则需要由实现额外验证。补充文件使用字符串键，不支持重复键和 YAML 别名。将可能被 YAML 识别为日期、布尔值或数字的文本加引号。

## 增量构建输入

用 `build.source_inputs` 登记源码输入。路径和匹配式相对源码仓根，目录包含其全部交付给任务的文件。构建时以该选区搭建临时源码快照，组件清单自动纳入选区。提交间的复用依据快照内容、工具、环境、交付目标和上游制品内容。

```toml
[build]
source_inputs = ["probe/src", "probe/pyproject.toml", "pyproject.toml", "uv.lock"]
env_inputs = ["PROBE_BUILD_FEATURE"]

[tasks.wheel]
phase = "build"
backend.id = "uv"
backend.schema = 1
backend.options.member = "probe"
backend.options.constraints = "build/uv-build-constraints.txt"
```

源文件、随源码发布的服务 TOML、脚本、工作区配置和共享锁均应纳入选区。每个 uv 构建任务使用 `backend.options.constraints` 固定构建后端及其依赖，工具链将约束文件加入选区。除已知构建工具配置外，任务所需的环境变量通过 `env_inputs` 显式转发并计入指纹。该声明面向受信构建脚本。缺少源码选区或 uv 构建约束时，发行版构建执行组件任务。

发布前按当前解释器核对 wheel 的 Python 版本、ABI 和平台标签，并核验包内元数据和 `RECORD` 摘要。Schema 3 和 4 还会从原生二进制读取平台、架构与 Linux 链接属性。Linux 静态库使用包含目标文件的归档，动态制品须能从加载器或直接依赖确认 GNU 或 musl ABI。`node-script` 交付单个 `.mjs` 文件，源项目可以在构建时把多个模块打包到该文件。交付路径须可在 Windows 上表示，同一目录和文件在所有路径中使用一致的大小写。

## Schema 2 原型兼容

原型清单仍可用同一入口校验和构建。以下字段和路径规则适用于 Schema 2。 字段定义位于 mei 包的 `schemas/component-v2.json`。

| 表 | 字段与路径基准 |
| --- | --- |
| 根表 | `schema = 2`、组件 `id`、组件 `version` 和可选的 `license`。 |
| `[tasks.<id>]` | 必填 `phase` 和 `backend`。`cwd` 相对源码仓根，缺省为仓根。`depends_on` 引用同组件的任务。`tools` 从工具名映射到版本约束，空字符串表示只要求工具存在。版本探测调用 `--version`。 |
| `[artifacts.<id>]` | 必填 `kind` 和 `path`，可安装包还需 `format`。`task` 指定生产任务，同时使 `path` 相对该任务的 `cwd`。随源码交付的文件省略 `task`，`path` 相对仓根。路径可用通配符，结果须恰好是一个文件或目录。 |
| `[providers.<id>]` | 使用 `provider`、`kind`、`entry` 和 `schemes` 描述入口与接口。`bindings` 记录命名绑定，`requires_ready` 记录运行时的服务就绪需求。`config` 引用一个文件型资产。 |

任务按 `prepare`、`build`、`check` 顺序运行。阶段内根据依赖排序，两个任务操作、目录、工具要求和前置结果均一致时复用执行结果。

| 后端 | 执行语义 |
| --- | --- |
| `command` | 在任务目录直接执行 `argv` 参数数组。 |
| `uv` | 准备阶段执行 `uv sync --locked`。构建阶段以原生包名 `member` 校验工作目录，在 `dist/` 生成 wheel。 |
| `pnpm` | 准备阶段执行 `pnpm install --frozen-lockfile`。构建或检查阶段以 `member` 校验所在包，再执行原生 `script`。两个阶段分别默认运行 `build`、`test`。 |

```toml
schema = 2
id = "probe"
version = "0.1.0"

[tasks.compile]
phase = "build"
backend = "command"
argv = ["cc", "probe.c", "-o", "probe"]
tools = { cc = "" }

[artifacts.probe]
kind = "executable"
task = "compile"
path = "probe"
destination = "bin/probe"

[artifacts.settings]
kind = "assets"
path = "config/probe.toml"

[providers.probe]
provider = "probe"
kind = "probe"
entry = { artifact = "probe" }
config = "settings"

[providers.probe.schemes.probe]
contract = "example.probe/v1"
actions = ["read"]
```

`kind` 取 `package`、`library`、`executable` 或 `assets`。例如 wheel 使用 `kind = "package"` 和 `format = "wheel"`。未指定 `destination` 时，制品落在 `artifacts/<id>/<文件或目录名>`。可以用 `target` 将制品约束到当前目标，例如 `linux-x86_64`。

直接运行的服务入口使用 `entry = { artifact = "程序制品", args = ["参数"] }`。模块入口使用 `entry = { artifact = "包制品", module = "模块名" }`。这些信息进入交付记录，供装配器解析；发行版配置决定实际启动、绑定和授权，服务自己解释其配置数据。

## 交付目录

`manifest.json` 记录固定源码提交、组件声明摘要、实际目标与工具版本、制品路径、文件摘要、模式位和服务引用。产物校验支持普通文件、目录以及交付目录内的相对符号链接。校验和测试通过后，工具链原子发布目录。从另一工作目录或移动整个交付目录后仍可用 `mei.component_build.verify_component_artifacts` 验证其中的文件。
