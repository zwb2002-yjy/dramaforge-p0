import type { WorkspaceView } from "../../hooks/useProjectWorkspaceState";

export const GLOBAL_NAV_LABELS = {
  projects: "我的项目",
  knowledge: "文化知识库",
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
  if (input?.getClientRects().length) {
    input.focus();
    return;
  }
  const toggle = document.getElementById("studio-chat-toggle");
  if (toggle?.getClientRects().length && toggle.getAttribute("aria-expanded") === "false") {
    toggle.dataset.focusComposerOnOpen = "true";
    toggle.click();
  }
}

export function focusProjectDirectorAfterOpen() {
  const toggle = document.getElementById("studio-chat-toggle");
  if (!toggle?.dataset.focusComposerOnOpen) return;
  delete toggle.dataset.focusComposerOnOpen;
  document.getElementById("project-director-message")?.focus();
}
