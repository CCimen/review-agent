import { useRef } from "react";
import { useQuery } from "@tanstack/react-query";
import { read, type Overview } from "./api";
import { selectedReviewPurpose } from "./reviewPurpose";
import { useScope } from "./scope";
import { useFilters, useLiveSearch, type ReportPeriod } from "./ui";

// Both lists require an exact owner/name. Empty clears the filter, null keeps it.
export function repositoryFilter(draft: string) {
  const value = draft.trim();
  return !value || /^[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+$/.test(value)
    ? value
    : null;
}

// Requests and grouped pull requests use the same search contract.
export function useRequestFilters() {
  const filters = useFilters();
  const { params, period } = filters;
  const repository = useLiveSearch(params.get("repository") ?? "", (draft) => {
    const value = repositoryFilter(draft);
    if (value !== null)
      filters.update({ repository: value }, { replace: true });
  });
  const purpose = selectedReviewPurpose(params.get("purpose"));
  const status = params.get("status") || "all";
  const query = new URLSearchParams({ ...period, status, limit: "50" });
  if (purpose) query.set("purpose", purpose);
  for (const key of ["repository", "pr_number", "before_id"]) {
    const value = params.get(key);
    if (value) query.set(key, value);
  }
  const filtered =
    !!purpose ||
    status !== "all" ||
    query.has("repository") ||
    query.has("pr_number");
  const results = useRef<HTMLDivElement>(null);
  function showPage(cursor: number | null) {
    filters.update({ before_id: cursor === null ? "" : String(cursor) });
    results.current?.focus();
    results.current?.scrollIntoView({ block: "start" });
  }
  return {
    ...filters,
    repository,
    purpose,
    status,
    filtered,
    results,
    showPage,
    queryParams: query.toString(),
  };
}

export function useOverview(period: ReportPeriod, purpose = "") {
  const scope = useScope();
  const query = new URLSearchParams(period);
  if (purpose) query.set("purpose", purpose);
  return useQuery({
    queryKey: ["overview", query.toString(), "scoped", scope.key],
    queryFn: ({ signal }) =>
      read<Overview>(scope.path(`/api/overview?${query}`), signal),
  });
}
