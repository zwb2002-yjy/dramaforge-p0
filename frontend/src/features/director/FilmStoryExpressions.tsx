import { Disclosure } from "../../components/ui";
import type { components } from "../../shared/api/generated";
import { CitationLinks } from "../knowledge/SourceExcerptDrawer";

export function FilmStoryExpressions({
  projectId,
  expressions,
}: {
  projectId: string;
  expressions?: components["schemas"]["FilmExpressionView"][];
}) {
  const phase = expressions?.[0]?.phase;
  const title = phase === "delivered" ? "成片采用的剧本出处" : "剧本表达与出处";
  return (
    <Disclosure title={title} compact lazy>
      {!expressions?.length ? (
        <p>本版本未留逐点证据，不能据此确定史实。</p>
      ) : (
        <>
          <p>
            {phase === "planned"
              ? "下列短句待采用。"
              : phase === "delivered"
                ? "来自本次成片交付所用的正式剧本。"
                : "来自已采用的正式剧本。"}
            标注不能代替史实审阅。
          </p>
          <ul>
            {expressions.map((point, index) => (
              <li key={index}>
                <p>
                  {point.field === "narration"
                    ? `旁白 · ${point.segment_key}`
                    : `第 ${point.scene_number} 场 · 第 ${point.shot_number} 个画面 · ${point.field === "dialogue" ? "对白" : "描述"}`}
                  {point.script_version != null && ` · 剧本 v${point.script_version}`}
                </p>
                <p>「{point.phrase}」</p>
                <p>
                  {point.kind === "artistic"
                    ? "艺术创作，不是史实"
                    : point.kind === "uncertain"
                      ? "待核实，不作为史实"
                      : point.citation
                        ? "用户标注依据"
                        : "已有依据记录，原文当前不可读"}
                </p>
                {point.citation && (
                  <CitationLinks citations={[point.citation]} projectId={projectId} />
                )}
              </li>
            ))}
          </ul>
          {expressions[0].receipt_id && (
            <Disclosure title="采用记录" compact>
              <code>{expressions[0].receipt_id}</code>
            </Disclosure>
          )}
        </>
      )}
    </Disclosure>
  );
}
