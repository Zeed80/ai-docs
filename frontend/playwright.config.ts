import { defineConfig, devices } from "@playwright/test";

const mockApi = process.env.PLAYWRIGHT_MOCK_API === "1";
const liveBaseUrl = process.env.PLAYWRIGHT_LIVE_BASE_URL?.trim() || "";

export default defineConfig({
  testDir: "./tests/e2e",
  timeout: 30_000,
  expect: {
    timeout: 10_000,
  },
  use: {
    baseURL: liveBaseUrl || "http://127.0.0.1:13000",
    ignoreHTTPSErrors: Boolean(liveBaseUrl),
    trace: "on-first-retry",
  },
  projects: [
    {
      name: "chromium",
      use: { ...devices["Desktop Chrome"] },
    },
  ],
  webServer: liveBaseUrl
    ? []
    : [
        ...(mockApi
          ? []
          : [
              {
                command:
                  "cd .. && PYTHONPATH=backend APP_ENV=development AUTO_CREATE_SCHEMA=true DATABASE_URL=sqlite:///./data/e2e.db STORAGE_ROOT=./data/e2e-storage python3 -m uvicorn app.main:app --host 127.0.0.1 --port 18000",
                url: "http://127.0.0.1:18000/health",
                reuseExistingServer: true,
                timeout: 20_000,
              },
            ]),
        {
          command:
            "NEXT_PUBLIC_API_BASE_URL=http://127.0.0.1:18000 npx next dev --hostname 127.0.0.1 --port 13000",
          url: "http://127.0.0.1:13000",
          reuseExistingServer: true,
          timeout: 30_000,
        },
      ],
});
