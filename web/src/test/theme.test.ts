import { afterEach, describe, expect, it, vi } from "vitest";
import { applyTheme, readStoredTheme, resolveInitialTheme, systemPrefersDark } from "../lib/theme";

// 全库核对二 低-29：主题初始化——显式选择优先，无存储值跟随系统偏好；
// main.tsx 渲染前同步调用 resolveInitialTheme 消除深色 FOUC。
describe("theme 解析", () => {
  afterEach(() => {
    localStorage.removeItem("myagent.theme");
    vi.unstubAllGlobals();
    document.documentElement.classList.remove("dark");
  });

  function stubMatchMedia(dark: boolean) {
    vi.stubGlobal(
      "matchMedia",
      vi.fn().mockReturnValue({ matches: dark } as MediaQueryList),
    );
  }

  it("显式选择 dark 优先于系统浅色偏好", () => {
    localStorage.setItem("myagent.theme", "dark");
    stubMatchMedia(false);
    expect(resolveInitialTheme()).toBe("dark");
  });

  it("显式选择 light 优先于系统深色偏好", () => {
    localStorage.setItem("myagent.theme", "light");
    stubMatchMedia(true);
    expect(resolveInitialTheme()).toBe("light");
  });

  it("无存储值时跟随系统深色偏好", () => {
    stubMatchMedia(true);
    expect(resolveInitialTheme()).toBe("dark");
    expect(systemPrefersDark()).toBe(true);
  });

  it("无存储值且系统浅色时用 light", () => {
    stubMatchMedia(false);
    expect(resolveInitialTheme()).toBe("light");
  });

  it("matchMedia 不可用（旧环境）时安全回落 light", () => {
    vi.stubGlobal("matchMedia", undefined);
    expect(resolveInitialTheme()).toBe("light");
    expect(systemPrefersDark()).toBe(false);
  });

  it("无效存储值视为无选择（跟随系统）", () => {
    localStorage.setItem("myagent.theme", "nord");
    stubMatchMedia(true);
    expect(readStoredTheme()).toBeNull();
    expect(resolveInitialTheme()).toBe("dark");
  });

  it("applyTheme 挂 .dark 类并写入显式选择；light 同步移除", () => {
    applyTheme("dark");
    expect(document.documentElement.classList.contains("dark")).toBe(true);
    expect(localStorage.getItem("myagent.theme")).toBe("dark");
    applyTheme("light");
    expect(document.documentElement.classList.contains("dark")).toBe(false);
    expect(localStorage.getItem("myagent.theme")).toBe("light");
  });

  it("applyTheme(theme, false) 只挂类不持久化（中-杂项：首帧不得固化跟随系统偏好）", () => {
    localStorage.removeItem("myagent.theme");
    applyTheme("dark", false);
    expect(document.documentElement.classList.contains("dark")).toBe(true);
    expect(localStorage.getItem("myagent.theme")).toBeNull();
    applyTheme("dark", true);
    expect(localStorage.getItem("myagent.theme")).toBe("dark");
  });
});
