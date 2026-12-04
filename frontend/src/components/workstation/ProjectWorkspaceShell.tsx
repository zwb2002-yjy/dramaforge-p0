import { useCallback, useContext, useEffect, useRef, useState, type ReactNode } from "react";
import { createPortal } from "react-dom";
import { useNavigate, useRouterState } from "@tanstack/react-router";
import { CreativeDirectionPanel } from "../../features/script/CreativeDirectionPanel";
import { Drawer } from "../ui";
import "./institution-studio.css";
import { OpenDirectorGoal, ProjectChatLayout, type DirectorGoalFocus } from "./projectChatLayout";
import { focusProjectDirectorAfterOpen } from "./projectNavigation";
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
  const chat = useContext(ProjectChatLayout);
  const [goalFocus, setGoalFocus] = useState<(DirectorGoalFocus & { projectId: string }) | null>(
    null,
  );
  const [drawerReady, setDrawerReady] = useState(false);
  const launchTrigger = useRef<HTMLElement | null>(null);
  const openGoal = (target: DirectorGoalFocus, trigger: HTMLElement) => {
    setGoalFocus({ ...target, projectId });
    if (chat?.narrow && !chat.open) {
      launchTrigger.current = trigger;
      chat.show();
    }
  };
  // A stable portal keeps the same conversation mounted when the viewport crosses the breakpoint.
  const [chatHost] = useState(() => {
    const host = document.createElement("div");
    host.className = "institution-director-host";
    return host;
  });
  const placeChat = useCallback(
    (slot: HTMLDivElement | null) => {
      if (slot) slot.appendChild(chatHost);
    },
    [chatHost],
  );
  const chatIsOpen = chat?.narrow && chat.open;
  const closeChat = chat?.close;
  useEffect(() => {
    if (!chatIsOpen || !closeChat) return;
    function onEscape(event: KeyboardEvent) {
      if (event.key !== "Escape" || event.isComposing || event.defaultPrevented) return;
      const drawer = chatHost.closest('[role="dialog"]');
      const target = event.target;
      if (!drawer || !(target instanceof Element) || target.closest('[role="dialog"]') !== drawer)
        return;
      // The composer is in a stable portal. Resolve the active layer from the DOM
      // so a newly closed confirmation cannot keep consuming the drawer's Escape.
      const otherModal = Array.from(
        document.querySelectorAll('[role="dialog"][aria-modal="true"]'),
      ).some((modal) => modal !== drawer && modal.getClientRects().length > 0);
      if (otherModal) return;
      event.preventDefault();
      event.stopPropagation();
      closeChat?.();
    }
    document.addEventListener("keydown", onEscape);
    return () => document.removeEventListener("keydown", onEscape);
  }, [chatHost, chatIsOpen, closeChat]);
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
            <OpenDirectorGoal.Provider value={openGoal}>{children}</OpenDirectorGoal.Provider>
          </SetShotDirectorScope.Provider>
        </main>
        {chat?.narrow ? (
          <Drawer
            inline
            open={chat.open}
            onClose={chat.close}
            onOpenComplete={() => {
              setDrawerReady(true);
              focusProjectDirectorAfterOpen();
            }}
            onRestoreFocus={() => {
              setDrawerReady(false);
              const trigger = launchTrigger.current;
              launchTrigger.current = null;
              if (trigger?.isConnected) trigger.focus();
              else chat.restoreFocus();
            }}
            title="项目导演对话"
            closeLabel="返回作品"
            className="institution-director-drawer"
          >
            <div ref={placeChat} className="institution-director-slot" />
          </Drawer>
        ) : (
          <div ref={placeChat} className="institution-director-slot" />
        )}
        {createPortal(
          <CreativeDirectionPanel
            key={projectId}
            projectId={projectId}
            projectWorkspaceId={projectWorkspaceId}
            goal={goal}
            goalFocus={goalFocus?.projectId === projectId ? goalFocus : null}
            canFocusGoal={!chat?.narrow || (chat.open && drawerReady)}
            shotScope={activeShot}
            onOpenModelSettings={() =>
              void navigate({
                to: "/settings/projects/$projectId",
                params: { projectId },
                search: { returnTo },
              })
            }
          />,
          chatHost,
        )}
      </div>
    </div>
  );
}
