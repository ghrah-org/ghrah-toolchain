// SPDX-License-Identifier: Apache-2.0
// 仅加载用户显式指定的处理器注册表，不启动 Provider。
import { pathToFileURL } from "node:url";

const [path, symbol, selected] = process.argv.slice(2);
console.log = console.error;

function schema(value, io) {
  if (typeof value.toJSONSchema === "function") {
    return value.toJSONSchema({ target: "draft-2020-12", io });
  }
  return value;
}

async function describe() {
  const source = await import(pathToFileURL(path).href);
  let registry = source[symbol] ?? source.default?.[symbol];
  if (typeof registry === "function") registry = await registry();
  if (!registry || typeof registry !== "object" || Array.isArray(registry))
    throw new TypeError("找不到动作注册表 " + symbol);
  const entries = registry instanceof Map ? registry.entries() : Object.entries(registry);
  const result = Object.create(null);
  for (const [action, value] of entries) {
    if (typeof action !== "string") throw new TypeError("动作名须为字符串");
    if (selected && selected !== action) {
      result[action] = {};
      continue;
    }
    const { handler, ...metadata } = typeof value === "function"
      ? { ...value, handler: value } : value;
    if (typeof handler !== "function")
      throw new TypeError(action + " 缺少可调用的 handler");
    if (metadata.input !== undefined) metadata.input = schema(metadata.input, "input");
    if (metadata.output !== undefined) metadata.output = schema(metadata.output, "output");
    result[action] = metadata;
  }
  return result;
}

try {
  const actions = path.endsWith(".ts") || path.endsWith(".mts")
    ? (await import("./typescript.mjs")).describeTypes(path, symbol, selected)
    : await describe();
  process.stdout.write(JSON.stringify(actions, (key, value) => {
    if (["function", "symbol", "undefined"].includes(typeof value) ||
        (typeof value === "number" && !Number.isFinite(value)))
      throw new TypeError(key + " 不能表示为 JSON");
    return value;
  }));
} catch (error) {
  console.error("Node 导出失败: " + error.message);
  process.exitCode = 1;
}
