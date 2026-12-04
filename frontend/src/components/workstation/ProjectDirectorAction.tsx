import { useContext, type ReactNode } from "react";
import { createPortal } from "react-dom";
import { ProjectDirectorDraftContext } from "./StudioSelection";

export function ProjectDirectorAction({ children }: { children: ReactNode }) {
  const composer = useContext(ProjectDirectorDraftContext);
  return composer?.actionHost ? createPortal(children, composer.actionHost) : null;
}
