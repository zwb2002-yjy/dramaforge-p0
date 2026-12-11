import { useContext, type ReactNode } from "react";
import { createPortal } from "react-dom";

import { ProjectDirectorDraftContext, StudioModalSurfaceContext } from "./StudioSelection";

export function ProjectDirectorAction({ children }: { children: ReactNode }) {
  const composer = useContext(ProjectDirectorDraftContext);
  const inModalSurface = useContext(StudioModalSurfaceContext);
  // A modal tool drawer covers the conversation rail, so a portalled action would be
  // unreachable. Inside a modal surface the action stays with its own panel.
  if (inModalSurface || !composer?.actionHost) return <>{children}</>;
  return createPortal(children, composer.actionHost);
}
