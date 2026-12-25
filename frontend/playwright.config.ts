import { defineConfig } from "@playwright/test";

const BACKEND_PORT = 8130;
const PORT = 3130;

/** 시험 전에 `npm run build` 가 필요하다. LLM 은 정해진 답을 내는 가짜이므로 비용이 들지 않는다. */
export default defineConfig({
  testDir: "e2e",
  workers: 1,
  use: {
    baseURL: `http://127.0.0.1:${PORT}`,
    viewport: { width: 1440, height: 900 },
    locale: "ko-KR",
    launchOptions: { executablePath: process.env.CHROMIUM_PATH || undefined },
  },
  webServer: [
    {
      command: `uv run python -m tests.e2e_server ${BACKEND_PORT}`,
      cwd: "../backend",
      url: `http://127.0.0.1:${BACKEND_PORT}/openapi.json`,
      timeout: 120_000,
      reuseExistingServer: true,
      gracefulShutdown: { signal: "SIGTERM", timeout: 10_000 }, // 임시 DB 정리
    },
    {
      command: `npx next start --hostname 127.0.0.1 --port ${PORT}`,
      env: { BACKEND_URL: `http://127.0.0.1:${BACKEND_PORT}` },
      url: `http://127.0.0.1:${PORT}/login`,
      reuseExistingServer: true,
    },
  ],
});
