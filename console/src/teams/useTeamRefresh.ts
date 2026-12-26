import { useQueryClient } from "@tanstack/react-query";

export function useTeamRefresh() {
  const client = useQueryClient();
  return (resetKey?: readonly unknown[]) => {
    // Invalidation alone can reuse an initial read started before the write.
    if (resetKey) void client.resetQueries({ queryKey: resetKey });
    return Promise.all(
      [
        "access",
        "teams",
        "team",
        "team-members",
        "team-repositories",
        "repository-requests",
        "audit",
        "me",
        "repositories",
        "overview",
      ].map((name) => client.invalidateQueries({ queryKey: [name] })),
    );
  };
}
