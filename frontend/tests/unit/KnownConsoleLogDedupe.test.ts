import { describe, expect, it, vi } from "vitest";

import { createKnownConsoleLogDedupe } from "../knownConsoleLogDedupe";

const listWarning =
  "Warning: [antd: List] The `List` component is deprecated and will be removed in the next major version. " +
  "If you're using version 6.6.0 or later, please use `Listy` instead.";

// Recorded console payloads, without Vitest's separate test-name heading.
const recordedPseudoStack = (caller: string) =>
  [
    "Error: Not implemented: window.getComputedStyle(elt, pseudoElt)",
    "    at module.exports (/workspace/frontend/node_modules/jsdom/lib/jsdom/browser/not-implemented.js:9:17)",
    "    at window.getComputedStyle (/workspace/frontend/node_modules/jsdom/lib/jsdom/browser/Window.js:895:7)",
    "    at measureScrollbarSize (/workspace/frontend/node_modules/@rc-component/util/lib/getScrollBarSize.js:35:34)",
    "    at getTargetScrollBarSize (/workspace/frontend/node_modules/@rc-component/util/lib/getScrollBarSize.js:87:10)",
    `    at /workspace/frontend/node_modules/${caller}`,
    "    at /workspace/frontend/node_modules/@rc-component/util/lib/hooks/useLayoutEffect.js:19:12",
    "    at commitHookEffectListMount (/workspace/frontend/node_modules/react-dom/cjs/react-dom.development.js:23189:26)",
    "    at commitPassiveMountOnFiber (/workspace/frontend/node_modules/react-dom/cjs/react-dom.development.js:24970:11)",
    "    at commitPassiveMountEffects_complete (/workspace/frontend/node_modules/react-dom/cjs/react-dom.development.js:24930:9)",
    "    at commitPassiveMountEffects_begin (/workspace/frontend/node_modules/react-dom/cjs/react-dom.development.js:24917:7) undefined",
  ].join("\n");

describe("known console output deduplication", () => {
  it("keeps the first complete chunk and preserves stdout, changed messages, and mixed errors", () => {
    const { onConsoleLog } = createKnownConsoleLogDedupe();
    const firstChunk = `${listWarning}\n${listWarning}\n`;
    expect(onConsoleLog(firstChunk, "stdout")).toBeUndefined();
    expect(onConsoleLog(firstChunk, "stderr")).toBeUndefined();
    expect(onConsoleLog(`${listWarning}\n`, "stderr")).toBe(false);
    expect(onConsoleLog(firstChunk, "stdout")).toBeUndefined();
    for (const unknown of [
      `${listWarning}\nError: unrelated application failure\n`,
      `Error: unrelated application failure\n${listWarning}\n`,
      listWarning.replace("Listy", "AnotherComponent"),
      `${listWarning} unexpected suffix`,
    ]) {
      expect(onConsoleLog(unknown, "stderr")).toBeUndefined();
      expect(onConsoleLog(unknown, "stderr")).toBeUndefined();
    }
  });

  it.each([
    "@rc-component/table/lib/Table.js:401:59",
    "@rc-component/portal/lib/useScrollLocker.js:22:62",
  ])("deduplicates only the complete recorded stack from %s", (caller) => {
    const { onConsoleLog } = createKnownConsoleLogDedupe();
    const stack = recordedPseudoStack(caller);
    expect(onConsoleLog(`${stack}\r\n`, "stderr")).toBeUndefined();
    expect(onConsoleLog(`${stack}\n`, "stderr")).toBe(false);
    expect(onConsoleLog(stack.replace(":35:34", ":36:34"), "stderr")).toBeUndefined();
    expect(onConsoleLog(`${stack}\nError: another failure`, "stderr")).toBeUndefined();
  });

  it("keeps mixed chunks intact without marking their known fragments as shown", () => {
    const { onConsoleLog } = createKnownConsoleLogDedupe();
    const table = recordedPseudoStack("@rc-component/table/lib/Table.js:401:59");
    const portal = recordedPseudoStack("@rc-component/portal/lib/useScrollLocker.js:22:62");
    expect(onConsoleLog(`${listWarning}\nnew diagnostic`, "stderr")).toBeUndefined();
    expect(onConsoleLog(listWarning, "stderr")).toBeUndefined();
    expect(onConsoleLog(`${listWarning}\n${table}\n`, "stderr")).toBeUndefined();
    expect(onConsoleLog(`${table}\n${listWarning}\n`, "stderr")).toBe(false);
    expect(onConsoleLog(`${table}\n${portal}\n`, "stderr")).toBeUndefined();
    expect(onConsoleLog(`${portal}\n${table}\n`, "stderr")).toBe(false);
  });

  it("shows the first known output again after each test-run start, including watch reruns", () => {
    const filter = createKnownConsoleLogDedupe();
    filter.reporter.onTestRunStart();
    expect(filter.onConsoleLog(listWarning, "stderr")).toBeUndefined();
    expect(filter.onConsoleLog(listWarning, "stderr")).toBe(false);
    filter.reporter.onTestRunStart();
    expect(filter.onConsoleLog(listWarning, "stderr")).toBeUndefined();
  });

  it("leaves real console calls and their spy assertions intact", () => {
    const original = console.error;
    const spy = vi.spyOn(console, "error");
    try {
      console.error(listWarning);
      console.error(listWarning);
      expect(spy).toHaveBeenCalledTimes(2);
      expect(spy).toHaveBeenNthCalledWith(1, listWarning);
      expect(spy).toHaveBeenNthCalledWith(2, listWarning);
    } finally {
      spy.mockRestore();
    }
    expect(console.error).toBe(original);
  });
});
