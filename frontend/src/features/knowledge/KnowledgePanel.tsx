/** Independent cultural knowledge: owner-scoped drafts, publication and withdrawal. */

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useRef, useState } from "react";
import {
  Archive,
  BookOpen,
  CalendarDays,
  ChevronRight,
  FileText,
  Library,
  ListTree,
  MapPin,
  NotebookPen,
  Pencil,
  Plus,
  Search,
  ScrollText,
  UsersRound,
} from "lucide-react";
import { ContentFields } from "../research/ResearchContent";
import "./knowledge-desk.css";

import {
  Alert,
  Disclosure,
  Button,
  Field,
  Input,
  PageHeader,
  Select,
  Textarea,
} from "../../components/ui";
import { getSelectedWorkspaceId } from "../../lib/navigationPreferences";
import { queryKeys } from "../../lib/queryKeys";
import {
  RESEARCH_KINDS,
  knowledgeUses,
  createKnowledgeEntry,
  listKnowledgeEntries,
  listKnowledgeRevisions,
  readKnowledgeEntry,
  withdrawKnowledgeEntry,
  type KnowledgeEntryRead,
  type ResearchKind,
} from "../research/api";

import { bodyFromText, correctedBody, bodyText } from "../research/body";

import { KnowledgePublicationDialog, type PublicationSnapshot } from "./KnowledgePublicationDialog";

function requestKey(prefix: string): string {
  return `${prefix}-${crypto.randomUUID()}`;
}

const STATUS_LABELS: Record<string, string> = {
  published: "已发布",
  draft: "草稿",
  withdrawn: "已撤回",
};

const STATUS_ICONS: Record<string, typeof BookOpen> = {
  published: BookOpen,
  draft: NotebookPen,
  withdrawn: Archive,
};
const KIND_ICONS: Record<ResearchKind, typeof BookOpen> = {
  summary: FileText,
  person: UsersRound,
  place: MapPin,
  event: CalendarDays,
  timeline: ListTree,
  cultural_clue: ScrollText,
};
const OPERATION_LABELS: Record<string, string> = {
  publish: "发布",
  save_draft: "保存草稿",
  withdraw: "撤回",
};

export function KnowledgePanel() {
  const reader = useRef<HTMLElement>(null);
  const [composing, setComposing] = useState(false);
  const queryClient = useQueryClient();
  const [status, setStatus] = useState("published");
  const [kind, setKind] = useState<ResearchKind | "">("");
  const [search, setSearch] = useState("");
  const [query, setQuery] = useState("");
  const [offset, setOffset] = useState(0);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [draftKind, setDraftKind] = useState<ResearchKind>("summary");
  const [draftTitle, setDraftTitle] = useState("");
  const [draftText, setDraftText] = useState("");
  const [snapshot, setSnapshot] = useState<PublicationSnapshot | null>(null);
  const [revisionEdit, setRevisionEdit] = useState<{ id: string; text: string } | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const entries = useQuery({
    queryKey: [...queryKeys.knowledge.entries(status, kind, query), offset],
    queryFn: () =>
      listKnowledgeEntries({ status, kind: kind || undefined, q: query, offset, limit: 20 }),
    retry: false,
  });
  const selected: KnowledgeEntryRead | undefined =
    entries.data?.items.find((item) => item.id === selectedId) ?? entries.data?.items[0];
  const revisions = useQuery({
    queryKey: queryKeys.knowledge.revisions(selected?.id),
    queryFn: () => listKnowledgeRevisions(selected!.id),
    enabled: Boolean(selected?.id),
    retry: false,
  });
  const entry = useQuery({
    queryKey: queryKeys.knowledge.entry(selected?.id),
    queryFn: () => readKnowledgeEntry(selected!.id),
    enabled: Boolean(selected?.id),
    retry: false,
  });

  const refresh = () => {
    void queryClient.invalidateQueries({ queryKey: queryKeys.knowledge.root() });
  };
  const workspaceId = getSelectedWorkspaceId();

  const current = revisions.data?.items.find((r) => r.id === selected?.current_revision_id);
  const edits = current && revisionEdit?.id === current.id ? revisionEdit.text : undefined;
  const create = useMutation({
    mutationFn: () => {
      if (!workspaceId) throw new Error("请先选择工作区");
      return createKnowledgeEntry({
        requestKey: requestKey("knowledge"),
        workspaceId,
        kind: draftKind,
        operation: "save_draft",
        title: draftTitle.trim(),
        body: bodyFromText(draftKind, draftText.trim()),
        allowedUses: ["research"],
      });
    },
    onSuccess: (created) => {
      setError(null);
      setNotice("已保存知识条目。");
      setComposing(false);
      setDraftTitle("");
      setDraftText("");
      setStatus("draft");
      setOffset(0);
      setQuery("");
      setSearch("");
      setKind("");
      setSelectedId(created.entry_id);
      refresh();
    },
    onError: (caught) => setError(caught instanceof Error ? caught.message : "保存失败"),
  });

  function previewNew() {
    if (!workspaceId) {
      setError("请先选择工作区");
      return;
    }
    setSnapshot({
      workspaceId,
      kind: draftKind,
      title: draftTitle.trim(),
      body: bodyFromText(draftKind, draftText.trim()),
      allowedUses: ["research"],
    });
  }

  function previewRevision() {
    if (
      !workspaceId ||
      !selected ||
      !current ||
      !entry.data ||
      entry.data.current_revision_id !== current.id
    ) {
      setError("请重新选择工作区和知识版本");
      return;
    }
    const kind = selected.kind as ResearchKind;
    setSnapshot({
      workspaceId,
      kind,
      title: current.title,
      body:
        edits === undefined || edits === bodyText(current.body)
          ? current.body
          : correctedBody(kind, current.body, edits.trim()),
      allowedUses: current.allowed_uses,
      publicSourceNotes: current.public_source_notes,
      entry: { id: selected.id, version: entry.data.version },
      sourceLabel: `基于知识版本 ${current.number}`,
    });
  }

  const withdraw = useMutation({
    mutationFn: () => {
      if (!selected) throw new Error("未选择知识条目");
      return withdrawKnowledgeEntry(selected.id, {
        requestKey: requestKey("knowledge-withdraw"),
        expectedVersion: selected.version,
      });
    },
    onSuccess: () => {
      setError(null);
      setNotice("已撤回；已有引用保留但标记撤回。");
      refresh();
    },
    onError: (caught) => setError(caught instanceof Error ? caught.message : "撤回失败"),
  });

  const kindLabel = (value: string) =>
    RESEARCH_KINDS.find((item) => item.value === value)?.label ?? value;
  const openReader = (newEntry: boolean) => {
    setComposing(newEntry);
    if (window.matchMedia?.("(max-width: 720px)").matches) {
      requestAnimationFrame(() => reader.current?.scrollIntoView({ block: "start" }));
    }
  };
  const pagination = entries.data && (offset > 0 || entries.data.next_offset != null);

  return (
    <section className="df-knowledge-desk" aria-label="文化知识库">
      <aside className="knowledge-shelf" aria-label="知识库导航">
        <PageHeader title="文化知识库" />
        <Button tone="primary" block onClick={() => openReader(true)}>
          <Plus size={16} aria-hidden="true" />
          新建知识条目
        </Button>
        <nav className="knowledge-scopes" aria-label="知识状态">
          {Object.entries(STATUS_LABELS).map(([value, label]) => {
            const Icon = STATUS_ICONS[value];
            return (
              <Button
                key={value}
                tone="ghost"
                aria-pressed={value === status}
                onClick={() => {
                  setOffset(0);
                  setStatus(value);
                  setComposing(false);
                }}
              >
                <Icon size={17} />
                {label}
              </Button>
            );
          })}
        </nav>
        <nav className="knowledge-kinds" aria-label="知识类别">
          <h2>分类浏览</h2>
          <div>
            <Button
              tone="ghost"
              aria-pressed={kind === ""}
              onClick={() => {
                setKind("");
                setOffset(0);
                setComposing(false);
              }}
            >
              <Library size={16} />
              全部类别
            </Button>
            {RESEARCH_KINDS.map((item) => {
              const Icon = KIND_ICONS[item.value];
              return (
                <Button
                  key={item.value}
                  tone="ghost"
                  aria-pressed={kind === item.value}
                  onClick={() => {
                    setKind(item.value);
                    setOffset(0);
                    setComposing(false);
                  }}
                >
                  <Icon size={16} />
                  {item.label}
                </Button>
              );
            })}
          </div>
        </nav>
      </aside>
      <section className="knowledge-catalogue" aria-label="知识条目">
        <header className="knowledge-catalogue-heading">
          <h2>
            {STATUS_LABELS[status]}
            {kind ? kindLabel(kind) : "条目"}
          </h2>
          {entries.data && <span>{entries.data.total} 条</span>}
        </header>
        <form
          className="knowledge-search"
          onSubmit={(event) => {
            event.preventDefault();
            setOffset(0);
            setQuery(search.trim());
            setComposing(false);
          }}
        >
          <Input
            aria-label="知识关键词"
            placeholder="检索知识条目"
            maxLength={200}
            value={search}
            onChange={(event) => setSearch(event.target.value)}
          />
          <Button type="submit" aria-label="检索知识" title="检索知识">
            <Search size={17} aria-hidden="true" />
          </Button>
        </form>
        {entries.isLoading && <p role="status">正在读取知识条目…</p>}
        {entries.isError && <Alert type="error" description="知识条目读取失败。" />}
        <ul className="knowledge-records" aria-label="知识条目列表">
          {entries.data?.items.map((item) => {
            const Icon = KIND_ICONS[item.kind as ResearchKind] ?? FileText;
            return (
              <li key={item.id}>
                <Button
                  block
                  tone="ghost"
                  className="knowledge-record"
                  aria-pressed={!composing && selected?.id === item.id}
                  onClick={() => {
                    setSelectedId(item.id);
                    openReader(false);
                  }}
                >
                  <span className="knowledge-record-icon">
                    <Icon size={18} />
                  </span>
                  <span className="knowledge-record-text">
                    <strong>{item.title || "（无标题）"}</strong>
                    <small>
                      {kindLabel(item.kind)} ·{" "}
                      {STATUS_LABELS[item.publication_status] ?? item.publication_status}
                    </small>
                  </span>
                  <ChevronRight size={14} aria-hidden="true" />
                </Button>
              </li>
            );
          })}
        </ul>
        {entries.data?.items.length === 0 && (
          <p className="knowledge-no-results" role="status">
            {query ? "未找到匹配的知识" : "当前分类暂无条目"}
          </p>
        )}
        {pagination && (
          <nav className="knowledge-pager" aria-label="知识条目分页">
            <Button disabled={!offset} onClick={() => setOffset(Math.max(0, offset - 20))}>
              上一页
            </Button>
            <Button
              disabled={entries.data?.next_offset == null}
              onClick={() => setOffset(entries.data!.next_offset!)}
            >
              下一页
            </Button>
          </nav>
        )}
      </section>
      <section
        ref={reader}
        className="knowledge-reader"
        aria-label={composing ? "新建知识条目" : "知识详情"}
      >
        {notice && (
          <p role="status" className="knowledge-notice">
            {notice}
          </p>
        )}
        {error && <Alert type="error" description={error} />}
        {composing ? (
          <div className="knowledge-document">
            <header className="knowledge-document-heading">
              <h2>新建知识条目</h2>
            </header>
            <div className="knowledge-editor">
              <Field>
                <span>类别</span>
                <Select
                  id="knowledge-new-kind"
                  value={draftKind}
                  onChange={(value) => setDraftKind(value as ResearchKind)}
                  options={RESEARCH_KINDS}
                />
              </Field>
              <Field>
                <span>标题</span>
                <Input
                  id="knowledge-new-title"
                  maxLength={240}
                  value={draftTitle}
                  onChange={(event) => setDraftTitle(event.target.value)}
                />
              </Field>
              <Field>
                <span>内容</span>
                <Textarea
                  id="knowledge-new-text"
                  rows={7}
                  value={draftText}
                  onChange={(event) => setDraftText(event.target.value)}
                />
              </Field>
              <p className="knowledge-hint">
                草稿仅供本人编辑。发布时可以选择项目使用此条目的用途。
              </p>
              <div className="knowledge-actions">
                <Button
                  tone="primary"
                  disabled={!draftTitle.trim() || !draftText.trim() || create.isPending}
                  onClick={() => create.mutate()}
                >
                  保存草稿
                </Button>
                <Button
                  disabled={!draftTitle.trim() || !draftText.trim() || create.isPending}
                  onClick={previewNew}
                >
                  预览发布
                </Button>
                <Button
                  tone="ghost"
                  disabled={create.isPending}
                  onClick={() => setComposing(false)}
                >
                  返回条目
                </Button>
              </div>
            </div>
          </div>
        ) : selected ? (
          <article className="knowledge-document">
            <header className="knowledge-document-heading">
              <div className="knowledge-byline">
                <BookOpen size={16} />
                {kindLabel(selected.kind)}
                <span>
                  {STATUS_LABELS[selected.publication_status] ?? selected.publication_status}
                </span>
                {current && <span>版本 {current.number}</span>}
              </div>
              <h2>{selected.title || "（无标题）"}</h2>
            </header>
            {(selected.shared_content_state === "filtered" ||
              selected.shared_content_state === "unavailable") && (
              <Alert type="warning" description="此版本仅展示通过共享校验的内容，项目引用受限。" />
            )}
            {entry.isError || revisions.isError ? (
              <Alert type="error" description="知识详情读取失败，请重新打开条目。" />
            ) : null}
            {entry.isLoading || revisions.isLoading ? <p role="status">正在读取知识详情…</p> : null}
            {current &&
            entry.data?.current_revision_id === current.id &&
            current.shared_content_state !== "unavailable" ? (
              <>
                <section className="knowledge-body" aria-label="条目正文">
                  <ContentFields value={current.body} />
                </section>
                {current.public_source_notes?.length ? (
                  <section className="knowledge-notes" aria-label="公开来源注记">
                    <h3>公开来源注记</h3>
                    {current.public_source_notes.map((note, index) => (
                      <ContentFields key={index} value={note} />
                    ))}
                  </section>
                ) : null}
              </>
            ) : (
              selected.summary && <p className="knowledge-hint">{selected.summary}</p>
            )}
            <section className="knowledge-permissions" aria-label="允许用途">
              <h3>允许用途</h3>
              <p>{selected.allowed_uses.map((id) => knowledgeUses[id] ?? id).join("、") || "无"}</p>
            </section>
            <Disclosure title="历史版本" compact lazy>
              <ul className="knowledge-versions" aria-label="知识历史版本">
                {revisions.data?.items.map((revision) => (
                  <li key={revision.id}>
                    <strong>版本 {revision.number}</strong>
                    <span>
                      {OPERATION_LABELS[revision.operation] ?? revision.operation} ·{" "}
                      {STATUS_LABELS[revision.publication_status] ?? revision.publication_status} ·{" "}
                      {revision.title}
                    </span>
                    {revision.shared_content_state === "filtered" && " · 部分内容已隐藏"}
                    {revision.shared_content_state === "unavailable" && " · 内容待核对"}
                  </li>
                ))}
              </ul>
            </Disclosure>
            {current &&
              entry.data?.current_revision_id === current.id &&
              current.shared_content_state !== "unavailable" && (
                <section className="knowledge-editor" aria-label="编辑知识版本">
                  {edits !== undefined ? (
                    <>
                      <Field>
                        <span>新版本内容</span>
                        <Textarea
                          id="knowledge-publish-text"
                          rows={5}
                          value={edits}
                          onChange={(event) =>
                            setRevisionEdit({ id: current.id, text: event.target.value })
                          }
                        />
                      </Field>
                      <div className="knowledge-actions">
                        <Button tone="primary" disabled={!edits.trim()} onClick={previewRevision}>
                          预览发布新版本
                        </Button>
                        <Button tone="ghost" onClick={() => setRevisionEdit(null)}>
                          取消修改
                        </Button>
                      </div>
                    </>
                  ) : (
                    <Button
                      onClick={() =>
                        setRevisionEdit({ id: current.id, text: bodyText(current.body) })
                      }
                    >
                      <Pencil size={15} aria-hidden="true" />
                      编辑新版本
                    </Button>
                  )}
                </section>
              )}
            {entry.data?.publication_status === "published" && (
              <Button tone="ghost" disabled={withdraw.isPending} onClick={() => withdraw.mutate()}>
                撤回该知识
              </Button>
            )}
          </article>
        ) : entries.isPending || entries.isError ? (
          <div className="knowledge-blank">
            <BookOpen size={36} strokeWidth={1.25} aria-hidden="true" />
            <h2>知识详情</h2>
            {entries.isPending ? (
              <p role="status">正在读取目录…</p>
            ) : (
              <Button onClick={() => void entries.refetch()}>重新读取条目</Button>
            )}
          </div>
        ) : (
          <div className="knowledge-blank">
            <BookOpen size={36} strokeWidth={1.25} aria-hidden="true" />
            <h2>
              {query || kind || status !== "published" ? "选择知识条目" : "还没有已发布的知识"}
            </h2>
            <p>
              {query || kind || status !== "published"
                ? "修改左侧筛选，或创建新的知识条目。"
                : "可从项目研究中发布已核对的内容，也可以先写一份草稿。"}
            </p>
            <Button onClick={() => openReader(true)}>
              <Plus size={15} aria-hidden="true" />
              创建知识草稿
            </Button>
          </div>
        )}
      </section>
      {snapshot && (
        <KnowledgePublicationDialog
          snapshot={snapshot}
          onClose={() => setSnapshot(null)}
          onPublished={(id) => {
            if (!snapshot.entry) {
              setDraftText("");
              setDraftTitle("");
            }
            setSnapshot(null);
            setRevisionEdit(null);
            setSelectedId(id);
            setStatus("published");
            setOffset(0);
            setQuery("");
            setSearch("");
            setKind("");
            setNotice("知识已发布。");
            setComposing(false);
            setError(null);
          }}
        />
      )}
    </section>
  );
}
