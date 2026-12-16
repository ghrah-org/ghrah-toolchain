// SPDX-License-Identifier: Apache-2.0
// 使用组件自己安装的 TypeScript 读取导出的函数表，不执行组件代码。
import { createRequire } from "node:module";

export function describeTypes(path, symbol, selected) {
  const ts = createRequire(path)("typescript");
  const program = ts.createProgram([path], {
    strict: true, noEmit: true, skipLibCheck: true,
    target: ts.ScriptTarget.ESNext, module: ts.ModuleKind.NodeNext,
  });
  const source = program.getSourceFile(path);
  const problems = [...program.getSyntacticDiagnostics(source), ...program.getSemanticDiagnostics(source)];
  if (problems.length) throw new Error(ts.flattenDiagnosticMessageText(problems[0].messageText, "\n"));
  const checker = program.getTypeChecker();
  const module = checker.getSymbolAtLocation(source);
  const registry = module && checker.getExportsOfModule(module).find(s => s.name === symbol);
  if (!registry) throw new Error("未找到导出的函数表 " + symbol);
  const F = ts.TypeFlags;
  const doc = s => ts.displayPartsToString(s.getDocumentationComment(checker));
  const of = s => checker.getTypeOfSymbolAtLocation(s, s.valueDeclaration ?? source);

  function schema(t, stack = new Set()) {
    if (stack.has(t)) throw new Error("递归类型请显式提供 JSON Schema");
    const next = new Set(stack).add(t);
    if (t.flags & F.Boolean) return { type: "boolean" };
    if (t.flags & F.String) return { type: "string" };
    if (t.flags & F.Number) return { type: "number" };
    if (t.flags & F.Null) return { type: "null" };
    if (t.isStringLiteral() || t.isNumberLiteral()) return { const: t.value };
    if (t.flags & F.BooleanLiteral) return { const: t.intrinsicName === "true" };
    if (t.isUnion()) return { anyOf: t.types.map(v => schema(v, next)) };
    if (checker.isArrayType(t)) return {type:"array",items:schema(checker.getTypeArguments(t)[0], next)};
    if (!(t.flags & F.Object) || checker.isTupleType(t) || t.getCallSignatures().length ||
        t.getConstructSignatures().length || checker.getIndexInfosOfType(t).length ||
        t.symbol?.flags & ts.SymbolFlags.Class) {
      throw new Error("请显式提供 JSON Schema，暂不支持 " + checker.typeToString(t));
    }
    const result = { type: "object", properties: Object.create(null), required: [], additionalProperties: false };
    for (const field of t.getProperties()) {
      const type = of(field);
      const optional = field.flags & ts.SymbolFlags.Optional;
      if (!optional) result.required.push(field.name);
      const values = optional && type.isUnion()
        ? type.types.filter(v => !(v.flags & F.Undefined)) : [type];
      const value = values.length === 1 ? schema(values[0], next)
        : { anyOf: values.map(v => schema(v, next)) };
      const description = doc(field);
      result.properties[field.name] = description ? { ...value, description } : value;
    }
    return result;
  }

  const actions = Object.create(null);
  for (const action of of(registry).getProperties()) {
    if (selected && selected !== action.name) {
      actions[action.name] = {};
      continue;
    }
    const signatures = of(action).getCallSignatures();
    if (signatures.length !== 1 || signatures[0].parameters.length > 1)
      throw new Error(action.name + " 需要一个无重载的零参数或单正文参数函数");
    const sig = signatures[0];
    const input = sig.parameters.length ? schema(of(sig.parameters[0])) :
      { type: "object", properties: {}, additionalProperties: false };
    actions[action.name] = {
      input, output: schema(checker.getAwaitedType(sig.getReturnType())),
      description: doc(sig) || doc(action),
    };
  }
  return actions;
}
