/**
 * JSON Schema → 表单生成（面试缺口 #6）：工具调试面板的动态表单。
 *
 * core 层把 FunctionTool 的 Pydantic 模型转成 JSON Schema 放进 tools 字段，
 * 后端 describe() 已随 GET /api/v1/tools 返回前端。本模块消费该 schema：
 * properties 遍历生成字段（text/number/boolean/enum），required 标红星，
 * 汇总成可直接 JSON.parse 的对象——不再裸 textarea 手写 JSON。
 *
 * 纯函数设计：schema → 字段描述，渲染与提交解耦（同 citations.ts 的口径）。
 */

export interface SchemaField {
  key: string;
  type: "string" | "number" | "boolean" | "enum";
  title: string;
  description?: string;
  default?: unknown;
  required: boolean;
  enum_options?: string[];
  /** json schema nested object —— 当前实现扁平化为字符串（说明文案保留） */
  nested?: boolean;
}

/** 字段按声明序排列，required 标记；无 properties 时返回空（调用方退回 textarea）。 */
export function schemaToFields(schema: Record<string, unknown> | undefined): SchemaField[] {
  if (!schema || typeof schema !== "object") return [];
  const props = (schema as { properties?: Record<string, unknown> }).properties;
  if (!props || typeof props !== "object") return [];
  const required = new Set<string>(
    Array.isArray((schema as { required?: unknown[] }).required) ? ((schema as { required: string[] }).required) : []
  );
  const fields: SchemaField[] = [];
  for (const [key, raw] of Object.entries(props)) {
    if (!raw || typeof raw !== "object") continue;
    const spec = raw as {
      type?: string;
      title?: string;
      description?: string;
      enum?: unknown[];
      default?: unknown;
      properties?: unknown;
    };
    const type = spec.type === "number" ? "number" : spec.type === "boolean" ? "boolean" : "string";
    if (Array.isArray(spec.enum) && spec.enum.length) {
      fields.push({
        key,
        type: "enum",
        title: spec.title || key,
        description: spec.description,
        default: spec.default,
        required: required.has(key),
        enum_options: spec.enum.map(String),
      });
      continue;
    }
    fields.push({
      key,
      type,
      title: spec.title || key,
      description: spec.description,
      default: spec.default,
      required: required.has(key),
      nested: Boolean(spec.properties),
    });
  }
  return fields;
}

/** 把表单值（Record<string, string>）组装回 JSON 对象：类型转换 + required 校验。 */
export function formValuesToArgs(fields: SchemaField[], values: Record<string, string>): { args: Record<string, unknown>; missing: string[] } {
  const args: Record<string, unknown> = {};
  const missing: string[] = [];
  for (const field of fields) {
    const raw = values[field.key];
    if (raw === undefined || raw === "") {
      if (field.required && field.default === undefined) missing.push(field.key);
      if (field.default !== undefined) args[field.key] = field.default;
      continue;
    }
    if (field.type === "number") {
      const num = Number(raw);
      args[field.key] = Number.isFinite(num) ? num : raw;
    } else if (field.type === "boolean") {
      args[field.key] = raw === "true" || raw === "1";
    } else {
      args[field.key] = raw;
    }
  }
  return { args, missing };
}

/** 预填默认值：schema 里的 default 与空对象合并（调试面板初始态）。 */
export function initialFormValues(fields: SchemaField[]): Record<string, string> {
  const out: Record<string, string> = {};
  for (const field of fields) {
    if (field.default !== undefined) out[field.key] = String(field.default);
  }
  return out;
}