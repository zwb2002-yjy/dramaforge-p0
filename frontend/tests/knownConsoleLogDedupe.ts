import type { Reporter } from "vitest/node";

const modules = "/workspace/frontend/node_modules";
const listWarning =
  "Warning: [antd: List] The `List` component is deprecated and will be removed in the next major version. " +
  "If you're using version 6.6.0 or later, please use `Listy` instead.";
const pseudoElementStack = (caller: string) =>
  [
    "Error: Not implemented: window.getComputedStyle(elt, pseudoElt)",
    `    at module.exports (${modules}/jsdom/lib/jsdom/browser/not-implemented.js:9:17)`,
    `    at window.getComputedStyle (${modules}/jsdom/lib/jsdom/browser/Window.js:895:7)`,
    `    at measureScrollbarSize (${modules}/@rc-component/util/lib/getScrollBarSize.js:35:34)`,
    `    at getTargetScrollBarSize (${modules}/@rc-component/util/lib/getScrollBarSize.js:87:10)`,
    `    at ${modules}/${caller}`,
    `    at ${modules}/@rc-component/util/lib/hooks/useLayoutEffect.js:19:12`,
    `    at commitHookEffectListMount (${modules}/react-dom/cjs/react-dom.development.js:23189:26)`,
    `    at commitPassiveMountOnFiber (${modules}/react-dom/cjs/react-dom.development.js:24970:11)`,
    `    at commitPassiveMountEffects_complete (${modules}/react-dom/cjs/react-dom.development.js:24930:9)`,
    `    at commitPassiveMountEffects_begin (${modules}/react-dom/cjs/react-dom.development.js:24917:7) undefined`,
  ].join("\n");
const knownBlocks = [
  listWarning,
  pseudoElementStack("@rc-component/table/lib/Table.js:401:59"),
  pseudoElementStack("@rc-component/portal/lib/useScrollLocker.js:22:62"),
];

/** Presentation only: retain whole chunks if any part is new or unrecognized. */
export function createKnownConsoleLogDedupe() {
  const shown = new Set<string>();
  return {
    reporter: {
      onTestRunStart() {
        shown.clear();
      },
    } satisfies Pick<Reporter, "onTestRunStart">,
    onConsoleLog(log: string, type: "stdout" | "stderr"): false | undefined {
      if (type !== "stderr") return;
      const text = log.replace(/\r\n/g, "\n");
      const observed = new Set<string>();
      let cursor = 0;
      while (cursor < text.length) {
        if (text[cursor] === "\n") {
          cursor++;
          continue;
        }
        const known = knownBlocks.find(
          (block) =>
            text.startsWith(block, cursor) &&
            (cursor + block.length === text.length || text[cursor + block.length] === "\n"),
        );
        if (!known) return;
        observed.add(known);
        cursor += known.length;
      }
      if (!observed.size) return;
      const duplicate = [...observed].every((block) => shown.has(block));
      for (const block of observed) shown.add(block);
      if (duplicate) return false;
    },
  };
}
