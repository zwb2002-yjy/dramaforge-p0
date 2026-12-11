import { beforeEach, describe, expect, it } from "vitest";

import {
  getRememberedProjectId,
  getSelectedWorkspaceId,
  setRememberedProjectId,
  setSelectedWorkspaceId,
  getRememberedProjectPath,
  rememberProjectPath,
} from "../../src/lib/navigationPreferences";

describe("durable navigation preferences", () => {
  beforeEach(() => {
    window.sessionStorage.clear();
    window.localStorage.clear();
  });

  it("restores workspace and recent Project selections after tab storage is lost", () => {
    setSelectedWorkspaceId("workspace-1");
    setRememberedProjectId("project-1");

    window.sessionStorage.clear();

    expect(getSelectedWorkspaceId()).toBe("workspace-1");
    expect(getRememberedProjectId()).toBe("project-1");
    expect(window.sessionStorage.getItem("dramaforge.selected-workspace-id")).toBe("workspace-1");
    expect(window.sessionStorage.getItem("dramaforge.last-project-id")).toBe("project-1");
  });

  it("clears both storage tiers on an explicit owner/workspace reset", () => {
    setSelectedWorkspaceId("workspace-1");
    setRememberedProjectId("project-1");

    setSelectedWorkspaceId(null);
    setRememberedProjectId(null);

    expect(getSelectedWorkspaceId()).toBeNull();
    expect(getRememberedProjectId()).toBeNull();
    expect(window.localStorage.getItem("dramaforge.selected-workspace-id")).toBeNull();
    expect(window.localStorage.getItem("dramaforge.last-project-id")).toBeNull();
  });
  it("restores only a valid location belonging to the requested project", () => {
    rememberProjectPath("a", "/projects/a?sceneId=scene-1");
    rememberProjectPath("b", "/projects/b?tool=editing&sessionId=session-1");
    window.sessionStorage.clear();
    expect(getRememberedProjectPath("a")).toBe("/projects/a?sceneId=scene-1");
    expect(getRememberedProjectPath("b")).toBe("/projects/b?tool=editing&sessionId=session-1");
    rememberProjectPath("a", "/projects/b?tool=production");
    expect(getRememberedProjectPath("a")).toBe("/projects/a?sceneId=scene-1");
    window.sessionStorage.setItem("dramaforge.project-path:a", "/projects/a/scenes/..");
    expect(getRememberedProjectPath("a")).toBeNull();
  });

  it("keeps recognized scene query parameters across durable recovery", () => {
    const path = "/projects/a?focus=candidates&sceneId=scene-1&shotId=shot-1";
    rememberProjectPath("a", path);
    window.sessionStorage.clear();
    expect(getRememberedProjectPath("a")).toBe(path);
    for (const invalid of [
      "/projects/a?tool=unknown",
      "/projects/a?settings=models",
      "https://example.org/projects/a?tool=editing",
      "/projects/a/script/extra",
      "/projects/b?tool=editing&sessionId=session-1",
      "/projects/a/scenes/%2e%2e",
    ]) {
      window.sessionStorage.setItem("dramaforge.project-path:a", invalid);
      expect(getRememberedProjectPath("a")).toBeNull();
    }
  });
});
