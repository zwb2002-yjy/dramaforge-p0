import { useState, type ReactNode } from "react";
import { useNavigate, useRouterState } from "@tanstack/react-router";
import { CreativeDirectionPanel } from "../../features/script/CreativeDirectionPanel";
import "./institution-studio.css";
import { SetShotDirectorScope, type ShotDirectorScope } from "./ShotDirectorScope";

import "./project-shell.css";
import "./project-shell-visual.css";

export type ProjectWorkspaceView =
  | "overview"
  | "files"
  | "research"
  | "script"
  | "assets"
  | "scenes"
  | "production"
  | "review"
  | "edit";

type ProjectWorkspaceShellProps = {
  projectId: string;
  projectWorkspaceId?: string;
  activeView: ProjectWorkspaceView;
  children: ReactNode;
  goal?: string;
};

export function ProjectWorkspaceShell({
  projectId,
  projectWorkspaceId,
  activeView,
  children,
  goal,
}: ProjectWorkspaceShellProps) {
  const navigate = useNavigate();
  const returnTo = useRouterState({ select: (state) => state.location.href });
  const [shotDirectorScope, setShotDirectorScope] = useState<ShotDirectorScope | null>(null);
  const activeShot =
    activeView === "scenes" && shotDirectorScope?.shot.project_id === projectId
      ? shotDirectorScope
      : null;
  return (
    <div
      className={`qc-project-shell${activeView === "scenes" ? " scene-view" : ""}`}
      data-testid="project-workspace-shell"
      data-project-id={projectId}
      data-workspace-view={activeView}
    >
      <div className="institution-stage">
        <main className="qc-main-canvas qc-project-canvas">
          <SetShotDirectorScope.Provider value={setShotDirectorScope}>
            {children}
          </SetShotDirectorScope.Provider>
        </main>
        <CreativeDirectionPanel
          key={projectId}
          projectId={projectId}
          projectWorkspaceId={projectWorkspaceId}
          goal={goal}
          shotScope={activeShot}
          onOpenModelSettings={() =>
            void navigate({
              to: "/settings/projects/$projectId",
              params: { projectId },
              search: { returnTo },
            })
          }
        />
      </div>
    </div>
  );
}
