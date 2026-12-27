import type { ReactNode } from "react";
import { sourceOriginalUrl } from "../project-files/api";
import { locatorText } from "../project-files/locatorText";
import type { ResearchRevisionRead } from "./api";

const labels: Record<string, string> = {
  text: "正文",
  description: "描述",
  display_name: "名称",
  aliases: "别名",
  coverage_note: "覆盖范围",
  theme: "主题",
  interpretation: "释义",
  related_material: "关联资料",
  items: "时间线",
  time: "时间",
  label: "名称",
  precision: "精度",
  start: "开始",
  end: "结束",
  related_person_ids: "相关人物",
  related_place_ids: "相关地点",
  related_entry_ids: "相关知识",
  participant_entry_ids: "参与人物",
  place_entry_ids: "相关地点",
  event_entry_id: "关联事件",
  public_url: "公开地址",
  locator_note: "出处",
};

export function ContentFields({ value }: { value: Record<string, unknown> }) {
  function display(item: unknown): ReactNode {
    if (Array.isArray(item)) {
      return (
        <ul>
          {item.map((child, index) => (
            <li key={index}>{display(child)}</li>
          ))}
        </ul>
      );
    }
    if (item && typeof item === "object")
      return <ContentFields value={item as Record<string, unknown>} />;
    return String(item ?? "");
  }
  const fields = Object.entries(value).filter(
    ([key, item]) =>
      key !== "schema_version" &&
      item != null &&
      item !== "" &&
      !(Array.isArray(item) && !item.length),
  );
  return (
    <dl>
      {fields.map(([key, item]) => (
        <div key={key}>
          <dt>{labels[key] ?? key}</dt>
          <dd>{display(item)}</dd>
        </div>
      ))}
    </dl>
  );
}

const sourceLimits: Record<string, string> = {
  machine_transcript: "机器转写，需核对录音",
  visual_input_only: "画面采样",
  low_ocr_confidence: "文字识别置信度较低",
  page_ocr: "扫描页文字识别",
  unverified_locator_override: "原引文标记超出片段，已展示原始片段位置",
};
const checks: Record<string, string> = {
  unverified: "待核实",
  user_asserted: "用户确认",
  corroborated: "已交叉印证",
};

export function RevisionDetails({
  projectId,
  revision,
}: {
  projectId: string;
  revision: ResearchRevisionRead;
}) {
  const {
    time_review: privateReview,
    identity_review: identity,
    event_stage_review: stageReview,
    ...content
  } = revision.body;
  const review =
    typeof privateReview === "object" && privateReview !== null
      ? (privateReview as { stage?: string; choice?: string; year?: string })
      : null;
  const decision =
    identity && typeof identity === "object" && "decision" in identity ? identity.decision : null;
  const separation =
    stageReview && typeof stageReview === "object" && "decision" in stageReview
      ? stageReview.decision
      : null;
  const phase = { first_build: "初建", rebuild: "复建", other: "其他明确事件" }[
    review?.stage as "first_build" | "rebuild" | "other"
  ];
  return (
    <>
      <p>{checks[revision.verification] ?? revision.verification}</p>
      <p>
        {revision.origin === "model"
          ? "机器提取，未替代人工判断。"
          : "研究正文与下方原文引文分列。"}
      </p>
      {review && (
        <p>
          {phase} ·{" "}
          {review.choice === "unknown" ? "人工判断：年份未知" : `人工选择：${review.year} 年`}
        </p>
      )}
      {decision === "different" && <p>人工对照：不同身份，两个条目分别保留。</p>}
      {decision === "unknown" && <p>人工对照：身份待确认，不合并条目。</p>}
      <ContentFields value={content} />
      {separation === "different" || separation === "unknown" ? (
        <section aria-label="事件阶段对照记录">
          <p>
            {separation === "different" ? "人工对照：不同事件阶段。" : "人工对照：事件阶段待确认。"}
          </p>
          <p>两条说法分别保留，不替换既有年代判断。</p>
          <CitationList
            projectId={projectId}
            label="阶段对照依据"
            citations={revision.citations.filter(({ claim_key }) => claim_key === "event_stage")}
          />
        </section>
      ) : null}
      <CitationList
        projectId={projectId}
        label="引用来源"
        citations={revision.citations.filter(({ claim_key }) => claim_key !== "event_stage")}
      />
    </>
  );
}

function CitationList({
  projectId,
  label,
  citations,
}: {
  projectId: string;
  label: string;
  citations: ResearchRevisionRead["citations"];
}) {
  if (!citations.length) return <p>此版本未附引文。</p>;
  return (
    <ul aria-label={label}>
      {citations.map((citation) => {
        const locator = { ...citation.locator, ...citation.locator_override };
        const { start_ms: start, end_ms: end } = locator;
        const timeSlice =
          citation.source_available &&
          citation.extraction_method === "transcript" &&
          citation.extraction_schema_version === 2 &&
          /\.(?:wav|mp3|ogg|mp4)$/iu.test(citation.filename) &&
          locator.kind === "time_range" &&
          typeof start === "number" &&
          typeof end === "number" &&
          Number.isSafeInteger(start) &&
          Number.isSafeInteger(end) &&
          start >= 0 &&
          end > start
            ? `#t=${start / 1000},${end / 1000}`
            : null;
        return (
          <li key={citation.id}>
            <q>
              {!citation.source_available ? "原文已不可用" : citation.quoted_text || "引用整段"}
            </q>
            <span>
              {" "}
              · {citation.extraction_method}
              {citation.claim_key === "identity" ? " · 同名对照依据" : ""}
              {citation.source_available ? "" : " · 来源已不可用"}
            </span>
            <p>
              {citation.filename} · 文件版本 {citation.file_version} ·{" "}
              {locatorText(locator, citation.extraction_schema_version)}
            </p>
            {citation.source_available && (
              <div className="df-resource-actions">
                {timeSlice && (
                  <a
                    href={sourceOriginalUrl(projectId, citation.file_revision_id, true) + timeSlice}
                    target="_blank"
                    rel="noopener"
                  >
                    播放引用时段
                  </a>
                )}
                <a download href={sourceOriginalUrl(projectId, citation.file_revision_id)}>
                  下载引用版本的原件
                </a>
              </div>
            )}
            {citation.limitations?.length ? (
              <p>{citation.limitations.map((code) => sourceLimits[code] ?? code).join("、")}</p>
            ) : null}
          </li>
        );
      })}
    </ul>
  );
}
