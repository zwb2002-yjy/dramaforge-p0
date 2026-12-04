import { Film, FolderOpen, Plus, Sparkles } from "lucide-react";
import type { ReactNode } from "react";

import { ActionLink, Button, SectionHeader } from "../../components/ui";

type StudioState = "loading" | "error" | "no-workspace" | "no-project" | "has-projects";

const studioCopy: Record<StudioState, { preview: string; director: string }> = {
  loading: { preview: "正在确认作品范围…", director: "正在读取工作空间与项目。" },
  error: { preview: "暂时无法读取项目", director: "请在项目列表中重新加载。" },
  "no-workspace": {
    preview: "请先创建工作空间",
    director: "创建工作空间和项目后，即可使用创意助手。",
  },
  "no-project": {
    preview: "水乡灯影 · 示例预览",
    director: "创建自己的项目后，可以和导演讨论故事、修改画面。",
  },
  "has-projects": {
    preview: "选择项目查看作品",
    director: "进入项目后，可以继续该项目的对话并讨论当前画面。",
  },
};

export function ProjectLobbyStudio({
  state,
  sidebar,
  children,
  onCreate,
  onChooseProject,
}: {
  state: StudioState;
  sidebar: ReactNode;
  children: ReactNode;
  onCreate: () => void;
  onChooseProject: () => void;
}) {
  const copy = studioCopy[state];
  return (
    <div className="df-lobby-studio">
      <aside className="df-lobby-sidebar" aria-label="项目与工作空间">
        {sidebar}
      </aside>

      <div className="df-lobby-stage">
        <section className="df-lobby-preview" aria-label="作品预览">
          {state === "no-project" ? (
            <>
              <video
                aria-label={copy.preview}
                controls
                playsInline
                preload="none"
                poster="/examples/lantern-scene.webp"
                src="/examples/lantern-scene.mp4"
              />
              <p className="df-lobby-preview-label">{copy.preview}</p>
            </>
          ) : (
            <div className="df-lobby-preview-empty">
              <Film size={28} aria-hidden="true" />
              <p role={state === "loading" ? "status" : undefined}>{copy.preview}</p>
              {state === "has-projects" && <Button onClick={onChooseProject}>浏览项目</Button>}
            </div>
          )}
        </section>

        <section className="df-lobby-results" aria-labelledby="lobby-results-title">
          <SectionHeader title={<span id="lobby-results-title">生成结果</span>} />
          <div className="df-lobby-results-empty">
            <Film size={18} aria-hidden="true" />
            <p>项目中的生成候选会显示在项目概览。</p>
          </div>
        </section>

        {children}
      </div>

      <aside className="df-lobby-director" aria-labelledby="lobby-director-title">
        <SectionHeader
          title={
            <span id="lobby-director-title">
              <Sparkles size={20} aria-hidden="true" /> AI 创意助手
            </span>
          }
        />
        <p>{copy.director}</p>
        {state === "no-workspace" && (
          <ActionLink to="/" search={{ panel: "workspace" }}>
            创建工作空间
          </ActionLink>
        )}
        {state === "no-project" && (
          <Button onClick={onCreate}>
            <Plus size={16} aria-hidden="true" />
            先创建项目
          </Button>
        )}
        {state === "has-projects" && (
          <Button onClick={onChooseProject}>
            <FolderOpen size={16} aria-hidden="true" />
            选择项目
          </Button>
        )}
      </aside>
    </div>
  );
}
