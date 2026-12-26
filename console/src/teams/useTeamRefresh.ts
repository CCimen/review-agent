import { useQueryClient } from "@tanstack/react-query";

export function useTeamRefresh(waitFor: "all" | "membership" = "all") {
  const client = useQueryClient();
  return (resetKey?: readonly unknown[]) => {
    // Invalidation alone can reuse an initial read started before the write.
    if (resetKey) void client.resetQueries({ queryKey: resetKey });
    const invalidate = (name: string) => client.invalidateQueries({ queryKey: [name] });
    const membership = ["me", "team", "team-members"].map(invalidate);
    // Refresh all consumers, but a slow dashboard must not lock member edits.
    const related = [
      "access",
      "teams",
      "team-repositories",
      "repository-requests",
      "audit",
      "repositories",
      "overview",
    ].map(invalidate);
    return Promise.all(waitFor === "membership" ? membership : [...membership, ...related]);
  };
}
