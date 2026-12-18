import { readFile } from "node:fs/promises";
import { expect, test, type Locator } from "@playwright/test";

import { PROJECT_ID, SCENE_ID } from "./professional-mocks";
import { installShotJourneyMock } from "./shot-journey-mocks";

test.describe.configure({ retries: 0 });

async function measureSelection(card: Locator, shotNumber: number) {
  await card.scrollIntoViewIfNeeded();
  const sample = await card.evaluateHandle((button, number) => {
    const scopePattern = new RegExp(`第\\s*${number}\\s*镜`);
    const reachedScope = () => {
      const scope = document.querySelector(
        '[aria-label="项目导演对话"] [data-testid="director-current-scope"]',
      );
      const geometry = scope?.getBoundingClientRect();
      return (
        button.getAttribute("aria-pressed") === "true" &&
        geometry &&
        geometry.width > 0 &&
        geometry.height > 0 &&
        geometry.top >= 0 &&
        geometry.bottom <= window.innerHeight &&
        getComputedStyle(scope!).visibility === "visible" &&
        scopePattern.test(scope?.textContent ?? "")
      );
    };
    const result = new Promise<number>((resolve, reject) => {
      button.addEventListener(
        "click",
        () => {
          const began = performance.now();
          const verifyPaint = () => {
            if (reachedScope()) {
              requestAnimationFrame(() => {
                if (reachedScope()) resolve(performance.now() - began);
                else requestAnimationFrame(verifyPaint);
              });
            } else if (performance.now() - began < 3000) {
              requestAnimationFrame(verifyPaint);
            } else {
              reject(new Error(`Director did not display shot ${number}`));
            }
          };
          requestAnimationFrame(verifyPaint);
        },
        { once: true },
      );
    });
    return { result };
  }, shotNumber);
  try {
    await card.click();
    return await sample.evaluate(({ result }) => result);
  } finally {
    await sample.dispose();
  }
}

for (const count of [1, 30, 100]) {
  test(`${count} Shots / ${count * 3} candidates have bounded initial media and responsive cached selection`, async ({
    page,
  }, info) => {
    const state = await installShotJourneyMock(page);
    const prototype = state.shots[0];
    state.shots.splice(
      0,
      state.shots.length,
      ...Array.from({ length: count }, (_, index) => ({
        ...prototype,
        id:
          index === 0
            ? prototype.id
            : `10000000-0000-4000-8000-${index.toString(16).padStart(12, "0")}`,
        shot_number: index + 1,
        sort_order: index + 1,
        visual_description: `资源镜头 ${index + 1}`,
      })),
    );
    for (const shot of state.shots)
      state.candidates[shot.id] = Array.from({ length: 3 }, (_, index) => ({
        artifact_id: `resource-${shot.shot_number}-${index}`,
        node_run_id: `resource-run-${shot.shot_number}-${index}`,
        node_key: index === 2 ? "video" : "keyframe",
        stage: index === 2 ? "video" : "image_keyframe",
        status: "completed",
        artifact_type: index === 2 ? "video" : "image",
        mime_type: index === 2 ? "video/mp4" : "image/png",
        review_allowed: false,
        review_decision: null,
        review_node_run_id: null,
        review_artifact_id: null,
      }));
    const errors: string[] = [];
    let requests = 0,
      media = 0;
    page.on("pageerror", (error) => errors.push(error.message));
    page.on("request", (request) => {
      const path = new URL(request.url()).pathname;
      if (path.startsWith("/api/")) requests += 1;
      if (/\/artifacts\/[^/]+\/content$/.test(path)) media += 1;
    });
    await page.setViewportSize({ width: 1440, height: 900 });
    const started = Date.now();
    await page.goto(`/projects/${PROJECT_ID}?sceneId=${SCENE_ID}`);
    const director = page.getByRole("complementary", { name: "项目导演对话" });
    const scope = director.getByTestId("director-current-scope");
    const strip = page.getByTestId("shot-strip");
    await expect(strip).toBeVisible();
    await expect(strip.getByTestId(/^shot-strip-card-/)).toHaveCount(count);
    const firstScreenMs = Date.now() - started;
    const initial = { requests, media };
    expect(initial.media).toBeLessThanOrEqual(5);
    expect(await page.locator("video").count()).toBeLessThanOrEqual(1);
    const cdp = await page.context().newCDPSession(page);
    await cdp.send("Performance.enable");
    const initialMetrics = await cdp.send("Performance.getMetrics");
    const targets = [state.shots[0], state.shots[state.shots.length - 1]];
    for (const target of new Set(targets)) {
      const card = strip.getByTestId(`shot-strip-card-${target.id}`);
      await card.click();
      await expect(card).toHaveAttribute("aria-pressed", "true");
      await expect(scope).toContainText(new RegExp(`第\\s*${target.shot_number}\\s*镜`));
    }
    const durations: number[] = [];
    for (let index = 0; index < 30; index += 1) {
      const target = targets[index % targets.length];
      const card = strip.getByTestId(`shot-strip-card-${target.id}`);
      if (count === 1) {
        await page.getByRole("button", { name: "返回项目讨论", exact: true }).click();
        await expect(card).toHaveAttribute("aria-pressed", "false");
      }
      await expect(card).toHaveAttribute("aria-pressed", "false");
      durations.push(await measureSelection(card, target.shot_number));
    }
    const scrollExtent = await strip.evaluate((element) => ({
      viewport: element.clientWidth,
      maximum: element.scrollWidth - element.clientWidth,
    }));
    const scrollSamples: { elapsedMs: number; requested: number; observed: number }[] = [];
    if (count > 1) {
      expect(scrollExtent.maximum).toBeGreaterThan(0);
      await strip.evaluate((element) => element.scrollTo({ left: 0, behavior: "instant" }));
      await strip.hover();
      await page.mouse.wheel(scrollExtent.viewport, 0);
      await expect.poll(() => strip.evaluate((element) => element.scrollLeft)).toBeGreaterThan(0);
      for (let index = 0; index < 30; index += 1) {
        const requested = index % 2 === 0 ? 0 : scrollExtent.maximum;
        const sample = await strip.evaluate(async (element, requested) => {
          const started = performance.now();
          element.scrollTo({ left: requested, behavior: "instant" });
          await new Promise<void>((resolve) => requestAnimationFrame(() => resolve()));
          return {
            elapsedMs: performance.now() - started,
            requested,
            observed: element.scrollLeft,
          };
        }, requested);
        expect(Math.abs(sample.observed - requested)).toBeLessThanOrEqual(1);
        scrollSamples.push(sample);
      }
    } else {
      expect(scrollExtent.maximum).toBe(0);
    }
    await expect(scope).toContainText(
      new RegExp(`第\\s*${targets[targets.length - 1].shot_number}\\s*镜`),
    );
    const metrics = await cdp.send("Performance.getMetrics");
    const metric = (values: typeof metrics, name: string) =>
      values.metrics.find((item) => item.name === name)?.value ?? null;
    const p95 = [...durations].sort((a, b) => a - b)[Math.ceil(durations.length * 0.95) - 1];
    const evidence = {
      shots: count,
      candidates: count * 3,
      viewport: "1440x900",
      firstScreenMs,
      initial,
      requests,
      media,
      interactionCount: durations.length,
      p95Ms: p95,
      durations,
      scroll: {
        ...scrollExtent,
        status: scrollSamples.length ? "measured" : "not_applicable_no_overflow",
        measurement: "DOM scrollTo to next animation frame; wheel movement verified separately",
        samples: scrollSamples,
        p95Ms: scrollSamples.length
          ? scrollSamples.map((sample) => sample.elapsedMs).sort((a, b) => a - b)[
              Math.ceil(scrollSamples.length * 0.95) - 1
            ]
          : null,
      },
      measurement: "Pointer click to visible Director shot context on two animation frames",
      initialHeap: metric(initialMetrics, "JSHeapUsedSize"),
      finalHeap: metric(metrics, "JSHeapUsedSize"),
      domNodes: metric(metrics, "Nodes"),
      browser: page.context().browser()?.version(),
      cpu: await readFile("/sys/fs/cgroup/cpu.max", "utf8").catch(() => null),
      memory: await readFile("/sys/fs/cgroup/memory.max", "utf8").catch(() => null),
      fixture: "controlled API, no backend latency or Provider qualification claim",
    };
    await info.attach("workbench-resource", {
      body: JSON.stringify(evidence, null, 2),
      contentType: "application/json",
    });
    console.log(`${count} 镜 · P95 ${p95.toFixed(1)}ms`);
    expect(p95).toBeLessThan(200);
    expect(errors).toEqual([]);
    expect(
      state.requests.filter((item) =>
        /\/(executions|formal-keyframe|formal-video)$/.test(item.path),
      ),
    ).toEqual([]);
  });
}
