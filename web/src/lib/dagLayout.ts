/**
 * DAG 编排画布的纯函数层（面试缺口 #12）：图校验、分层布局、连线几何。
 *
 * 渲染与交互在 WorkflowView，这里只做可单测的数据变换——与
 * jsonSchemaForm.ts / citations.ts 同一约定：纯函数 + 组件薄渲染。
 */

export interface DagStep {
  id: number;
  title: string;
  detail: string;
  depends_on: number[];
}

export interface DagProblem {
  kind: "duplicate" | "self-dep" | "unknown-dep" | "cycle";
  message: string;
  step?: number;
}

/** 图校验：重复 id / 自依赖 / 引用不存在步骤 / 依赖环。与后端
 * normalize_explicit_plan 同口径（后端 422 是兜底，前端先拦给即时反馈）。 */
export function validateDag(steps: DagStep[]): DagProblem[] {
  const problems: DagProblem[] = [];
  const ids = new Set<number>();
  for (const step of steps) {
    if (ids.has(step.id)) problems.push({ kind: "duplicate", message: `步骤 id 重复：${step.id}`, step: step.id });
    ids.add(step.id);
  }
  for (const step of steps) {
    for (const dep of step.depends_on) {
      if (dep === step.id) problems.push({ kind: "self-dep", message: `步骤「${step.title}」不能依赖自己`, step: step.id });
      else if (!ids.has(dep)) problems.push({ kind: "unknown-dep", message: `步骤「${step.title}」依赖了不存在的步骤 ${dep}`, step: step.id });
    }
  }
  // Kahn 拓扑排序判环：未消掉的节点都在环上（只报一次，不逐环罗列）
  const indegree = new Map<number, number>();
  const dependents = new Map<number, number[]>();
  for (const step of steps) {
    const deps = step.depends_on.filter((d) => ids.has(d) && d !== step.id);
    indegree.set(step.id, deps.length);
    for (const dep of deps) dependents.set(dep, [...(dependents.get(dep) ?? []), step.id]);
  }
  const queue = steps.filter((s) => (indegree.get(s.id) ?? 0) === 0).map((s) => s.id);
  let visited = 0;
  for (let i = 0; i < queue.length; i++) {
    for (const child of dependents.get(queue[i]) ?? []) {
      indegree.set(child, (indegree.get(child) ?? 0) - 1);
      if ((indegree.get(child) ?? 0) === 0) queue.push(child);
    }
    visited++;
  }
  if (steps.length && visited < steps.length) {
    const stuck = steps.filter((s) => (indegree.get(s.id) ?? 0) > 0).map((s) => s.title);
    problems.push({ kind: "cycle", message: `依赖成环：${stuck.join(" → ")}` });
  }
  return problems;
}

export interface NodePos {
  x: number;
  y: number;
  layer: number;
}

export interface LayoutOptions {
  nodeWidth: number;
  nodeHeight: number;
  gapX: number;
  gapY: number;
  originX: number;
  originY: number;
}

export const DEFAULT_LAYOUT: LayoutOptions = {
  nodeWidth: 172,
  nodeHeight: 56,
  gapX: 76,
  gapY: 26,
  originX: 28,
  originY: 24,
};

/** 分层布局：层 = 依赖链最长路径（longest-path layering），同层按声明顺序排。
 * 依赖环时 Kahn 消不掉的节点按声明序追加到末层兜底（画布保持可用，
 * 运行前的 validateDag 会拦截提交）。 */
export function layeredLayout(steps: DagStep[], options: LayoutOptions = DEFAULT_LAYOUT): Record<number, NodePos> {
  const { nodeHeight, gapX, gapY, originX, originY } = options;
  const ids = steps.map((s) => s.id);
  const byId = new Map(steps.map((s) => [s.id, s]));
  const indegree = new Map<number, number>();
  const dependents = new Map<number, number[]>();
  for (const step of steps) {
    const deps = step.depends_on.filter((d) => byId.has(d) && d !== step.id);
    indegree.set(step.id, deps.length);
    for (const dep of deps) dependents.set(dep, [...(dependents.get(dep) ?? []), step.id]);
  }
  // 层号 = 依赖层号 + 1 的最长路径； Kahn 消序保证无环时全部收敛
  const layer = new Map<number, number>();
  const queue = steps.filter((s) => (indegree.get(s.id) ?? 0) === 0).map((s) => s.id);
  for (const id of queue) layer.set(id, 0);
  for (let i = 0; i < queue.length; i++) {
    for (const child of dependents.get(queue[i]) ?? []) {
      const next = (layer.get(queue[i]) ?? 0) + 1;
      layer.set(child, Math.max(layer.get(child) ?? 0, next));
      indegree.set(child, (indegree.get(child) ?? 0) - 1);
      if ((indegree.get(child) ?? 0) === 0) queue.push(child);
    }
  }
  const positions: Record<number, NodePos> = {};
  const rows = new Map<number, number>();
  for (const id of ids) {
    const lvl = layer.get(id) ?? 0;
    const slot = rows.get(lvl) ?? 0;
    rows.set(lvl, slot + 1);
    positions[id] = { x: originX + lvl * gapX, y: originY + slot * nodeHeight + slot * gapY, layer: lvl };
  }
  return positions;
}

/** 连线几何：源节点右缘中点 → 目标节点左缘中点的三次贝塞尔。 */
export function edgePath(
  from: { x: number; y: number },
  to: { x: number; y: number },
  options: LayoutOptions = DEFAULT_LAYOUT,
): string {
  const w = options.nodeWidth;
  const h = options.nodeHeight;
  const x1 = from.x + w;
  const y1 = from.y + h / 2;
  const x2 = to.x;
  const y2 = to.y + h / 2;
  const bend = Math.max(40, Math.abs(x2 - x1) / 2);
  return `M ${x1} ${y1} C ${x1 + bend} ${y1}, ${x2 - bend} ${y2}, ${x2} ${y2}`;
}

/** 连线中点（删除按钮定位用）。 */
export function edgeMidpoint(
  from: { x: number; y: number },
  to: { x: number; y: number },
  options: LayoutOptions = DEFAULT_LAYOUT,
): { x: number; y: number } {
  const w = options.nodeWidth;
  const h = options.nodeHeight;
  return { x: (from.x + w + to.x) / 2, y: (from.y + to.y + h) / 2 };
}
