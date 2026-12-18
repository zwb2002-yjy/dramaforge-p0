import { createContext } from "react";

export type DirectorGoalFocus = {
  goalId: string;
  section: "plan" | "progress" | "delivery";
};

export const OpenDirectorGoal = createContext<
  ((target: DirectorGoalFocus, trigger: HTMLElement) => void) | null
>(null);

export const ProjectChatLayout = createContext<{
  narrow: boolean;
  open: boolean;
  show: () => void;
  close: () => void;
  restoreFocus: () => void;
} | null>(null);
