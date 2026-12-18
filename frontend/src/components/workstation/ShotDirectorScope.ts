import { createContext } from "react";
import type { ShotLite } from "../../features/shots/api";

export type ShotDirectorScope = {
  shot: ShotLite;
  dirty: boolean;
  onApplied: () => void;
};

export const SetShotDirectorScope = createContext<
  ((scope: ShotDirectorScope | null) => void) | null
>(null);
