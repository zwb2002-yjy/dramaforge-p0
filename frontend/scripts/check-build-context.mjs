// The production image builds with `frontend/` as its Docker context and
// `.dockerignore` removes `tests/`. Vite resolves `vite.config.ts` before any
// compilation, so a single test-only import there breaks `npm run build` in the
// release and offline-install images while the quality gate (repo-root context)
// stays green. This check keeps that separation honest.
import { readFile } from "node:fs/promises";
import path from "node:path";
import { fileURLToPath } from "node:url";

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const configFile = "vite.config.ts";
const problems = [];

const ignoreLines = (await readFile(path.join(root, ".dockerignore"), "utf8"))
  .split(/\r?\n/)
  .map((line) => line.trim())
  .filter((line) => line && !line.startsWith("#"));
const ignored = new Set(
  ignoreLines.map((line) => line.replace(/^\//, "").replace(/\/.*$/, "").split("/")[0]),
);

const source = await readFile(path.join(root, configFile), "utf8");
const specifiers = [...source.matchAll(/(?:from\s+|import\s*\(\s*|import\s+)"([^"]+)"/g)].map(
  (match) => match[1],
);

for (const specifier of specifiers) {
  if (!specifier.startsWith("./") && !specifier.startsWith("../")) continue;
  const resolved = path.relative(root, path.resolve(root, specifier)).split(path.sep).join("/");
  const first = resolved.split("/")[0];
  if (ignored.has(first)) {
    problems.push(
      `${configFile} imports "${specifier}", which the Docker context excludes (${first}/)`,
    );
  }
}

if (problems.length > 0) {
  console.error(
    [
      "Production build context is broken:",
      ...problems.map((problem) => `  - ${problem}`),
      "Move test-only wiring to vitest.config.ts; the production image cannot see it.",
    ].join("\n"),
  );
  process.exit(1);
}
