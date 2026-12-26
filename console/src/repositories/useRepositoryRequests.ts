import { useQuery } from "@tanstack/react-query";
import { read, type RepositoryRequestPage } from "../api";
import { useScope } from "../scope";

export function useRepositoryRequests({
  teamId,
  status,
  before = null,
  enabled = true,
}: {
  teamId?: number;
  status: string;
  before?: number | null;
  enabled?: boolean;
}) {
  const scope = useScope();
  return useQuery({
    queryKey: ["repository-requests", teamId, status, before, "scoped", scope.key],
    queryFn: ({ signal }) => {
      // Only a team's own request list filters by team. The approval queue
      // and its pending count stay global even with a workspace selected.
      const params = new URLSearchParams();
      if (status) params.set("status", status);
      if (before) params.set("before_id", String(before));
      if (teamId !== undefined) params.set("team_id", String(teamId));
      return read<RepositoryRequestPage>(`/api/repository-requests?${params}`, signal);
    },
    enabled,
  });
}
