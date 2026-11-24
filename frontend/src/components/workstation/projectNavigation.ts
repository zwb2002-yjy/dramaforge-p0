import { createContext, type RefCallback } from "react";
import type { WorkspaceView } from "../../hooks/useProjectWorkspaceState";

export const GLOBAL_NAV_LABELS = {
  projects: "我的项目",
  projectsCompact: "项目",
  knowledge: "文化知识库",
  knowledgeCompact: "知识",
  settings: "设置",
};

export const PROJECT_VIEW_LABELS: Record<WorkspaceView, string> = {
  production: "制作进度",
  files: "项目资料",
  research: "文化研究",
  script: "故事剧本",
  assets: "角色与素材",
  scenes: "分镜制作",
  review: "审片确认",
  edit: "剪辑成片",
};

export function focusProjectDirector() {
  const input = document.getElementById("project-director-message");
  if (input && !input.getClientRects().length)
    document.getElementById("studio-chat-toggle")?.click();
  requestAnimationFrame(() => input?.focus());
}

/** The existing shell owns navigation visibility; the project bar is its trigger. */
export const ProjectNavigationContext = createContext<{
  open: boolean;
  toggle: () => void;
  triggerRef: RefCallback<HTMLButtonElement>;
} | null>(null);
