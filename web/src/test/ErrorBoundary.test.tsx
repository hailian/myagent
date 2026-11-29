import { afterEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import { ErrorBoundary } from "../components/ErrorBoundary";

function Bomb({ boom }: { boom: boolean }) {
  if (boom) throw new Error("子组件爆炸");
  return <div>正常内容</div>;
}

describe("ErrorBoundary", () => {
  afterEach(() => vi.restoreAllMocks());

  it("子组件抛错时显示可恢复提示而非整页白屏", () => {
    vi.spyOn(console, "error").mockImplementation(() => {}); // React 错误边界会打印控制台日志
    render(
      <ErrorBoundary>
        <Bomb boom />
      </ErrorBoundary>,
    );
    expect(screen.getByText("界面出现异常")).toBeInTheDocument();
    expect(screen.getByText(/子组件爆炸/)).toBeInTheDocument();
  });

  it("点击重试后恢复渲染新内容", () => {
    vi.spyOn(console, "error").mockImplementation(() => {});
    const { rerender } = render(
      <ErrorBoundary>
        <Bomb boom />
      </ErrorBoundary>,
    );
    // 先换掉会崩的子组件再点重试（与真实使用一致：修复问题后恢复）
    rerender(
      <ErrorBoundary>
        <Bomb boom={false} />
      </ErrorBoundary>,
    );
    fireEvent.click(screen.getByText("重试"));
    expect(screen.getByText("正常内容")).toBeInTheDocument();
    expect(screen.queryByText("界面出现异常")).not.toBeInTheDocument();
  });

  it("正常子组件原样渲染", () => {
    render(
      <ErrorBoundary>
        <Bomb boom={false} />
      </ErrorBoundary>,
    );
    expect(screen.getByText("正常内容")).toBeInTheDocument();
  });
});
