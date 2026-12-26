import { useMemo } from "react";
import type { useInterruptedMoves } from "../documentation/RepositoryOwnership";

export type MoveTracker = ReturnType<typeof useInterruptedMoves>;

export function usePageMoves(tracker: MoveTracker, key: string) {
  // A tab or team role can change and then return to the same value.
  // An old confirmation cannot be reused, even if the list stayed mounted.
  const view = useMemo(() => Symbol(key), [key]);
  return { view, interruptedMoves: tracker?.(view) };
}
