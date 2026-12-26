import { useQueryClient } from "@tanstack/react-query";
import type { components } from "../api.generated";
import { routeIdKey } from "../scope";

export type Connection = components["schemas"]["ModelConnection"];

export const stateNames: Record<Connection["state"], string> = {
  enabled: "Enabled",
  disabled: "Paused",
  authenticating: "Login in progress",
  needs_attention: "Needs attention",
  retired: "Retired",
};

export const pauseEffect =
  "Running jobs can finish. Queued jobs, including the final job of a split review, wait until this connection is enabled.";

export function useConnectionRefresh() {
  const client = useQueryClient();
  return () =>
    Promise.all(
      [
        "model-connections",
        "team-model-policy",
        "model-login",
        "model-runtime",
        "model-quota",
        "audit",
      ].map((key) => client.invalidateQueries({ queryKey: [key] })),
    );
}

export function connectionKey(id: string | undefined, scope: string) {
  return ["model-connections", "detail", routeIdKey(id), "scoped", scope];
}
