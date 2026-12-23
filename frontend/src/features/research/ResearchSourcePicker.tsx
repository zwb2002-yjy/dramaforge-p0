import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Button, Disclosure, Field, Select } from "../../components/ui";
import { queryKeys } from "../../lib/queryKeys";
import { listFragments, type ProjectFileRead } from "../project-files/api";
import { locatorText } from "../project-files/locatorText";

import {
  citeableText,
  describeFile,
  MAX_DRAFT_SOURCES,
  type DraftResearchSource,
} from "./researchDraftSources";

const PAGE_SIZE = 8;

export function ResearchSourcePicker({
  projectId,
  files,
  selected,
  inactive,
  onToggle,
}: {
  projectId: string;
  files: ProjectFileRead[];
  selected: DraftResearchSource[];
  inactive: boolean;
  onToggle: (source: DraftResearchSource) => void;
}) {
  const [open, setOpen] = useState(false);
  const [fileRevision, setFileRevision] = useState("");
  const [offset, setOffset] = useState(0);
  const file = files.find((item) => item.revision_id === fileRevision);
  const extraction = file?.current_extraction_id ?? undefined;
  const fragments = useQuery({
    queryKey: [
      ...queryKeys.source.fragments(projectId, extraction, offset, ""),
      "research-draft",
      PAGE_SIZE,
    ],
    queryFn: () => listFragments(projectId, extraction!, { limit: PAGE_SIZE, offset }),
    enabled: open && Boolean(extraction),
    retry: false,
  });
  const visible =
    fragments.data?.items.filter(
      (part) =>
        part.file_revision_id === file?.revision_id &&
        part.extraction_id === extraction &&
        citeableText(part),
    ) ?? [];
  return (
    <Disclosure title="从资料添加引文" open={open} onOpenChange={setOpen} compact lazy>
      <p>可从不同资料逐条选择；原文与您写的综合结论分开保存，不自动发送给模型。</p>
      {files.length ? (
        <Field>
          <span>选择已解析资料</span>
          <Select
            aria-label="选择引文资料"
            value={file?.revision_id ?? ""}
            disabled={inactive}
            options={[
              { value: "", label: "先选择一份资料" },
              ...files.map((entry) => ({
                value: entry.revision_id,
                label: describeFile(entry, files),
              })),
            ]}
            onChange={(value) => {
              setFileRevision(value);
              setOffset(0);
            }}
          />
        </Field>
      ) : (
        <p>当前没有可选的已解析资料。失败或未识别的文件可到资料页查看。</p>
      )}
      {file && (
        <section aria-label="可选择的原文片段">
          {fragments.isLoading && <p role="status">正在读取原文片段…</p>}
          {fragments.isError && (
            <Button disabled={inactive} onClick={() => void fragments.refetch()}>
              重新读取片段
            </Button>
          )}
          {fragments.isSuccess && !visible.length && (
            <p>这一页没有可引用的文字。扫描未识别、纯画面或静音不当作文字依据。</p>
          )}
          {visible.length > 0 && (
            <ul>
              {visible.map((fragment) => {
                const added = selected.some((entry) => entry.fragment.id === fragment.id);
                return (
                  <li key={fragment.id}>
                    <p>{locatorText(fragment.locator, fragment.extraction_schema_version)}</p>
                    <p>{fragment.text_content.slice(0, 120)}</p>
                    <Button
                      tone="ghost"
                      aria-pressed={added}
                      disabled={inactive || (!added && selected.length >= MAX_DRAFT_SOURCES)}
                      onClick={() => onToggle({ file, fragment })}
                    >
                      {added ? "取消选择" : "选用"}第 {fragment.ordinal + 1} 段
                    </Button>
                  </li>
                );
              })}
            </ul>
          )}
          {fragments.data && (offset > 0 || offset + PAGE_SIZE < fragments.data.total) && (
            <div className="df-resource-actions">
              <Button
                disabled={inactive || offset === 0}
                onClick={() => setOffset(offset - PAGE_SIZE)}
              >
                上一页
              </Button>
              <Button
                disabled={inactive || offset + PAGE_SIZE >= fragments.data.total}
                onClick={() => setOffset(offset + PAGE_SIZE)}
              >
                下一页
              </Button>
            </div>
          )}
        </section>
      )}
    </Disclosure>
  );
}
