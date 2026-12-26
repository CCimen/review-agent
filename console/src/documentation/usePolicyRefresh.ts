import { type QueryClient, useQueryClient } from "@tanstack/react-query";
import type { components } from "../api.generated";

export type OwnershipPreview = components["schemas"]["OwnershipDocumentationPreview"];

export function refreshPolicyLists(client: QueryClient) {
  return Promise.all([
    "team-documentation",
    "repository-documentation",
    "team-repositories",
    "repositories",
    "teams",
    "team",
    "audit",
    "me",
  ].map((key) => client.invalidateQueries({ queryKey: [key] })));
}

export function usePolicyRefresh() {
  const client = useQueryClient();
  return (completed?: OwnershipPreview) =>
    Promise.all([
      // A receipt closes its own preview. Other open previews still need
      // to reflect the new owner or policy.
      client.invalidateQueries({
        queryKey: ["ownership-documentation"],
        predicate: ({ queryKey: [, repo, team] }) =>
          !completed || repo !== completed.repository_id || team !== completed.destination_team_id,
      }),
      refreshPolicyLists(client),
    ]);
}
