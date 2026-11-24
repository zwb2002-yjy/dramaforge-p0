import { useRef, useState, type ReactNode } from "react";
import {
  ProjectDirectorDraftContext,
  type ProjectDirectorDraftReader,
} from "../../src/components/workstation/StudioSelection";

export function ProjectDirectorDraft({
  projectId,
  children,
}: {
  projectId: string;
  children: ReactNode;
}) {
  const field = useRef<HTMLTextAreaElement>(null);
  const draft = useRef<ProjectDirectorDraftReader>({
    projectId,
    read: () => field.current?.value ?? "",
  });
  const [actionHost, setActionHost] = useState<HTMLDivElement | null>(null);
  return (
    <ProjectDirectorDraftContext.Provider value={{ reader: draft, actionHost, setActionHost }}>
      <textarea ref={field} aria-label="给导演的想法" />
      <div ref={setActionHost} />
      {children}
    </ProjectDirectorDraftContext.Provider>
  );
}
