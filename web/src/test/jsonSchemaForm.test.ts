/**
 * JSON Schema 表单生成（面试缺口 #6）：schemaToFields / formValuesToArgs /
 * initialFormValues 纯函数行为。fetch 打桩无网络（组件级测试见 toolsViewForm）。
 */
import { describe, expect, it } from "vitest";
import { formValuesToArgs, initialFormValues, schemaToFields } from "../lib/jsonSchemaForm";

const calculatorSchema = {
  type: "object",
  properties: {
    expression: { type: "string", title: "表达式", description: "如 2+3*4" },
    precision: { type: "number", title: "精度", default: 2 },
  },
  required: ["expression"],
};

describe("schemaToFields", () => {
  it("遍历 properties 生成字段（type/title/required）", () => {
    const fields = schemaToFields(calculatorSchema);
    expect(fields).toHaveLength(2);
    expect(fields[0]).toMatchObject({ key: "expression", type: "string", title: "表达式", required: true });
    expect(fields[1]).toMatchObject({ key: "precision", type: "number", title: "精度", required: false });
  });

  it("enum 生成选项列表", () => {
    const fields = schemaToFields({
      properties: { mode: { type: "string", enum: ["fast", "slow"], title: "模式" } },
    });
    expect(fields[0].type).toBe("enum");
    expect(fields[0].enum_options).toEqual(["fast", "slow"]);
  });

  it("无 properties / schema 缺失时返回空数组（调用方退回 textarea 兜底）", () => {
    expect(schemaToFields(undefined)).toEqual([]);
    expect(schemaToFields({ type: "object" })).toEqual([]);
    expect(schemaToFields({ properties: {} })).toEqual([]);
  });

  it("boolean 归一为 select 语义", () => {
    const fields = schemaToFields({ properties: { dry_run: { type: "boolean" } } });
    expect(fields[0].type).toBe("boolean");
  });
});

describe("formValuesToArgs", () => {
  it("类型转换：number 转数字、boolean 转布尔、string 原样", () => {
    const fields = schemaToFields(calculatorSchema);
    const { args, missing } = formValuesToArgs(fields, { expression: "1+2", precision: "3" });
    expect(args).toEqual({ expression: "1+2", precision: 3 });
    expect(missing).toEqual([]);
  });

  it("必填缺失进 missing（不静默放行——提交前拦截）", () => {
    const fields = schemaToFields(calculatorSchema);
    const { args, missing } = formValuesToArgs(fields, {});
    expect(missing).toEqual(["expression"]);
    // precision 有 default 不算缺失
    expect(args.precision).toBe(2);
  });

  it("falsy 默认值（0/false）有 default 就不算缺失", () => {
    const fields = schemaToFields({
      required: ["limit", "enabled"],
      properties: {
        limit: { type: "number", default: 0 },
        enabled: { type: "boolean", default: false },
      },
    });
    const { args, missing } = formValuesToArgs(fields, {});
    expect(missing).toEqual([]);
    expect(args).toEqual({ limit: 0, enabled: false });
  });

  it("非数字输入保留原样（交给后端报错自纠错，不丢信息）", () => {
    const fields = schemaToFields({ properties: { n: { type: "number" } } });
    const { args } = formValuesToArgs(fields, { n: "abc" });
    expect(args.n).toBe("abc");
  });

  it("boolean 字符串语义（true/1 为真）", () => {
    const fields = schemaToFields({ properties: { flag: { type: "boolean" } } });
    expect(formValuesToArgs(fields, { flag: "true" }).args.flag).toBe(true);
    expect(formValuesToArgs(fields, { flag: "1" }).args.flag).toBe(true);
    expect(formValuesToArgs(fields, { flag: "false" }).args.flag).toBe(false);
  });
});

describe("initialFormValues", () => {
  it("预填 schema 声明的 default", () => {
    const fields = schemaToFields(calculatorSchema);
    expect(initialFormValues(fields)).toEqual({ precision: "2" });
  });

  it("无 default 的字段不预填（必填项留空让用户填）", () => {
    const fields = schemaToFields({ properties: { q: { type: "string" } } });
    expect(initialFormValues(fields)).toEqual({});
  });
});