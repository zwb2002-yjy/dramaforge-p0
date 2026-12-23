import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Button, Col, Field, Fieldset, Row, Textarea } from "../../components/ui";
import { readDirectorAgentThread } from "../director/api";
import { CitationLinks, type LibraryCitation } from "../knowledge/SourceExcerptDrawer";
import type { StoryDirectionOption } from "./api";
import { DirectionExpressionFields } from "./DirectionExpressionFields";

import {
  comparable,
  directionRejections,
  emptyDirection,
  invalidExpressionPoints,
} from "./storyDirectionOptions";

export function DirectionDiscussionSource({
  projectId,
  threadId,
  messageId,
}: {
  projectId: string;
  threadId: string;
  messageId: string;
}) {
  const [opened, setOpened] = useState(false);
  const [pageOffset, setPageOffset] = useState<number>();
  const page = useQuery({
    queryKey: ["direction-comparison-source", projectId, threadId, pageOffset ?? "recent"],
    queryFn: ({ signal }) => readDirectorAgentThread(projectId, threadId, pageOffset, signal),
    enabled: opened,
    retry: false,
  });
  const origin = page.data?.messages.find((m) => m.id === messageId && m.role === "assistant");
  return (
    <>
      <Button tone="ghost" aria-expanded={opened} onClick={() => setOpened(!opened)}>
        查看原讨论与依据
      </Button>
      {opened && (
        <section aria-label="方向来源">
          {page.isLoading && <p role="status">正在读取讨论…</p>}
          {page.isError && <Button onClick={() => void page.refetch()}>重新读取原讨论</Button>}
          {origin && (
            <>
              <p>{origin.content}</p>
              {origin.citations?.length ? (
                <CitationLinks citations={origin.citations} projectId={projectId} />
              ) : (
                <p>原讨论没有可定位的段落引文；不能据此确认史实。</p>
              )}
              {origin.research_ref && <p>研究版本 · {origin.research_ref.revision_id}</p>}
              {origin.knowledge_ref && <p>知识版本 · {origin.knowledge_ref.revision_id}</p>}
            </>
          )}
          {page.data &&
            !origin &&
            (page.data.has_previous ? (
              <Button
                onClick={() => setPageOffset(Math.max(0, page.data.offset - page.data.limit))}
              >
                查阅更早的讨论
              </Button>
            ) : (
              <p role="status">当前可读的讨论中未找到原回复。</p>
            ))}
        </section>
      )}
    </>
  );
}

type Props = {
  options: StoryDirectionOption[];
  sourceCitations: LibraryCitation[];
  selected: number | null;
  rejectionDrafts: Record<number, string>;
  onRejection: (index: number, value: string | null) => void;
  onChange: (options: StoryDirectionOption[]) => void;
  onPick: (index: number) => void;
};

export function StoryDirectionComparison({
  options,
  sourceCitations,
  selected,
  rejectionDrafts,
  onRejection,
  onChange,
  onPick,
}: Props) {
  const rejections = directionRejections(rejectionDrafts);
  const invalidRejection = rejections.some(
    ({ forbidden_phrases }) =>
      !forbidden_phrases.length ||
      forbidden_phrases.length > 8 ||
      forbidden_phrases.some((phrase) => phrase.length > 120),
  );
  const invalidExpressions = options.some(({ expression_points }) =>
    invalidExpressionPoints(expression_points),
  );
  const fields = [
    ["direction", "故事方向", 2000],
    ["reason", "叙事理由", 1000],
    ["cultural_basis", "文化依据或待核实之处", 1000],
  ] as const;
  return (
    <section aria-label="故事方向比较">
      <Row gutter={["var(--df-space-4)", "var(--df-space-4)"]}>
        {options.map((option, index) => (
          <Col xs={24} md={12} key={index}>
            <Fieldset>
              <legend>
                方向 {index + 1}
                {selected === index ? "（已选）" : ""}
                {rejectionDrafts[index] !== undefined ? "（明确否决）" : ""}
              </legend>
              {fields.map(([key, label, limit]) => (
                <Field key={key}>
                  <span>{label}</span>
                  <Textarea
                    aria-label={`方向 ${index + 1} · ${label}`}
                    rows={2}
                    maxLength={limit}
                    value={option[key]}
                    onChange={(event) =>
                      onChange(
                        options.map((item, i) =>
                          i === index ? { ...item, [key]: event.target.value } : item,
                        ),
                      )
                    }
                  />
                </Field>
              ))}
              <DirectionExpressionFields
                index={index}
                points={option.expression_points ?? []}
                sourceCitations={sourceCitations}
                onChange={(points) =>
                  onChange(
                    options.map((item, i) =>
                      i === index
                        ? { ...item, expression_points: points.length ? points : null }
                        : item,
                    ),
                  )
                }
              />
              {rejectionDrafts[index] === undefined ? (
                <Button tone="ghost" onClick={() => onRejection(index, "")}>
                  明确否决方向 {index + 1}
                </Button>
              ) : (
                <>
                  <Field>
                    <span>不允许出现在剧本里的具体词句（每行一条）</span>
                    <Textarea
                      aria-label={`方向 ${index + 1} · 禁用词句`}
                      rows={2}
                      maxLength={968}
                      value={rejectionDrafts[index]}
                      onChange={(event) => onRejection(index, event.target.value)}
                    />
                  </Field>
                  <Button tone="ghost" onClick={() => onRejection(index, null)}>
                    取消否决方向 {index + 1}
                  </Button>
                </>
              )}
              <Button
                disabled={
                  !comparable(options) ||
                  invalidRejection ||
                  invalidExpressions ||
                  rejectionDrafts[index] !== undefined
                }
                onClick={() => onPick(index)}
              >
                选方向 {index + 1} 为草稿
              </Button>
            </Fieldset>
          </Col>
        ))}
      </Row>
      {invalidExpressions && (
        <p>请填写不重复的完整短句，不要手动加标记；有据表达需选择原文片段。</p>
      )}
      {invalidRejection && <p>每个明确否决的方向需填写 1 至 8 条具体词句，每条不超过 120 字。</p>}
      {options.length < 4 && (
        <Button tone="ghost" onClick={() => onChange([...options, emptyDirection()])}>
          增加比较方向
        </Button>
      )}
      {options.length > 2 && (
        <Button tone="ghost" onClick={() => onChange(options.slice(0, -1))}>
          移除最后一个方向
        </Button>
      )}
    </section>
  );
}
