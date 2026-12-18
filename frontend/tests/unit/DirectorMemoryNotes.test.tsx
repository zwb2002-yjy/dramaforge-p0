import { fireEvent, render, screen } from "@testing-library/react";
import type { ComponentProps } from "react";
import { describe, expect, it, vi } from "vitest";

import { DirectorMemoryNotes } from "../../src/features/director/DirectorMemory";

const base = {
  quotes: ["本场只听脚步声"],
  evidence_message_ids: ["message-1"],
  personal_skill_eligible: false,
  scope_type: "scene" as const,
  scope_entity_id: "scene-1",
  source_thread_id: "thread-1",
  exception_to: null,
  stale_reason: null,
};

function props(items: ComponentProps<typeof DirectorMemoryNotes>["items"]) {
  return {
    projectId: "project-1",
    context: null,
    items,
    threadId: "thread-1",
    skillId: null,
    replacing: false,
    saving: false,
    canPrepare: true,
    onSave: vi.fn(),
    onPrepare: vi.fn(),
  };
}

describe("DirectorMemoryNotes promotion actions", () => {
  it("offers promotion for an eligible scoped note", () => {
    const onPromote = vi.fn();
    render(
      <DirectorMemoryNotes
        {...props([
          {
            ...base,
            id: "note-1",
            status: "active",
            promoted: false,
            promoted_from: null,
            promotion_eligible: true,
          },
        ])}
        context={{ selected_refs: [{ kind: "scene", id: "scene-1" }] }}
        onPromote={onPromote}
        onWithdraw={vi.fn()}
      />,
    );
    const button = screen.getByRole("button", { name: "提升到全片" });
    fireEvent.click(button);
    expect(onPromote).toHaveBeenCalledWith("note-1");
    expect(screen.queryByRole("button", { name: "撤回全片规则" })).not.toBeInTheDocument();
  });

  it("shows the promoted state and offers withdrawal", () => {
    const onWithdraw = vi.fn();
    render(
      <DirectorMemoryNotes
        {...props([
          {
            ...base,
            id: "note-2",
            scope_type: "project",
            scope_entity_id: "project-1",
            status: "active",
            promoted: true,
            promoted_from: "thread-1",
            promotion_eligible: false,
          },
        ])}
        onPromote={vi.fn()}
        onWithdraw={onWithdraw}
      />,
    );
    expect(screen.getByText("已提升为全片规则。")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "撤回全片规则" }));
    expect(onWithdraw).toHaveBeenCalledWith("note-2");
    expect(screen.queryByRole("button", { name: "提升到全片" })).not.toBeInTheDocument();
  });
});
