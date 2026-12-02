/// <reference types="vitest/config" />
import path from "node:path";
import { fileURLToPath } from "node:url";

import react from "@vitejs/plugin-react";
import { compression } from "vite-plugin-compression2";
import { defineConfig } from "vite";

import { createKnownConsoleLogDedupe } from "./tests/knownConsoleLogDedupe";

const rootDir = path.dirname(fileURLToPath(import.meta.url));
const apiTarget = process.env.DRAMAFORGE_API_URL ?? "http://127.0.0.1:8080";
const usePolling = process.env.DRAMAFORGE_VITE_POLLING === "true";
const consoleLogs = createKnownConsoleLogDedupe();

export default defineConfig({
  cacheDir: "./tmp/vite-cache",
  plugins: [
    react(),
    // Precompress assets for the formal Nginx gateway (`gzip_static`). The
    // gateway image serves only `.gz`, so gzip is the single explicit
    // algorithm — do not add brotli without a Nginx module change.
    compression({ algorithms: ["gzip"] }),
  ],
  resolve: {
    alias: {
      "@": path.resolve(rootDir, "src"),
    },
  },
  server: {
    port: 5173,
    watch: {
      // Docker Desktop does not always propagate Windows bind-mount rename
      // events into the Linux container. The live preview opts into polling;
      // ordinary host development keeps native events and their lower cost.
      usePolling,
      interval: usePolling ? 250 : undefined,
      // Editors that write atomically create `.<name>.<pid>.<id>.tmpdir/`
      // next to the target file and rename it into place. Watching that
      // transient directory throws EBUSY on Windows and kills the dev server,
      // so it is ignored; the final file is still watched normally.
      ignored: ["**/.*.tmpdir/**", "**/*.tmpdir/**"],
    },
    proxy: {
      // The local development gateway is published on port 8080.
      "/api": apiTarget,
      "/health": apiTarget,
    },
  },
  build: {
    rollupOptions: {
      output: {
        // Function form keeps each vendor family in its own cacheable chunk
        // (the object form merged react into the tanstack chunk).
        manualChunks(id) {
          if (!id.includes("node_modules")) return undefined;
          if (id.includes("react-dom")) return "vendor-react";
          if (id.includes("react-router")) return "vendor-tanstack";
          if (id.includes("@tanstack")) return "vendor-tanstack";
          if (
            id.includes("/antd/") ||
            id.includes("/@ant-design/") ||
            id.includes("/@rc-component/")
          )
            return "vendor-antd";
          if (id.includes("lucide-react")) return "vendor-lucide";
          if (id.includes("react")) return "vendor-react";
          return undefined;
        },
      },
    },
  },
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
});
