import { Component, type ErrorInfo, type ReactNode } from "react";

/** 全局错误边界：任何渲染异常显示可恢复的提示，而不是整页白屏。 */
export class ErrorBoundary extends Component<{ children: ReactNode }, { error: Error | null }> {
  state = { error: null as Error | null };

  static getDerivedStateFromError(error: Error) {
    return { error };
  }

  componentDidCatch(error: Error, info: ErrorInfo) {
    console.error("render error:", error, info.componentStack);
  }

  render() {
    if (this.state.error) {
      return (
        <div style={{ padding: 32, fontFamily: "sans-serif" }}>
          <h2>界面出现异常</h2>
          <pre style={{ whiteSpace: "pre-wrap", color: "#b00" }}>{String(this.state.error)}</pre>
          <button onClick={() => this.setState({ error: null })}>重试</button>
          <button style={{ marginLeft: 8 }} onClick={() => window.location.reload()}>
            刷新页面
          </button>
        </div>
      );
    }
    return this.props.children;
  }
}
