import { execFileSync } from "node:child_process";
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import { afterEach, describe, expect, it } from "vitest";

// Vitest runs with the frontend checkout as the working directory.
const script = resolve(process.cwd(), "scripts/check-build-context.mjs");

const roots: string[] = [];

function fixture(files: Record<string, string>): string {
  const root = mkdtempSync(join(tmpdir(), "df-build-context-"));
  roots.push(root);
  for (const [name, content] of Object.entries(files)) {
    mkdirSync(join(root, name, ".."), { recursive: true });
    writeFileSync(join(root, name), content, "utf8");
  }
  return root;
}

function run(root: string): { status: number; stdout: string; stderr: string } {
  try {
    const stdout = execFileSync("node", [script, root], { encoding: "utf8" });
    return { status: 0, stdout, stderr: "" };
  } catch (error) {
    const failure = error as { status?: number; stdout?: string; stderr?: string };
    return {
      status: failure.status ?? 1,
      stdout: failure.stdout ?? "",
      stderr: failure.stderr ?? "",
    };
  }
}

afterEach(() => {
  while (roots.length) rmSync(roots.pop()!, { recursive: true, force: true });
});

describe("check-build-context", () => {
  it("accepts a production config whose imports stay inside the Docker context", () => {
    const root = fixture({
      ".dockerignore": "node_modules\ndist\ntests\n",
      "vite.config.ts": `import react from "react";
const lazy = () => import("node:path");
export default { plugins: [react()], lazy };
`,
    });
    const result = run(root);
    expect(result.status).toBe(0);
    expect(result.stderr).toBe("");
  });

  it("rejects a static import that reaches into the excluded test tree", () => {
    const root = fixture({
      ".dockerignore": "tests\n",
      "vite.config.ts": `import { createKnownConsoleLogDedupe } from "./tests/knownConsoleLogDedupe";
export default {};
`,
    });
    const result = run(root);
    expect(result.status).toBe(1);
    expect(result.stderr).toContain('imports "./tests/knownConsoleLogDedupe"');
    expect(result.stderr).toContain("tests/");
  });

  it("rejects a dynamic import that reaches into the excluded test tree", () => {
    const root = fixture({
      ".dockerignore": "tests\n",
      "vite.config.ts": `const load = () => import("./tests/fixture");
export default { load };
`,
    });
    const result = run(root);
    expect(result.status).toBe(1);
    expect(result.stderr).toContain('imports "./tests/fixture"');
  });

  it("fails closed when it cannot read its own inputs", () => {
    const root = fixture({
      "vite.config.ts": "export default {};\n",
    });
    const result = run(root);
    expect(result.status).toBe(1);
    expect(result.stderr).toContain("Production build context check failed");
  });
});
