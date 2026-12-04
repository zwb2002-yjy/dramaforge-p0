import { useQuery } from "@tanstack/react-query";
import { useState, type ComponentProps } from "react";
import { Button, NoClickWave } from "../../components/ui";
import { queryKeys } from "../../lib/queryKeys";
import { fetchEditFinalFilms, fetchEditSessions } from "../editing/api";
import { EditingDeliverables } from "../editing/EditingDeliverables";
import type { fetchShotWorkbench, ShotRead } from "../shots/api";
import { CinematicCanvas } from "../shots/CinematicCanvas";
import { ShotCandidateTray } from "../shots/ShotCandidateTray";
import type { ShotCandidate } from "../shots/shotCandidates";

type ScreenMode = "storyboard" | "candidates" | "film";

const screens: { value: ScreenMode; label: string }[] = [
  { value: "storyboard", label: "分镜" },
  { value: "candidates", label: "候选对比" },
  { value: "film", label: "成片" },
];

type ProjectScreeningRoomProps = {
  projectId: string;
  shot?: ShotRead;
  workbench?: Awaited<ReturnType<typeof fetchShotWorkbench>>;
  loading: boolean;
  failed: boolean;
  mode: ScreenMode;
  sessionId?: string;
  onModeChange: (mode: ScreenMode) => void;
  onOpenShot: (focus: "prompts" | "generate") => void;
  onOpenScene: () => void;
  onEdit: () => void;
  onFormalChange: () => Promise<unknown>;
  onSelectSession: (id: string) => void;
};

export function ProjectScreeningRoom({
  projectId,
  shot,
  workbench,
  loading,
  failed,
  mode,
  sessionId,
  onModeChange,
  onOpenShot,
  onOpenScene,
  onEdit,
  onFormalChange,
  onSelectSession,
}: ProjectScreeningRoomProps) {
  return (
    <section className="project-screening" aria-label="作品放映台">
      <header className="project-screening-header">
        <h2>作品放映台</h2>
        <NoClickWave>
          <div className="project-screening-modes" role="group" aria-label="放映内容">
            {screens.map(({ value, label }) => (
              <Button
                key={value}
                type="button"
                aria-pressed={value === mode}
                onClick={() => onModeChange(value)}
              >
                {label}
              </Button>
            ))}
          </div>
        </NoClickWave>
      </header>
      {mode === "film" ? (
        <ProjectFilmScreen
          projectId={projectId}
          sessionId={sessionId}
          onSelectSession={onSelectSession}
          onEdit={onEdit}
        />
      ) : (
        <>
          <div className="project-screening-actions">
            <Button type="button" onClick={onOpenScene}>
              场景编排
            </Button>
            {shot && (
              <>
                <Button type="button" onClick={() => onOpenShot("prompts")}>
                  镜头提示词
                </Button>
                <Button type="button" onClick={() => onOpenShot("generate")}>
                  制作镜头
                </Button>
              </>
            )}
          </div>
          {shot ? (
            <div className="project-screening-shot" key={shot.id}>
              <h3>第{shot.shot_number}镜</h3>
              {mode === "storyboard" && (
                <div className="project-storyboard-text">
                  {shot.visual_description && <p>{shot.visual_description}</p>}
                  {shot.dialogue && <blockquote>{shot.dialogue}</blockquote>}
                </div>
              )}
              {failed && <p role="alert">镜头媒体加载失败。</p>}
              {loading && !workbench && <p role="status">正在读取镜头媒体…</p>}
              {workbench?.shot && (
                <ShotScreen
                  projectId={projectId}
                  shot={workbench.shot}
                  candidates={workbench.candidates}
                  trace={workbench.trace}
                  comparing={mode === "candidates"}
                  onFormalChange={onFormalChange}
                />
              )}
            </div>
          ) : (
            <p className="project-screening-empty">方案生成分镜后，可以在这里查看镜头和候选。</p>
          )}
        </>
      )}
    </section>
  );
}

function ShotScreen({
  projectId,
  shot,
  candidates,
  trace,
  comparing,
  onFormalChange,
}: Omit<ComponentProps<typeof CinematicCanvas>, "shot"> & {
  shot: NonNullable<ComponentProps<typeof CinematicCanvas>["shot"]>;
  comparing: boolean;
  onFormalChange: () => Promise<unknown>;
}) {
  const [candidate, setCandidate] = useState<ShotCandidate | null>(null);
  return (
    <>
      <CinematicCanvas
        projectId={projectId}
        shot={shot}
        candidates={candidates}
        trace={trace}
        selectedCandidate={comparing ? candidate : null}
      />
      {comparing && (
        <ShotCandidateTray
          projectId={projectId}
          shot={shot}
          candidates={candidates}
          selectedCandidate={candidate}
          onPreviewCandidate={setCandidate}
          onConfirmed={async () => {
            setCandidate(null);
            await onFormalChange();
          }}
        />
      )}
    </>
  );
}

function ProjectFilmScreen({
  projectId,
  sessionId,
  onSelectSession,
  onEdit,
}: Pick<ProjectScreeningRoomProps, "projectId" | "sessionId" | "onSelectSession" | "onEdit">) {
  const [selection, setSelection] = useState<{ sessionId: string; runId: string } | null>(null);
  const sessions = useQuery({
    queryKey: queryKeys.editing.sessions(projectId),
    queryFn: () => fetchEditSessions(projectId),
  });
  const session = sessionId
    ? sessions.data?.find((item) => item.id === sessionId)
    : sessions.data?.[0];
  const history = useQuery({
    queryKey: queryKeys.editing.films(projectId, session?.id, session?.version),
    queryFn: ({ signal }) => fetchEditFinalFilms(projectId, session!.id, signal),
    enabled: Boolean(session),
    refetchInterval: (query) =>
      query.state.data?.some((job) =>
        ["queued", "running", "cancel_requested"].includes(job.status),
      )
        ? 5000
        : false,
  });
  const records = history.data ?? [];
  const selectedJob =
    selection && selection.sessionId === session?.id
      ? records.find((job) => job.node_run_id === selection.runId && job.result)
      : undefined;
  return (
    <>
      <div className="project-screening-actions">
        {session && (
          <label>
            剪辑版本所属会话
            <select value={session.id} onChange={(event) => onSelectSession(event.target.value)}>
              {sessions.data?.map((item) => (
                <option key={item.id} value={item.id}>
                  {item.name}
                </option>
              ))}
            </select>
          </label>
        )}
        <Button type="button" onClick={onEdit}>
          打开字幕与剪辑
        </Button>
      </div>
      {sessions.isPending && (
        <p className="project-screening-empty" role="status">
          正在读取剪辑会话…
        </p>
      )}
      {sessions.isError && (
        <p className="project-screening-empty" role="alert">
          剪辑会话加载失败。
        </p>
      )}
      {sessions.isSuccess && !session && (
        <p className="project-screening-empty">
          {sessionId ? "无法读取所选剪辑会话。" : "在字幕与剪辑中导出后，即可播放成片。"}
        </p>
      )}
      {session && (
        <EditingDeliverables
          projectId={projectId}
          history={records}
          loading={history.isPending}
          failed={history.isError}
          refreshing={history.isFetching}
          onRefresh={() => void history.refetch()}
          onSelect={(runId) => setSelection({ sessionId: session.id, runId })}
          film={selectedJob?.result ?? records.find((job) => job.result)?.result ?? null}
          currentVersion={session.version}
        />
      )}
    </>
  );
}
