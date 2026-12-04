import { act, renderHook } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import type { EditSessionRead } from "../../src/features/editing/api";
import { useTimelineDraft } from "../../src/features/editing/useTimelineDraft";

function session(id = "s1", version = 1): EditSessionRead {
  return {
    id,
    project_id: "p1",
    version,
    name: "Cut",
    status: "draft",
    timeline: {
      clips: [
        { id: "c1", shot_id: "shot1", duration_seconds: 3 },
        { id: "c2", shot_id: "shot2", duration_seconds: 4 },
      ],
      metadata: {},
    },
    production_lineage: { readonly: true },
    source_evidence_redacted: false,
    created_at: "2026-09-01T00:00:00Z",
    updated_at: "2026-09-01T00:00:00Z",
  };
}
function mount() {
  return renderHook(({ persisted }) => useTimelineDraft("p1", persisted.id, persisted), {
    initialProps: { persisted: session() },
  });
}

describe("Timeline draft lifecycle", () => {
  it("keeps schema 2 and its typed source through draft changes and Save", () => {
    const original = session();
    const source = { kind: "asset_version", asset_id: "a1", asset_version_id: "av1" };
    original.timeline = {
      schema_version: 2,
      clips: [{ id: "c1", source, duration_seconds: 4 }],
      metadata: {},
    };
    const { result } = renderHook(() => useTimelineDraft("p1", "s1", original));
    act(() => result.current.updateClipField(0, "subtitle", "字幕"));
    expect(result.current.captureSave().timeline).toMatchObject({
      schema_version: 2,
      clips: [{ source, subtitle: "字幕" }],
    });
  });

  it.each([
    { inFlightSubtitle: undefined, dirty: false },
    { inFlightSubtitle: "保存期间补的字幕", dirty: true },
  ])("accepts the first public clip save with dirty=$dirty", ({ inFlightSubtitle, dirty }) => {
    const original = { ...session(), timeline: { clips: [], metadata: {} } };
    const { result } = renderHook(() => useTimelineDraft("p1", "s1", original));
    expect(result.current.draft?.schema_version).toBeUndefined();
    const source = {
      kind: "public_material" as const,
      publication_id: "publication-1",
      publication_item_id: "item-1",
      public_asset_link_id: "link-1",
    };
    act(() => {
      result.current.applyCutSource(
        { action: "append", source, seconds: 5, resetCrop: false, mediaKind: "video" },
        "",
      );
      result.current.updateClipField(0, "source_out_seconds", 5);
      result.current.updateClipField(0, "subtitle", "灯初上，水巷醒了。");
    });
    const input = result.current.captureSave();
    expect(input.timeline).toMatchObject({
      schema_version: 2,
      clips: [
        { source, duration_seconds: 5, source_out_seconds: 5, subtitle: "灯初上，水巷醒了。" },
      ],
    });
    expect(Object.keys(input.timeline)).not.toEqual(Object.keys(result.current.draft!));
    if (inFlightSubtitle)
      act(() => result.current.updateClipField(0, "subtitle", inFlightSubtitle));

    const saved = { ...session("s1", 2), timeline: input.timeline };
    act(() => expect(result.current.acceptSaved(saved, input)).toBe(true));
    expect(result.current.baselineVersion).toBe(2);
    expect(result.current.baseline?.clips[0].subtitle).toBe("灯初上，水巷醒了。");
    expect(result.current.draft?.clips[0].subtitle).toBe(inFlightSubtitle ?? "灯初上，水巷醒了。");
    expect(result.current.dirty).toBe(dirty);
  });

  it("updates a cropped clip atomically and rejects a moved clip's stale track index", () => {
    const { result } = mount();
    const original = result.current.draft!.clips[0];
    act(() =>
      result.current.replaceClip(0, {
        ...original,
        source_in_seconds: 1,
        source_out_seconds: 3,
        duration_seconds: 2,
      }),
    );
    expect(result.current.draft!.clips[0]).toMatchObject({
      id: "c1",
      shot_id: "shot1",
      source_in_seconds: 1,
      source_out_seconds: 3,
      duration_seconds: 2,
    });
    expect(result.current.baseline!.clips[0].duration_seconds).toBe(3);
    expect(result.current.dirty).toBe(true);
    act(() => result.current.reorderClip(0, 1));
    act(() => result.current.replaceClip(0, { ...original, duration_seconds: 99 }));
    expect(result.current.draft!.clips[0]).toMatchObject({ id: "c2", duration_seconds: 4 });
  });
  it("refreshes a clean draft, but preserves dirty content and its baseline version", () => {
    const { result, rerender } = mount();
    rerender({ persisted: session("s1", 2) });
    expect(result.current.baselineVersion).toBe(2);
    act(() => result.current.updateClipField(0, "subtitle", "local"));
    rerender({ persisted: session("s1", 3) });
    expect(result.current.draft?.clips[0].subtitle).toBe("local");
    expect(result.current.baselineVersion).toBe(2);
    expect(result.current.dirty).toBe(true);
  });

  it("captures allow-listed Save input without mutating draft on a failed/409 request", () => {
    const { result } = mount();
    act(() => result.current.updateTimelineMetadata("music", "local"));
    const input = result.current.captureSave();
    expect(Object.keys(input.timeline).sort()).toEqual(["clips", "metadata"]);
    expect(input.expectedVersion).toBe(1);
    // A failed server request has no receipt to accept.
    expect(result.current.baselineVersion).toBe(1);
    expect(result.current.dirty).toBe(true);
    expect(result.current.draft?.metadata.music).toBe("local");
  });

  it("accepts a save but preserves edits made after that request was submitted", () => {
    const { result } = mount();
    act(() => result.current.updateClipField(0, "subtitle", "submitted"));
    const input = result.current.captureSave();
    act(() => result.current.updateClipField(0, "subtitle", "newer"));
    const saved = { ...session("s1", 2), timeline: input.timeline };
    act(() => expect(result.current.acceptSaved(saved, input)).toBe(true));
    expect(result.current.baseline?.clips[0].subtitle).toBe("submitted");
    expect(result.current.baselineVersion).toBe(2);
    expect(result.current.draft?.clips[0].subtitle).toBe("newer");
    expect(result.current.dirty).toBe(true);
  });

  it("does not roll back an accepted clean save from an older query response", () => {
    const { result, rerender } = mount();
    act(() => result.current.updateClipField(0, "subtitle", "saved"));
    const input = result.current.captureSave();
    act(() => result.current.acceptSaved({ ...session("s1", 2), timeline: input.timeline }, input));
    rerender({ persisted: session("s1", 1) });
    expect(result.current.baselineVersion).toBe(2);
    expect(result.current.draft?.clips[0].subtitle).toBe("saved");
    expect(result.current.dirty).toBe(false);
  });

  it("isolates route lifetimes and rejects a stale save even after returning to the same session", () => {
    const { result, rerender } = mount();
    act(() => result.current.updateClipField(0, "subtitle", "old local"));
    const input = result.current.captureSave();
    rerender({ persisted: session("s2") });
    expect(result.current.dirty).toBe(false);
    expect(result.current.draft?.clips[0].subtitle).toBeUndefined();
    act(() => expect(result.current.acceptSaved(session("s1", 2), input)).toBe(false));
    rerender({ persisted: session("s1") });
    act(() => expect(result.current.acceptSaved(session("s1", 2), input)).toBe(false));
    expect(result.current.baselineVersion).toBe(1);
  });

  it("applies suggestions atomically and refuses invalid or duplicate reorder identities", () => {
    const { result } = mount();
    for (const clip_ids of [
      ["c1", "missing"],
      ["c1", "c1"],
    ]) {
      act(() =>
        expect(
          result.current.applySuggestion(
            [
              { operation: "set_clip_duration", clip_id: "c1", duration_seconds: 9 },
              { operation: "reorder_clips", clip_ids },
            ],
            1,
          ),
        ).not.toBeNull(),
      );
      expect(result.current.draft?.clips[0].duration_seconds).toBe(3);
      expect(result.current.dirty).toBe(false);
    }
    act(() =>
      expect(
        result.current.applySuggestion([{ operation: "reorder_clips", clip_ids: ["c2", "c1"] }], 1),
      ).toBeNull(),
    );
    expect(result.current.draft?.clips.map((clip) => clip.id)).toEqual(["c2", "c1"]);
    expect(result.current.dirty).toBe(true);
  });
});
