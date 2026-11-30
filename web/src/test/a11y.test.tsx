import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import { activateOnEnterSpace } from "../lib/a11y";

// list.md 低-28：role="button" 的非原生可点元素必须 Enter/Space 可触发，
// 且内部真实控件的按键不得冒泡越权触发。
describe("activateOnEnterSpace", () => {
  const renderTarget = (onActivate: () => void) =>
    render(
      <div
        role="button"
        tabIndex={0}
        data-testid="target"
        onClick={onActivate}
        onKeyDown={activateOnEnterSpace(onActivate)}
      >
        目标
      </div>,
    );

  it("Enter 触发激活", () => {
    const onActivate = vi.fn();
    renderTarget(onActivate);
    fireEvent.keyDown(screen.getByTestId("target"), { key: "Enter" });
    expect(onActivate).toHaveBeenCalledTimes(1);
  });

  it("Space 触发激活", () => {
    const onActivate = vi.fn();
    renderTarget(onActivate);
    fireEvent.keyDown(screen.getByTestId("target"), { key: " " });
    expect(onActivate).toHaveBeenCalledTimes(1);
  });

  it("其他键（Tab/Escape）不触发", () => {
    const onActivate = vi.fn();
    renderTarget(onActivate);
    fireEvent.keyDown(screen.getByTestId("target"), { key: "Tab" });
    fireEvent.keyDown(screen.getByTestId("target"), { key: "Escape" });
    expect(onActivate).not.toHaveBeenCalled();
  });

  it("内部控件的按键冒泡到外层时不越权触发", () => {
    const onActivate = vi.fn();
    render(
      <div role="button" tabIndex={0} data-testid="outer" onKeyDown={activateOnEnterSpace(onActivate)}>
        <button type="button" data-testid="inner">
          行内操作
        </button>
      </div>,
    );
    // 事件源是内部按钮（target !== currentTarget）：不触发外层语义
    fireEvent.keyDown(screen.getByTestId("inner"), { key: "Enter" });
    expect(onActivate).not.toHaveBeenCalled();
    // 直接落在外层元素上的按键正常触发
    fireEvent.keyDown(screen.getByTestId("outer"), { key: "Enter" });
    expect(onActivate).toHaveBeenCalledTimes(1);
  });
});
