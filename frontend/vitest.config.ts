// Test-only configuration. The production image builds with vite.config.ts from
// a context that excludes `tests/`, so nothing there may import this file's
// dependencies; scripts/check-build-context.mjs enforces that separation.
import { mergeConfig } from "vite";
import { defineConfig } from "vitest/config";

import { createKnownConsoleLogDedupe } from "./tests/knownConsoleLogDedupe";
import viteConfig from "./vite.config";

const consoleLogs = createKnownConsoleLogDedupe();

export default mergeConfig(
  viteConfig,
  defineConfig({
    test: {
      environment: "jsdom",
      reporters: ["default", consoleLogs.reporter],
      onConsoleLog: consoleLogs.onConsoleLog,
      globals: true,
      setupFiles: ["./tests/unit/setup.ts"],
      include: ["tests/unit/**/*.{test,spec}.{ts,tsx}"],
      // Whole-test budget for the same reason; the per-query margin lives in
      // tests/unit/setup.ts.
      testTimeout: 15_000,
    },
  }),
);
