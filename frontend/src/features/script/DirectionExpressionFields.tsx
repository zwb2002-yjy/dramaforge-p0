import { Button, Disclosure, Field, Select, Textarea } from "../../components/ui";
import type { components } from "../../shared/api/generated";
import type { LibraryCitation } from "../knowledge/SourceExcerptDrawer";

type ExpressionPoint = components["schemas"]["StoryExpressionPoint"];

function citationKey(citation: { chunk_id?: string | null; content_hash?: string | null }) {
  return `${citation.chunk_id}:${citation.content_hash}`;
}

export function DirectionExpressionFields({
  index,
  points,
  sourceCitations,
  onChange,
}: {
  index: number;
  points: ExpressionPoint[];
  sourceCitations: LibraryCitation[];
  onChange: (points: ExpressionPoint[]) => void;
}) {
  const citations = [
    ...new Map(
      sourceCitations
        .filter(({ kind }) => ["knowledge", "research", "project_file"].includes(kind))
        .map((item) => [citationKey(item), item]),
    ).values(),
  ];
  const update = (index: number, point: ExpressionPoint) =>
    onChange(points.map((prior, i) => (i === index ? point : prior)));
  const choices = [
    { value: "uncertain", label: "待核实：不能作为史实" },
    { value: "artistic", label: "艺术创作：不是史实" },
    ...citations.map((citation) => ({
      value: citationKey(citation),
      label: `我确认参考：《${citation.title}》${citation.locator}`,
    })),
  ];
  return (
    <Disclosure title="逐点标注出处或创作">
      <p>填写希望在剧本里原样出现的精确短句。待核和创作会在正文中明确标记。</p>
      {points.map((point, i) => {
        const label = `方向 ${index + 1} · 表达点 ${i + 1}`;
        const value = point.citation ? citationKey(point.citation) : point.kind;
        const options = choices.some((choice) => choice.value === value)
          ? choices
          : [...choices, { value, label: "原来固定的资料片段" }];
        return (
          <div key={i}>
            <Field>
              <span>剧本里原样出现的短句</span>
              <Textarea
                aria-label={label}
                rows={1}
                maxLength={240}
                value={point.phrase}
                onChange={(event) => update(i, { ...point, phrase: event.target.value })}
              />
            </Field>
            <Field>
              <span>这句话有什么依据？</span>
              <Select
                aria-label={`${label} · 依据`}
                options={options}
                value={value}
                onChange={(selection) => {
                  if (selection === "uncertain" || selection === "artistic") {
                    update(i, { phrase: point.phrase, kind: selection });
                    return;
                  }
                  const source = citations.find((citation) => citationKey(citation) === selection);
                  if (!source) return;
                  update(i, {
                    phrase: point.phrase,
                    kind: "cited",
                    citation: {
                      kind: "library",
                      source_kind: source.kind,
                      scope: source.scope,
                      doc_id: source.doc_id,
                      revision_id: source.revision_id,
                      chunk_id: source.chunk_id,
                      content_hash: source.content_hash,
                    },
                  });
                }}
              />
            </Field>
            <Button tone="ghost" onClick={() => onChange(points.filter((_, j) => j !== i))}>
              移除表达点 {i + 1}
            </Button>
          </div>
        );
      })}
      {!citations.length && <p>原讨论没有可选的固定引文。可先标为待核实或艺术创作。</p>}
      {points.length < 8 && (
        <Button
          tone="ghost"
          onClick={() => onChange([...points, { phrase: "", kind: "uncertain" }])}
        >
          增加表达点
        </Button>
      )}
    </Disclosure>
  );
}
