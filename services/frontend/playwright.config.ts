import { tmpdir } from "node:os";
import { join } from "node:path";
import { defineConfig, devices } from "@playwright/test";

// The whole stack on its own ports, so a dev stack on 3000/8000-8002 is never used or disturbed.
// Open-Meteo is replaced by tests/fake-open-meteo.mjs and AWS is pointed at a dead port.
const PORT = { frontend: 13000, registry: 18000, weather: 18001, planner: 18002, openMeteo: 18090 };
const local = (port: number) => `http://127.0.0.1:${port}`;
const services = join(__dirname, "..");
const registryDb = join(tmpdir(), "agropilot-ui-tests-registry.db");
const DEAD = "http://127.0.0.1:9";

export default defineConfig({
  testDir: "./tests",
  forbidOnly: !!process.env.CI,
  retries: 0,
  reporter: [["list"], ["html", { open: "never" }]],
  use: {
    baseURL: local(PORT.frontend),
    trace: "retain-on-failure",
  },
  projects: [{ name: "chromium", use: { ...devices["Desktop Chrome"] } }],
  webServer: [
    {
      command: `node tests/fake-open-meteo.mjs ${PORT.openMeteo}`,
      url: `${local(PORT.openMeteo)}/v1/forecast`,
    },
    {
      // A fresh seeded database on every run.
      command: `bash seed_registry.sh ${registryDb} && uv run --locked uvicorn main:app --host 127.0.0.1 --port ${PORT.registry}`,
      cwd: join(services, "registry-service"),
      url: `${local(PORT.registry)}/health`,
      timeout: 120_000,
      env: {
        DATABASE_URL: `sqlite:///${registryDb}`,
        AWS_S3_BUCKET: "",
        AWS_ENDPOINT_URL: DEAD,
      },
    },
    {
      command: `uv run --locked uvicorn main:app --host 127.0.0.1 --port ${PORT.weather}`,
      cwd: join(services, "weather-service"),
      url: `${local(PORT.weather)}/health`,
      timeout: 120_000,
      env: {
        PROVIDER_BASE_URL: local(PORT.openMeteo),
        PROVIDER_API_KEY: "",
        PROVIDER_TIMEOUT_SECONDS: "5",
        PROVIDER_RETRIES: "0",
        PROVIDER_RETRY_PAUSE_SECONDS: "0",
        FRESH_SECONDS: "10800",
        MAX_STALE_SECONDS: "86400",
      },
    },
    {
      command: `uv run --locked uvicorn main:app --host 127.0.0.1 --port ${PORT.planner}`,
      cwd: join(services, "planner-service"),
      url: `${local(PORT.planner)}/health`,
      timeout: 120_000,
      env: {
        REGISTRY_URL: local(PORT.registry),
        WEATHER_URL: local(PORT.weather),
        UPSTREAM_TIMEOUT_SECONDS: "10",
      },
    },
    {
      // The production build, as deployed.
      command: `npm run build && npm run start -- --hostname 127.0.0.1 --port ${PORT.frontend}`,
      url: local(PORT.frontend),
      timeout: 300_000,
      env: {
        REGISTRY_URL: local(PORT.registry),
        WEATHER_URL: local(PORT.weather),
        PLANNER_URL: local(PORT.planner),
      },
    },
  ],
});
