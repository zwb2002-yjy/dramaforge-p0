import { useState } from "react";
import { useMutation, useQuery } from "@tanstack/react-query";
import { Alert, Button, Card, Field, SectionHeader, Select, Textarea } from "../../components/ui";
import { queryKeys } from "../../lib/queryKeys";
import { fetchProjectFile, listAllProjectFiles, listFragments } from "../project-files/api";
import { locatorText } from "../project-files/locatorText";
import { createResearchResult, RESEARCH_KINDS, type ResearchKind } from "./api";
import { bodyFromText } from "./body";
import { ResearchSourcePicker } from "./ResearchSourcePicker";
import {
  citeableText,
  currentTextSources,
  describeFile,
  MAX_DRAFT_SOURCES,
  requestKey,
  sourceChoiceIsCurrent,
  type DraftResearchSource,
  type ResearchSourceLink,
} from "./researchDraftSources";

const EXCERPT_LENGTH = 2_000;

export function ResearchDraftCard({
  projectId,
  source,
  onSaved,
  onError,
}: {
  projectId: string;
  source?: ResearchSourceLink;
  onSaved: (resultId: string) => void;
  onError: (error: string) => void;
}) {
  const [kind, setKind] = useState<ResearchKind>("summary");
  const [draft, setDraft] = useState("");
  const [chosen, setChosen] = useState<DraftResearchSource[]>([]);
  const [ignoredFragment, setIgnoredFragment] = useState<string>();

  const files = useQuery({
    queryKey: queryKeys.source.files(projectId),
    queryFn: () => listAllProjectFiles(projectId),
    retry: false,
  });
  const parsed = currentTextSources(files.data ?? [], projectId);
  const linkedFragment = source?.fragment !== ignoredFragment ? source?.fragment : undefined;
  const citationPage = useQuery({
    queryKey: queryKeys.source.fragments(projectId, source?.extraction, source?.offset ?? 0, ""),
    queryFn: () =>
      listFragments(projectId, source!.extraction!, { limit: 200, offset: source?.offset ?? 0 }),
    enabled: Boolean(linkedFragment && source?.extraction),
    retry: false,
  });
  const linked = linkedFragment
    ? citationPage.data?.items.find(
        (fragment) =>
          fragment.id === linkedFragment &&
          fragment.file_revision_id === source?.revision &&
          fragment.extraction_id === source?.extraction &&
          citeableText(fragment),
      )
    : undefined;
  const linkedFile = linked
    ? parsed.find(
        (file) =>
          file.revision_id === linked.file_revision_id &&
          file.current_extraction_id === linked.extraction_id,
      )
    : undefined;
  const selected =
    linked && linkedFile && !chosen.some(({ fragment }) => fragment.id === linked.id)
      ? [{ file: linkedFile, fragment: linked }, ...chosen]
      : chosen;
  const stale = selected.some((item) => !sourceChoiceIsCurrent(item, parsed));
  const blocked =
    Boolean(linkedFragment && (!linked || !linkedFile)) ||
    stale ||
    selected.length > MAX_DRAFT_SOURCES;

  function toggle(choice: DraftResearchSource) {
    if (choice.fragment.id === linkedFragment && linkedFile) {
      setIgnoredFragment(linkedFragment);
      setChosen((prior) => prior.filter((entry) => entry.fragment.id !== linkedFragment));
      return;
    }
    setChosen((prior) =>
      prior.some(({ fragment }) => fragment.id === choice.fragment.id)
        ? prior.filter(({ fragment }) => fragment.id !== choice.fragment.id)
        : selected.length < MAX_DRAFT_SOURCES
          ? [...prior, choice]
          : prior,
    );
  }

  const create = useMutation({
    mutationFn: async () => {
      if (!draft.trim() || blocked) throw new Error("请填写研究内容并核对所选原文。");
      if (selected.length) {
        const fileIds = [...new Set(selected.map(({ file }) => file.id))];
        let fresh;
        try {
          fresh = await Promise.all(fileIds.map((fileId) => fetchProjectFile(projectId, fileId)));
        } catch {
          throw new Error("有资料的原件或解析版本已变化。原稿已保留，请移除旧引文后重新选择。");
        }
        const live = currentTextSources(fresh, projectId);
        if (selected.some((item) => !sourceChoiceIsCurrent(item, live))) {
          throw new Error("有资料的原件或解析版本已变化。原稿已保留，请移除旧引文后重新选择。");
        }
      }
      return createResearchResult(projectId, {
        requestKey: requestKey("research"),
        kind,
        body: bodyFromText(kind, draft.trim()),
        verification: "unverified",
        citations: selected.map(({ fragment }) => ({
          source_fragment_id: fragment.id,
          file_revision_id: fragment.file_revision_id,
          claim_key: "root",
          quoted_text: fragment.text_content.slice(0, EXCERPT_LENGTH),
        })),
      });
    },
    onSuccess: (created) => {
      setDraft("");
      setChosen([]);
      setIgnoredFragment(source?.fragment);
      onSaved(created.result_id);
    },
    onError: (caught) => onError(caught instanceof Error ? caught.message : "保存失败"),
  });

  return (
    <Card aria-label="新建研究条目">
      <SectionHeader title="新建研究条目" />
      <Field>
        <span>类别</span>
        <Select
          id="research-new-kind"
          value={kind}
          disabled={create.isPending}
          onChange={(value) => setKind(value as ResearchKind)}
          options={RESEARCH_KINDS.map((item) => ({ value: item.value, label: item.label }))}
        />
      </Field>
      <Field>
        <span>内容</span>
        <Textarea
          id="research-new-text"
          value={draft}
          readOnly={create.isPending}
          onChange={(event) => setDraft(event.target.value)}
          rows={3}
        />
      </Field>
      {linkedFragment && (!linked || !linkedFile) && (
        <>
          <p role="status">
            {citationPage.isLoading || files.isLoading
              ? "正在读取引用来源…"
              : "资料页所选原文已不可用或版本有变。"}
          </p>
          <Button
            tone="ghost"
            disabled={create.isPending}
            onClick={() => setIgnoredFragment(linkedFragment)}
          >
            不使用资料页选中的原文
          </Button>
        </>
      )}
      {stale && (
        <Alert type="warning" description="有旧引文需要移除并重新选择。您的研究内容仍然保留。" />
      )}
      <ResearchSourcePicker
        projectId={projectId}
        files={parsed}
        selected={selected}
        inactive={create.isPending}
        onToggle={toggle}
      />
      {selected.length > 0 && (
        <>
          <p>
            已选 {new Set(selected.map(({ file }) => file.id)).size} 份资料，{selected.length}{" "}
            条引文。 同名资料以原件版本和资料标记区分。
          </p>
          <ul aria-label="待保存的引文">
            {selected.map((choice, index) => {
              const { file, fragment } = choice;
              const current = sourceChoiceIsCurrent(choice, parsed);
              return (
                <li key={fragment.id}>
                  <p>
                    {describeFile(
                      file,
                      selected.map((item) => item.file),
                    )}{" "}
                    · {locatorText(fragment.locator, fragment.extraction_schema_version)}
                  </p>
                  {current ? (
                    <>
                      <blockquote aria-label="待引用原文">
                        {fragment.text_content.slice(0, EXCERPT_LENGTH)}
                        {fragment.text_content.length > EXCERPT_LENGTH && "（仅保存开头 2000 字）"}
                      </blockquote>
                      {fragment.limitations?.includes("low_ocr_confidence") && (
                        <p>扫描文字识别置信度较低，请核对原件。</p>
                      )}
                      {fragment.limitations?.includes("machine_transcript") && (
                        <p>这是机器转写，请对照录音核实。</p>
                      )}
                    </>
                  ) : (
                    <p>此引文选中的版本已不可用。</p>
                  )}
                  <Button tone="ghost" disabled={create.isPending} onClick={() => toggle(choice)}>
                    移除第 {index + 1} 条引文
                  </Button>
                </li>
              );
            })}
          </ul>
        </>
      )}
      <Button
        disabled={create.isPending || !draft.trim() || blocked}
        onClick={() => create.mutate()}
      >
        保存研究条目
      </Button>
    </Card>
  );
}
