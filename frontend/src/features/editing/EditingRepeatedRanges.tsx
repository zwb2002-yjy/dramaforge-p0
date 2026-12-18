import { useMemo } from "react";
import { Button, Disclosure } from "../../components/ui";
import type { TimelinePreviewRead } from "./api";
import { timelineTime } from "./clipPresentation";
import { repeatedVideoRanges, type RepeatedRangeLocation } from "./repeatedVideoRanges";
import type { EditableClip } from "./useTimelineDraft";

const SHOWN_GROUPS = 5;

export function EditingRepeatedRanges({
  plan,
  draftClips,
  onLocate,
}: {
  plan: TimelinePreviewRead;
  draftClips: EditableClip[];
  onLocate: (location: RepeatedRangeLocation) => void;
}) {
  const findings = useMemo(() => repeatedVideoRanges(plan.clips), [plan.clips]);
  if (!findings.length) return null;
  const indexById = new Map(draftClips.map((clip, index) => [clip.id, index + 1]));
  return (
    <Disclosure title="核对重复画面" compact lazy>
      <p>
        同一个已选视频的部分时间段被重复放入剪辑。这可能是有意的回放或衔接，仅供核对，不会改动剪辑。
      </p>
      <ol>
        {findings.slice(0, SHOWN_GROUPS).map(({ sourceInMs, sourceOutMs, locations }) => (
          <li key={JSON.stringify(locations)}>
            <span>
              原视频 {timelineTime(sourceInMs)} 至 {timelineTime(sourceOutMs)}
            </span>{" "}
            {locations.map((location) => {
              const index = indexById.get(location.clipId);
              return index ? (
                <Button
                  key={location.clipId}
                  type="button"
                  tone="ghost"
                  onClick={() => onLocate(location)}
                >
                  定位片段 {index}
                </Button>
              ) : null;
            })}
          </li>
        ))}
      </ol>
      {findings.length > SHOWN_GROUPS && <p>还有更多重复用法，此处先列出 5 组。</p>}
      <p className="muted">这里只比较原视频与时间范围，不判断相似画面、动作或声音。</p>
    </Disclosure>
  );
}
