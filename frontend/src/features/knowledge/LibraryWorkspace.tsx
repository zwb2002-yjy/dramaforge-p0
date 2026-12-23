import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { BookOpen, FileText, FolderOpen, Plus, Search, UploadCloud } from "lucide-react";
import { lazy, Suspense, useRef, useState, useSyncExternalStore } from "react";
import { ActionLink, Button, PageHeader } from "../../components/ui";
import { Drawer } from "../../components/ui/Drawer";
import { ApiError } from "../../lib/api";
import {
  getSelectedWorkspaceId,
  subscribeSelectedWorkspaceId,
} from "../../lib/navigationPreferences";
import type { ResearchSource } from "../project-files/ProjectFilesPanel";
import { LibraryEditor } from "./LibraryEditor";
import { KnowledgeRevisionActions } from "./KnowledgeRevisionActions";
import {
  changeCloudAccess,
  libraryChunks,
  listLibraryItems,
  locatorLabel,
  originalUrl,
  readCloudAccess,
  requestKey,
  searchLibrary,
  setLibraryPermission,
  uploadLibraryFile,
  type LibraryItem,
  type LibraryPermission,
  type LibraryScope,
} from "./libraryApi";
import { SourceExcerptDrawer, type LibraryCitation } from "./SourceExcerptDrawer";
import "./knowledge-desk.css";

const ResearchPanel = lazy(() =>
  import("../research/ResearchPanel").then((m) => ({ default: m.ResearchPanel })),
);
const FileDetails = lazy(() =>
  import("../project-files/ProjectFilesPanel").then((m) => ({ default: m.ProjectFilesPanel })),
);
const PublicAssetDetails = lazy(() =>
  import("../assets/PublicAssetLibrary").then((m) => ({ default: m.PublicAssetLibrary })),
);
const kindLabels = {
  knowledge: "机构文献",
  public_asset: "机构素材",
  project_file: "项目文件",
  research: "研究记录",
};
const uses = { ai_reference: "允许 AI 引用", internal_only: "仅内部存档" };
type UploadJob = { file: File; key: string; permission: LibraryPermission };

export function LibraryWorkspace({
  scope,
  projectId,
}: {
  scope: LibraryScope;
  projectId?: string;
}) {
  const workspaceId = useSyncExternalStore(subscribeSelectedWorkspaceId, getSelectedWorkspaceId);
  if (!workspaceId) return <p role="status">请先选择工作空间。</p>;
  return (
    <LibraryDesk
      key={[scope, workspaceId, projectId].join(":")}
      workspaceId={workspaceId}
      scope={scope}
      projectId={projectId}
    />
  );
}

function LibraryDesk({
  scope,
  workspaceId,
  projectId,
}: {
  scope: LibraryScope;
  workspaceId: string;
  projectId?: string;
}) {
  const client = useQueryClient();
  const input = useRef<HTMLInputElement>(null);
  const [search, setSearch] = useState("");
  const [term, setTerm] = useState("");
  const [category, setCategory] = useState("");
  const [offset, setOffset] = useState(0);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [editing, setEditing] = useState<LibraryItem | "new" | null>(null);
  const [detail, setDetail] = useState<
    | { kind: "research"; source: ResearchSource }
    | { kind: "file" | "media"; sourceId: string; title: string }
    | null
  >(null);
  const [citation, setCitation] = useState<LibraryCitation | null>(null);
  const [permission, setPermission] = useState<LibraryPermission>("ai_reference");
  const [remaining, setRemaining] = useState<UploadJob[]>([]);
  const [uploadOutcome, setUploadOutcome] = useState<{
    saved: number;
    oversized: { key: string; filename: string }[];
  }>({ saved: 0, oversized: [] });
  const [notice, setNotice] = useState("");
  const base = ["library", workspaceId, scope, projectId] as const;
  const list = useQuery({
    queryKey: [...base, "list", category, offset],
    queryFn: ({ signal }) => listLibraryItems(scope, projectId, category, offset, signal),
    refetchInterval: (q) =>
      q.state.data?.items.some((i) => ["pending", "queued", "processing"].includes(i.status))
        ? 2500
        : false,
  });
  const results = useQuery({
    queryKey: [...base, "search", category, term],
    queryFn: ({ signal }) => searchLibrary(term, scope, projectId, category, signal),
    enabled: Boolean(term),
    retry: false,
  });
  const items = list.data?.items ?? [];
  const selected = items.find((item) => item.source_id === selectedId) ?? items[0];
  const tags = [
    ...new Set([...(category ? [category] : []), ...items.flatMap((i) => i.tags ?? [])]),
  ].sort();
  const refresh = () => client.invalidateQueries({ queryKey: ["library", workspaceId] });
  const upload = useMutation({
    retry: false,
    mutationFn: async (jobs: UploadJob[]) => {
      let id: string | null = null;
      for (let i = 0; i < jobs.length; i++) {
        const job = jobs[i];
        setRemaining(jobs.slice(i));
        if (getSelectedWorkspaceId() !== workspaceId) throw new Error("工作空间已切换。");
        try {
          id = await uploadLibraryFile(
            job.file,
            job.key,
            scope,
            projectId,
            job.permission,
            workspaceId,
          );
        } catch (error) {
          // A backend size rejection or the gateway's bare 413 cannot accept this
          // original. Anything else stops the queue with the same keys for explicit retry.
          if (
            !(error instanceof ApiError) ||
            error.status !== 413 ||
            !["SOURCE_TOO_LARGE", "HTTP_ERROR"].includes(error.code)
          ) {
            throw error;
          }
          setUploadOutcome((outcome) => ({
            ...outcome,
            oversized: [...outcome.oversized, { key: job.key, filename: job.file.name }],
          }));
          continue;
        }
        setUploadOutcome((outcome) => ({ ...outcome, saved: outcome.saved + 1 }));
      }
      return id;
    },
    onSuccess: (id) => {
      setRemaining([]);
      if (id) {
        setOffset(0);
        setTerm("");
        setSearch("");
        setSelectedId(id);
      }
    },
    onSettled: refresh,
  });
  function accept(files: FileList | null) {
    if (!files?.length || upload.isPending) return;
    setNotice("");
    setUploadOutcome({ saved: 0, oversized: [] });
    const jobs = Array.from(files, (file) => ({ file, key: requestKey(), permission }));
    setRemaining(jobs);
    upload.mutate(jobs);
  }
  const label = scope === "institution" ? "文化知识库" : "项目资料";
  return (
    <section
      className="df-knowledge-desk library-workspace"
      aria-label={label}
      onDragOver={(e) => {
        if (e.dataTransfer.types.includes("Files")) e.preventDefault();
      }}
      onDrop={(e) => {
        if (e.dataTransfer.files.length) {
          e.preventDefault();
          accept(e.dataTransfer.files);
        }
      }}
    >
      <aside className="knowledge-shelf">
        <PageHeader title={label} />
        <div className="knowledge-actions">
          <Button tone="accent" onClick={() => input.current?.click()} disabled={upload.isPending}>
            <UploadCloud size={16} />
            上传资料
          </Button>
          {scope === "institution" && (
            <Button onClick={() => setEditing("new")}>
              <Plus size={15} />
              写条目
            </Button>
          )}
        </div>
        <input
          ref={input}
          aria-label="选择资料文件"
          type="file"
          multiple
          hidden
          onChange={(e) => {
            accept(e.currentTarget.files);
            e.currentTarget.value = "";
          }}
        />
        <label className="library-permission">
          新上传资料
          <select
            value={permission}
            onChange={(e) => setPermission(e.target.value as LibraryPermission)}
          >
            <option value="ai_reference">允许 AI 引用</option>
            <option value="internal_only">仅内部存档</option>
          </select>
        </label>
        {upload.isPending && remaining[0] && (
          <p role="status">正在上传 {remaining[0].file.name}…</p>
        )}
        {!upload.isPending && uploadOutcome.saved > 0 && (
          <p role="status">
            {upload.isError || uploadOutcome.oversized.length
              ? `已保存 ${uploadOutcome.saved} 份资料。`
              : "资料已保存。"}
          </p>
        )}
        {uploadOutcome.oversized.length > 0 && (
          <div role="alert">
            <p>以下文件超过上传大小限制，未保存：</p>
            <ul>
              {uploadOutcome.oversized.map(({ key, filename }) => (
                <li key={key}>{filename}</li>
              ))}
            </ul>
          </div>
        )}
        {upload.isError && (
          <p role="alert">
            {remaining[0] && `从「${remaining[0].file.name}」起暂停上传。`}
            {upload.error.message}{" "}
            <Button disabled={!remaining.length} onClick={() => upload.mutate(remaining)}>
              重试剩余文件
            </Button>
          </p>
        )}
        {notice && <p role="status">{notice}</p>}
        <nav className="knowledge-kinds" aria-label="资料分类">
          <h2>标签</h2>
          <div>
            {["", ...tags].map((tag) => (
              <Button
                tone="ghost"
                key={tag}
                aria-pressed={tag === category}
                onClick={() => {
                  setCategory(tag);
                  setOffset(0);
                  setSelectedId(null);
                }}
              >
                {tag || "全部资料"}
              </Button>
            ))}
          </div>
        </nav>
        {projectId && scope === "project" && (
          <>
            <CloudAccess projectId={projectId} />
            <ActionLink to="/knowledge" search={{ project: projectId }}>
              打开文化知识库
            </ActionLink>
            <Button tone="ghost" onClick={() => setDetail({ kind: "research", source: {} })}>
              <BookOpen size={15} />
              研究与校订
            </Button>
          </>
        )}
      </aside>
      <section className="knowledge-catalogue" aria-label="资料目录">
        <form
          className="knowledge-search"
          onSubmit={(e) => {
            e.preventDefault();
            setTerm(search.trim());
            setOffset(0);
          }}
        >
          <input
            aria-label="搜索资料"
            type="search"
            placeholder="搜索题名、标签或原文"
            value={search}
            onChange={(e) => {
              setSearch(e.target.value);
              if (!e.target.value) setTerm("");
            }}
            maxLength={200}
          />
          <Button type="submit" aria-label="搜索">
            <Search size={16} />
          </Button>
        </form>
        {(term ? results.isPending : list.isPending) && <p role="status">正在读取…</p>}
        {(term ? results.isError : list.isError) && (
          <p role="alert">
            无法读取资料。
            <Button onClick={() => void (term ? results : list).refetch()}>重试</Button>
          </p>
        )}
        <ul className="knowledge-records">
          {term
            ? results.data?.map((hit) => (
                <li key={hit.chunk_id}>
                  <Button
                    className="knowledge-record"
                    tone="ghost"
                    onClick={() =>
                      setCitation({
                        doc_id: hit.source_id,
                        chunk_id: hit.chunk_id,
                        revision_id: hit.revision_id,
                        scope: hit.scope,
                        kind: hit.kind,
                        title: hit.title,
                        locator: locatorLabel(hit),
                        content_hash: hit.content_hash,
                      })
                    }
                  >
                    <span className="knowledge-record-text">
                      <strong>{hit.title}</strong>
                      <small>{locatorLabel(hit)}</small>
                      <span>{hit.text.slice(0, 94)}</span>
                    </span>
                  </Button>
                </li>
              ))
            : items.map((item) => (
                <li key={item.source_id}>
                  <Button
                    className="knowledge-record"
                    tone="ghost"
                    aria-pressed={selected?.source_id === item.source_id}
                    onClick={() => setSelectedId(item.source_id)}
                  >
                    <FileText size={16} />
                    <span className="knowledge-record-text">
                      <strong>{item.title}</strong>
                      <small>
                        {kindLabels[item.kind]} · {uses[item.permission]}
                      </small>
                    </span>
                  </Button>
                </li>
              ))}
        </ul>
        {term && results.data?.length === 0 && <p>没有找到相关片段。</p>}
        {!term && list.isSuccess && !items.length && <p>还没有资料。可将文件拖到这里。</p>}
        {!term && (offset > 0 || list.data?.next_offset != null) && (
          <div className="knowledge-pager">
            <Button disabled={!offset} onClick={() => setOffset(Math.max(0, offset - 30))}>
              上一页
            </Button>
            <Button
              disabled={list.data?.next_offset == null}
              onClick={() => setOffset(list.data!.next_offset!)}
            >
              下一页
            </Button>
          </div>
        )}
      </section>
      <section className="knowledge-reader" aria-label="资料阅读">
        {selected ? (
          <LibraryReader
            key={selected.revision_id}
            item={selected}
            projectId={projectId}
            workspaceId={workspaceId}
            refresh={refresh}
            onEdit={() => setEditing(selected)}
            onFiles={() =>
              setDetail({ kind: "file", sourceId: selected.source_id, title: selected.title })
            }
            onMedia={() =>
              setDetail({ kind: "media", sourceId: selected.source_id, title: selected.title })
            }
          />
        ) : (
          <FolderOpen size={28} aria-hidden="true" />
        )}
      </section>
      {editing && (
        <LibraryEditor
          key={editing === "new" ? "new" : editing.revision_id}
          workspaceId={workspaceId}
          item={editing === "new" ? undefined : editing}
          onClose={() => setEditing(null)}
          onSaved={(id, operation) => {
            setEditing(null);
            setSelectedId(id);
            setCategory("");
            setOffset(0);
            setTerm("");
            setSearch("");
            setNotice(operation === "save_draft" ? "草稿已保存。" : "条目已发布。");
            void refresh();
          }}
        />
      )}
      <SourceExcerptDrawer
        citation={citation}
        projectId={projectId}
        onClose={() => setCitation(null)}
      />
      {detail && projectId && (
        <Drawer
          open
          onClose={() => setDetail(null)}
          size="wide"
          title={detail.kind === "research" ? "研究与校订" : detail.title}
        >
          <Suspense fallback={<p role="status">正在读取…</p>}>
            {detail.kind === "research" && (
              <ResearchPanel projectId={projectId} source={detail.source} />
            )}
            {detail.kind === "file" && (
              <FileDetails
                projectId={projectId}
                fileId={detail.sourceId}
                onResearch={(source) => setDetail({ kind: "research", source })}
              />
            )}
            {detail.kind === "media" && (
              <PublicAssetDetails projectId={projectId} publicationId={detail.sourceId} />
            )}
          </Suspense>
        </Drawer>
      )}
    </section>
  );
}

function CloudAccess({ projectId }: { projectId: string }) {
  const client = useQueryClient();
  const key = ["library-cloud", projectId];
  const access = useQuery({
    queryKey: key,
    queryFn: ({ signal }) => readCloudAccess(projectId, signal),
    retry: false,
  });
  const change = useMutation({
    mutationFn: () => changeCloudAccess(projectId, access.data!),
    onSuccess: (value) => client.setQueryData(key, value),
    onError: () => void access.refetch(),
  });
  return (
    <div className="library-cloud">
      <label>
        <input
          type="checkbox"
          checked={access.data?.allow_external_cloud ?? false}
          disabled={!access.data || change.isPending}
          onChange={() => change.mutate()}
        />
        允许项目使用外部云端模型
      </label>
      {change.isError && <p role="alert">{change.error.message}</p>}
      {access.isError && (
        <p role="alert">
          无法读取项目设置。<Button onClick={() => void access.refetch()}>重试</Button>
        </p>
      )}
    </div>
  );
}

function LibraryReader({
  item,
  projectId,
  workspaceId,
  refresh,
  onEdit,
  onFiles,
  onMedia,
}: {
  item: LibraryItem;
  projectId?: string;
  workspaceId: string;
  refresh: () => Promise<unknown>;
  onEdit: () => void;
  onFiles: () => void;
  onMedia: () => void;
}) {
  const [offset, setOffset] = useState(0);
  const chunks = useQuery({
    queryKey: [
      "library-chunks",
      getSelectedWorkspaceId(),
      item.source_id,
      item.revision_id,
      projectId,
      offset,
    ],
    queryFn: ({ signal }) => libraryChunks(item, projectId, offset, signal),
    refetchInterval: () =>
      ["pending", "queued", "processing"].includes(item.status) ? 2500 : false,
  });
  const change = useMutation({
    mutationFn: (p: LibraryPermission) => setLibraryPermission(item, p, projectId),
    onSettled: refresh,
  });
  const url = originalUrl(item, projectId);
  const media = originalUrl(item, projectId, true);
  return (
    <article className="knowledge-document">
      <div className="knowledge-document-heading">
        <small>{kindLabels[item.kind]}</small>
        <h2>{item.title}</h2>
        {item.status === "draft" && <small>草稿</small>}
        {item.status === "withdrawn" && <small>已撤回</small>}
        {!!item.tags?.length && <p>{item.tags.join(" · ")}</p>}
      </div>
      <div className="knowledge-actions">
        {item.can_edit ? (
          <label>
            使用范围{" "}
            <select
              aria-label="当前资料使用范围"
              value={item.permission}
              disabled={change.isPending}
              onChange={(e) => change.mutate(e.target.value as LibraryPermission)}
            >
              <option value="ai_reference">允许 AI 引用</option>
              <option value="internal_only">仅内部存档</option>
            </select>
          </label>
        ) : (
          <small>{uses[item.permission]}</small>
        )}
        {item.kind === "knowledge" && item.can_edit && <Button onClick={onEdit}>编辑条目</Button>}
        {item.kind === "knowledge" && item.can_edit && (
          <KnowledgeRevisionActions item={item} workspaceId={workspaceId} refresh={refresh} />
        )}
        {item.kind === "project_file" && <Button onClick={onFiles}>解析记录</Button>}
        {item.kind === "public_asset" && item.preview_item_id && projectId && (
          <Button onClick={onMedia}>采用素材</Button>
        )}
        {url && (
          <a href={url} target="_blank" rel="noreferrer">
            打开原件
          </a>
        )}
      </div>
      {change.isError && <p role="alert">{change.error.message}</p>}
      {media && item.media_type?.startsWith("image/") && (
        <img className="library-media" src={media ?? undefined} alt={item.title} />
      )}
      {media && item.media_type?.startsWith("audio/") && (
        <audio controls preload="metadata" src={media ?? undefined} />
      )}
      {media && item.media_type?.startsWith("video/") && (
        <video controls preload="metadata" className="library-media" src={media ?? undefined} />
      )}
      {chunks.isPending && <p role="status">正在读取原文…</p>}
      {chunks.isError && (
        <p role="alert">
          无法读取原文。<Button onClick={() => void chunks.refetch()}>重试</Button>
        </p>
      )}
      {chunks.data?.items.map((hit) => (
        <section key={hit.chunk_id} className="library-passage">
          <small>{locatorLabel(hit)}</small>
          <p>{hit.text}</p>
        </section>
      ))}
      {chunks.isSuccess && !chunks.data.items.length && (
        <p>
          {item.status === "failed"
            ? "原件解析失败，请查看解析记录。"
            : item.status === "pending"
              ? "原件正在解析。"
              : "这份资料没有可展示的文字片段。"}
        </p>
      )}
      {(offset > 0 || chunks.data?.next_offset != null) && (
        <div className="knowledge-pager">
          <Button disabled={!offset} onClick={() => setOffset(Math.max(0, offset - 30))}>
            前一页原文
          </Button>
          <Button
            disabled={chunks.data?.next_offset == null}
            onClick={() => setOffset(chunks.data!.next_offset!)}
          >
            后一页原文
          </Button>
        </div>
      )}
    </article>
  );
}
