/**
 * Vite 开发与构建配置
 * 包含 React 插件和后端 API 开发代理
 */
import { defineConfig, loadEnv } from "vite";
import react from "@vitejs/plugin-react";
import type { UserConfig } from "vitest/config";

export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, process.cwd(), "");
  const backend = env.VITE_DEV_PROXY_TARGET || "http://127.0.0.1:8000";

  return {
    plugins: [react()],
    server: {
      host: "0.0.0.0",
      port: 5173,
      proxy: {
        "/api": {
          target: backend,
          changeOrigin: true,
        },
      },
    },
    test: {
      include: ["src/**/*.test.{ts,tsx}"],
      environment: "jsdom",
      setupFiles: "./src/test/setup.ts",
      coverage: {
        provider: "v8",
        reporter: ["text", "json-summary", "html"],
        thresholds: { lines: 75, functions: 75, statements: 75, branches: 70 },
      },
    },
  } satisfies UserConfig;
});
