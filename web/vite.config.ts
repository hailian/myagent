/// <reference types="vitest" />
import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

export default defineConfig({
  plugins: [react()],
  build: { outDir: "dist", chunkSizeWarningLimit: 1200 },
  test: {
    environment: "jsdom",
    globals: true, // @testing-library/react 依赖全局 afterEach 自动清理 DOM
    environmentOptions: {
      // jsdom 的 localStorage 需要非 opaque origin（api 客户端读写 myagent.apiKey）
      jsdom: { url: "http://localhost:5173/" },
    },
    setupFiles: ["src/test/setup.ts"],
  },
  server: {
    port: 5173,
    proxy: {
      "/api": "http://127.0.0.1:8000",
      "/health": "http://127.0.0.1:8000",
      "/metrics": "http://127.0.0.1:8000",
    },
  },
});
