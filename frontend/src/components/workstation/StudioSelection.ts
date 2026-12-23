import { createContext, useContext, type MutableRefObject } from "react";
import type { components } from "../../shared/api/generated";
import type { ResearchExcerptPreview } from "../../shared/researchExcerpts";
export type StudioMedia = {
  id: string;
  shotId: string;
  url: string;
  video: boolean;
  contentHash?: string | null;
  player: MutableRefObject<HTMLVideoElement | null>;
};
export type StudioSubject = {
  label: string;
  context: components["schemas"]["AgentUIContext"];
  expectedVersions?: components["schemas"]["AgentRequest"]["expected_versions"];
  unsavedShot?: boolean;
  pending?: boolean;
};
export type ResearchAttachment = {
  label: string;
  research_ref: components["schemas"]["ResearchDiscussionRef"];
  excerptPreview?: ResearchExcerptPreview;
  body: Record<string, unknown>;
  prompt: string;
};
export type StudioAttachment =
  | ResearchAttachment
  | {
      label: string;
      knowledge_ref: { reference_id: string; revision_id: string; content_hash: string };
      body: Record<string, unknown>;
      prompt: string;
    }
  | {
      label: string;
      part: components["schemas"]["FileVisionInput"] | components["schemas"]["PublicVisionInput"];
    }
  | {
      label: string;
      frameReview: {
        shotId: string;
        shotVersion: number;
        parts: components["schemas"]["ArtifactVisionInput"][];
      };
    };
export const StudioSelection = createContext<{
  media: StudioMedia | null;
  attachment: StudioAttachment | null;
  showAttachment: (value: StudioAttachment | null) => void;
  show: (value: StudioMedia | null) => void;
} | null>(null);

export const AttachToProjectDirector = createContext<((value: StudioAttachment) => void) | null>(
  null,
);

export const SetStudioMedia = createContext<((value: StudioMedia | null) => void) | null>(null);

export const StudioSubjectContext = createContext<StudioSubject | null>(null);
export const SetStudioSubject = createContext<((value: StudioSubject | null) => void) | null>(null);

export type ProjectDirectorDraftReader = { projectId: string; read: () => string };
export const ProjectDirectorDraftContext = createContext<{
  reader: MutableRefObject<ProjectDirectorDraftReader | null>;
  actionHost: HTMLDivElement | null;
  setActionHost: (element: HTMLDivElement | null) => void;
} | null>(null);

export function useProjectDirectorDraft(projectId: string) {
  const reader = useContext(ProjectDirectorDraftContext)?.reader;
  return () => (reader?.current?.projectId === projectId ? reader.current.read().trim() : "");
}

export const StudioModalSurfaceContext = createContext(false);
