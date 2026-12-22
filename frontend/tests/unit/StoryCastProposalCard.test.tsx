import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { UiProvider } from "../../src/components/ui";
import { StoryCastProposalCard } from "../../src/features/director/StoryCastProposalCard";

const roles = [
  { kind: "new", key: "zhou", name: "小舟", description: "看守古桥水闸。" },
  { kind: "adopted", key: "lan", name: "阿岚", version_number: 2 },
];
const lines = [
  {
    episode_number: 1,
    scene_number: 1,
    shot_number: 1,
    role_key: "zhou",
    dialogue: "先别开闸。",
    screen_role: "primary",
  },
  {
    episode_number: 1,
    scene_number: 1,
    shot_number: 2,
    role_key: "lan",
    dialogue: "灯已经挂好了。",
    screen_role: "secondary",
  },
];
function response(body: unknown) {
  return Promise.resolve(
    new Response(JSON.stringify(body), {
      status: 200,
      headers: { "Content-Type": "application/json" },
    }),
  );
}

afterEach(() => vi.unstubAllGlobals());

describe("Story and cast proposal in the ordinary conversation", () => {
  it("shows the whole package before approval and only continues from a verified receipt", async () => {
    const writes: unknown[] = [];
    const follow = vi.fn();
    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
        const path = new URL(String(input), "http://local.test").pathname;
        if (path.endsWith("/auth/csrf")) return response({ csrf_token: "csrf" });
        if (path.endsWith("/apply")) {
          writes.push(JSON.parse(String(init?.body)));
          return response({ accepted: ["story", "shot-1", "shot-2"], failed: [] });
        }
        if (path.endsWith("/proposals/cast")) {
          return response({
            project_id: "project",
            thread_id: "thread",
            scope_type: "project",
            scope_entity_id: "project",
            status: writes.length ? "applied" : "pending",
            items: [
              {
                id: "story",
                command: "story.set_script_document",
                status: writes.length ? "accepted" : "pending",
                payload: {
                  approved_story_cast: { cast: { roles, lines } },
                  raw_text: "旁白[lantern]：灯映在水里。",
                  ...(writes.length && {
                    story_cast_receipt: {
                      roles: { zhou: { version_number: 1 }, lan: { version_number: 2 } },
                    },
                  }),
                },
              },
              { id: "shot-1", command: "story.upsert_shot", status: "pending" },
              { id: "shot-2", command: "story.upsert_shot", status: "pending" },
            ],
          });
        }
        return response(null);
      }),
    );
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <UiProvider>
        <QueryClientProvider client={client}>
          <StoryCastProposalCard
            projectId="project"
            threadId="thread"
            proposalId="cast"
            onContinue={follow}
          />
        </QueryClientProvider>
      </UiProvider>,
    );
    expect(await screen.findByText("先确认人物和故事")).toBeVisible();
    expect(screen.getByText("看守古桥水闸。")).toBeVisible();
    expect(screen.getByText(/采用角色版本 2/)).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "逐句对白分配" }));
    expect(await screen.findByText(/小舟.*先别开闸/)).toBeVisible();
    expect(screen.getByText(/阿岚.*灯已经挂好了/)).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "查看完整故事（含旁白）" }));
    expect(await screen.findByText("旁白[lantern]：灯映在水里。")).toBeVisible();
    expect(writes).toHaveLength(0);
    fireEvent.click(screen.getByRole("button", { name: "确认人物和故事" }));
    await waitFor(() =>
      expect(writes).toEqual([
        {
          decisions: ["story", "shot-1", "shot-2"].map((item_id) => ({
            item_id,
            decision: "accepted",
          })),
          continue_after_apply: false,
        },
      ]),
    );
    expect(await screen.findByText(/已确认人物、故事和对白分配/)).toBeVisible();
    expect(follow).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "准备继续制定制作方案" }));
    expect(follow).toHaveBeenCalledTimes(1);
  });
});
