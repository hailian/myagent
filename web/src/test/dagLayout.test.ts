/**
 * dagLayout 纯函数（面试缺口 #12）：图校验、分层布局、连线几何。
 */
import { describe, expect, it } from "vitest";

import { DEFAULT_LAYOUT, edgeMidpoint, edgePath, layeredLayout, validateDag, type DagStep } from "../lib/dagLayout";

const step = (id: number, depends_on: number[] = [], title = `步骤${id}`): DagStep => ({ id, title, detail: "", depends_on });

describe("validateDag", () => {
  it("合法 DAG 零问题", () => {
    expect(validateDag([step(1), step(2, [1]), step(3, [1]), step(4, [2, 3])])).toEqual([]);
  });

  it("自依赖与悬空引用被拦下", () => {
    const problems = validateDag([step(1, [1]), step(2, [99])]);
    expect(problems.map((p) => p.kind)).toEqual(["self-dep", "unknown-dep"]);
  });

  it("重复 id 报 duplicate", () => {
    const problems = validateDag([step(1), step(1)]);
    expect(problems).toHaveLength(1);
    expect(problems[0].kind).toBe("duplicate");
  });

  it("依赖环被 Kahn 检测出并点名环上步骤", () => {
    const problems = validateDag([step(1, [2]), step(2, [1]), step(3)]);
    expect(problems).toHaveLength(1);
    expect(problems[0].kind).toBe("cycle");
    expect(problems[0].message).toContain("步骤1");
    expect(problems[0].message).toContain("步骤2");
    expect(problems[0].message).not.toContain("步骤3");
  });

  it("空计划不报错（运行按钮由 steps.length 另行禁用）", () => {
    expect(validateDag([])).toEqual([]);
  });
});

describe("layeredLayout", () => {
  it("层号 = 依赖链最长路径：两条入边取更深一层", () => {
    const steps = [step(1), step(2), step(3, [1, 2])];
    const pos = layeredLayout(steps);
    expect(pos[1].layer).toBe(0);
    expect(pos[2].layer).toBe(0);
    expect(pos[3].layer).toBe(1);
  });

  it("同层按声明顺序向下排列", () => {
    const pos = layeredLayout([step(1), step(2), step(3)]);
    expect(pos[1].y).toBeLessThan(pos[2].y);
    expect(pos[2].y).toBeLessThan(pos[3].y);
    expect(pos[1].x).toBe(pos[2].x);
  });

  it("菱形依赖同层并行", () => {
    const pos = layeredLayout([step(1), step(2, [1]), step(3, [1]), step(4, [2, 3])]);
    expect(pos[2].layer).toBe(pos[3].layer);
    expect(pos[4].layer).toBe(2);
  });

  it("依赖环兜底不抛错：环上节点落在可绘制位置", () => {
    const pos = layeredLayout([step(1, [2]), step(2, [1])]);
    expect(Object.keys(pos).sort()).toEqual(["1", "2"]);
    expect(Number.isFinite(pos[1].x) && Number.isFinite(pos[1].y)).toBe(true);
  });
});

describe("edgePath / edgeMidpoint", () => {
  const opts = DEFAULT_LAYOUT;
  const a = { x: 0, y: 0 };
  const b = { x: opts.nodeWidth + opts.gapX, y: 0 };

  it("连线起于源节点右缘中点、止于目标节点左缘中点", () => {
    const d = edgePath(a, b, opts);
    const nums = d.match(/-?\d+(\.\d+)?/g)!.map(Number);
    expect(nums[0]).toBe(opts.nodeWidth); // x1
    expect(nums[1]).toBe(opts.nodeHeight / 2); // y1
    expect(nums[6]).toBe(b.x); // x2（终点）
    expect(nums[7]).toBe(opts.nodeHeight / 2); // y2
  });

  it("中点在两节点之间", () => {
    const mid = edgeMidpoint(a, b, opts);
    expect(mid.x).toBeGreaterThan(opts.nodeWidth);
    expect(mid.x).toBeLessThan(b.x);
  });

  it("反向（右→左）连线弯曲半径有下限", () => {
    const d = edgePath(b, a, opts);
    expect(d).toContain("C");
  });
});
