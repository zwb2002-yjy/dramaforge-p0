import { useQuery } from "@tanstack/react-query";
import type { ComponentProps } from "react";
import { Button, NoClickWave } from "../../components/ui";
import { queryKeys } from "../../lib/queryKeys";
import { fetchEditFinalFilms, fetchEditSessions } from "../editing/api";
import { EditingDeliverables } from "../editing/EditingDeliverables";
import type { fetchShotWorkbench, ShotRead } from "../shots/api";
import { CinematicCanvas } from "../shots/CinematicCanvas";
import { ShotCandidateTray } from "../shots/ShotCandidateTray";
import { parseShotCandidates } from "../shots/shotCandidates";

export type ScreeningMode = "storyboard" | "candidates" | "film";
export type ScreeningSelection = {
  candidate?: { shotId: string; artifactId: string };
  film?: { sessionId: string; runId: string };
};

const screens: { value: ScreeningMode; label: string }[] = [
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
  mode: ScreeningMode;
  sessionId?: string;
  selection: ScreeningSelection;
  onSelect: (selection: ScreeningSelection) => void;
  onModeChange: (mode: ScreeningMode) => void;
  onOpenShot: (focus: "prompts" | "generate", trigger: HTMLElement) => void;
  onOpenScene: (trigger: HTMLElement) => void;
  onEdit: (trigger: HTMLElement, sessionId?: string) => void;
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
  selection,
  onSelect,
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
          selection={selection.film}
          onSelect={onSelect}
          onSelectSession={onSelectSession}
          onEdit={onEdit}
        />
      ) : (
        <>
          <div className="project-screening-actions">
            <Button
              type="button"
              data-screening-opener="scene"
              onClick={(event) => onOpenScene(event.currentTarget)}
            >
              场景编排
            </Button>
            {shot && (
              <>
                <Button
                  type="button"
                  data-screening-opener="prompts"
                  onClick={(event) => onOpenShot("prompts", event.currentTarget)}
                >
                  镜头提示词
                </Button>
                <Button
                  type="button"
                  data-screening-opener="generate"
                  onClick={(event) => onOpenShot("generate", event.currentTarget)}
                >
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
                  selectedArtifactId={
                    selection.candidate?.shotId === shot.id
                      ? selection.candidate.artifactId
                      : undefined
                  }
                  onSelect={onSelect}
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
  selectedArtifactId,
  onSelect,
  onFormalChange,
}: Omit<ComponentProps<typeof CinematicCanvas>, "shot"> & {
  shot: NonNullable<ComponentProps<typeof CinematicCanvas>["shot"]>;
  comparing: boolean;
  selectedArtifactId?: string;
  onSelect: (selection: ScreeningSelection) => void;
  onFormalChange: () => Promise<unknown>;
}) {
  const candidate = selectedArtifactId
    ? (parseShotCandidates(candidates).find((row) => row.artifactId === selectedArtifactId) ?? null)
    : null;
  const missingCandidate = comparing && Boolean(selectedArtifactId) && !candidate;
  return (
    <>
      {missingCandidate ? (
        <p role="status">所选候选暂不可用，请另选一个候选。</p>
      ) : (
        <CinematicCanvas
          projectId={projectId}
          shot={shot}
          candidates={candidates}
          trace={trace}
          selectedCandidate={comparing ? candidate : null}
        />
      )}
      {comparing && (
        <ShotCandidateTray
          projectId={projectId}
          shot={shot}
          candidates={candidates}
          selectedCandidate={candidate}
          onPreviewCandidate={(candidate) =>
            onSelect({ candidate: { shotId: shot.id, artifactId: candidate.artifactId } })
          }
          onConfirmed={async () => {
            onSelect({ candidate: undefined });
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
  selection,
  onSelect,
  onSelectSession,
  onEdit,
}: Pick<
  ProjectScreeningRoomProps,
  "projectId" | "sessionId" | "onSelect" | "onSelectSession" | "onEdit"
> & {
  selection: ScreeningSelection["film"];
}) {
  const sessions = useQuery({
    queryKey: queryKeys.editing.sessions(projectId),
    queryFn: () => fetchEditSessions(projectId),
  });
  const wantedSession = sessionId ?? selection?.sessionId;
  const session = wantedSession
    ? sessions.data?.find((item) => item.id === wantedSession)
    : sessions.data?.[0];
  const history = useQuery({
    queryKey: queryKeys.editing.films(projectId, session?.id, session?.version),
    queryFn: ({ signal }) => fetchEditFinalFilms(projectId, session!.id, signal),
    enabled: Boolean(session),
  });
  const records = history.data ?? [];
  const chosenRun = selection?.sessionId === session?.id ? selection?.runId : undefined;
  const film = chosenRun
    ? (records.find((job) => job.node_run_id === chosenRun && job.result)?.result ?? null)
    : (records.find((job) => job.result)?.result ?? null);
  return (
    <>
      <div className="project-screening-actions">
        {Boolean(sessions.data?.length) && (
          <label>
            剪辑版本所属会话
            <select
              value={session?.id ?? ""}
              onChange={(event) => onSelectSession(event.target.value)}
            >
              {!session && (
                <option value="" disabled>
                  请选择版本所属会话
                </option>
              )}
              {sessions.data?.map((item) => (
                <option key={item.id} value={item.id}>
                  {item.name}
                </option>
              ))}
            </select>
          </label>
        )}
        <Button
          type="button"
          data-screening-opener="editing"
          onClick={(event) => onEdit(event.currentTarget, session?.id)}
        >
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
          {wantedSession ? "无法读取所选剪辑会话。" : "在字幕与剪辑中导出后，即可播放成片。"}
        </p>
      )}
      {chosenRun && history.isSuccess && !film && (
        <p role="status">所选成片版本暂不可用，请从成片历史另选一个版本。</p>
      )}
      {session && (
        <EditingDeliverables
          projectId={projectId}
          history={records}
          loading={history.isPending}
          failed={history.isError}
          refreshing={history.isFetching}
          onRefresh={() => void history.refetch()}
          onSelect={(runId) => onSelect({ film: { sessionId: session.id, runId } })}
          film={film}
          currentVersion={session.version}
        />
      )}
    </>
  );
}
