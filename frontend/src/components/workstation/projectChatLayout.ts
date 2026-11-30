import { createContext } from "react";

export const ProjectChatLayout = createContext<{
  narrow: boolean;
  open: boolean;
  close: () => void;
  restoreFocus: () => void;
} | null>(null);
