# 组件清单与构建

组件清单描述一份交付物的构建任务和制品。新文件声明 `kind = "component"`、`schema = 3` 和 SemVer 版本。用作服务定义的 TOML 以 `kind = "assets"`、`format = "ghrah-service"` 交付，可单独离线校验。 [组件 Schema 3](../src/ghrah_toolchain/schemas/component-v3.json) · [服务 Schema 1](../src/ghrah_toolchain/schemas/service-v1.json)

```sh
ghrah check --component-manifest ./component.toml --json
ghrah check --service-manifest ./services/gateway.toml
ghrah metadata --component-manifest ./component.toml
ghrah build --repo . --ref commit:HEAD --component-manifest component.toml --out ./dist/component
```

只读命令检查声明并输出按阶段排列的任务。构建命令从固定 Git 提交归档源码，在临时目录执行声明中的命令。对执行源码构建的信任范围与直接执行该仓的构建脚本相同。构建成功后发布完整目录。已有交付目录须另选落点。

## Schema 3 任务输出

工具链在首次执行任务前汇总工具缺失与版本不符。每个任务获得一个空的独立目录，路径由 `GHRAH_BUILD_OUTPUT` 提供。声明 `task` 的制品从该任务的输出目录收集，即使多个任务共用 `cwd`。uv 构建自动将 wheel 写入此目录，命令和 pnpm 脚本应将产物写入此目录。省略 `task` 的制品从源码仓根收集。

```toml
kind = "component"
schema = 3
id = "probe"
version = "0.1.0"

[tasks.wheel]
phase = "build"
backend = "uv"
member = "probe"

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
uv_constraints = "build/uv-build-constraints.txt"
env_inputs = ["PROBE_BUILD_FEATURE"]
```

源文件、随源码发布的服务 TOML、脚本、工作区配置和共享锁均应纳入选区。uv 组件使用 `uv_constraints` 固定构建后端及其依赖，工具链将约束文件加入选区。除已知构建工具配置外，任务所需的环境变量通过 `env_inputs` 显式转发并计入指纹。该声明面向受信构建脚本。缺少源码选区或 uv 构建约束时，发行版构建执行组件任务。

发布前按当前解释器核对 wheel 的 Python 版本、ABI 和平台标签，并核验包内元数据和 `RECORD` 摘要。Schema 3 还会从原生二进制读取平台、架构与 Linux 链接属性。Linux 静态库使用包含目标文件的归档，动态制品须能从加载器或直接依赖确认 GNU 或 musl ABI。`node-script` 交付单个 `.mjs` 文件，源项目可以在构建时把多个模块打包到该文件。交付路径须可在 Windows 上表示，同一目录和文件在所有路径中使用一致的大小写。

## Schema 2 原型兼容

原型清单仍可用同一入口校验和构建。以下字段和路径规则适用于 Schema 2。 [组件 Schema 2](../src/ghrah_toolchain/schemas/component-v2.json)

| 表 | 字段与路径基准 |
| --- | --- |
| 根表 | `schema = 2`、组件 `id`、组件 `version`。 |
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

`manifest.json` 记录固定源码提交、组件声明摘要、实际目标与工具版本、制品路径、文件摘要、模式位和服务引用。产物校验支持普通文件、目录以及交付目录内的相对符号链接。校验和测试通过后，工具链原子发布目录。从另一工作目录或移动整个交付目录后仍可用 `ghrah_toolchain.component_build.verify_component_artifacts` 验证其中的文件。
