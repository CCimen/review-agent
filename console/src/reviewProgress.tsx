import { HStack, VStack } from "@astryxdesign/core/Layout";
import { Text } from "@astryxdesign/core/Text";
import type { HistoryItem } from "./api";
import { StatusDot } from "@astryxdesign/core/StatusDot";
import { ReviewUsageSummary } from "./reviewUsage";
import { failureSentence, number, time } from "./ui";

const stateLabels: Record<HistoryItem["state"], string> = {
  queued: "Waiting",
  running: "Reviewing",
  publishing: "Publishing",
  stalled: "Waiting for recovery",
  published: "Published",
  failed: "Failed",
  superseded: "Superseded",
};

const phaseLabels: Record<string, string> = {
  accepted: "Starting review",
  fetching_pr: "Fetching pull request",
  collecting_diff: "Reading changes",
  reviewing: "Reviewing code",
  rendering: "Preparing the result",
  publishing: "Preparing publication",
};

// Documentation evidence describes the selected scope independently of code diffs.
export function incompleteCodeCoverage(item: HistoryItem) {
  return item.purpose === "code" && item.coverage.state !== "complete";
}

export function diffSummary(coverage: HistoryItem["coverage"]) {
  const {
    changed_files_reported: total,
    changed_files_registered: listed,
    changed_paths_with_complete_diff: diffs,
  } = coverage;
  const complete = `${number.format(diffs)} complete diff${diffs === 1 ? "" : "s"}`;
  if (total === null)
    return listed ? `Changed file count unknown. ${complete}` : "Changed file count unknown";

  const files = `${number.format(total)} changed file${total === 1 ? "" : "s"}`;
  if (listed < total)
    return `${number.format(listed)} of ${files} listed. ${complete} available.`;
  if (!coverage.registration_complete)
    return `File list unconfirmed. ${files} reported. ${complete}`;
  if (coverage.state === "complete") return `${files} listed. ${complete} available.`;
  return `Complete diffs for ${number.format(diffs)} of ${files}`;
}

export function findingCountLabel(item: HistoryItem) {
  const count = item.findings_count;
  if (count === null) return "Finding count unknown";
  if (count === 0 && incompleteCodeCoverage(item)) return "0 findings reported";
  return `${number.format(count)} finding${count === 1 ? "" : "s"}`;
}

/** The status dot hue for a request, shared by every place a state is named
 *  so a list row and the reader agree on what "Incomplete" looks like. */
export function reviewStateTone(
  item: HistoryItem,
): "success" | "warning" | "error" | "accent" | "neutral" {
  if (item.state === "published")
    return incompleteCodeCoverage(item) ? "warning" : "success";
  if (item.state === "stalled") return "warning";
  if (item.state === "failed") return "error";
  if (item.state === "running" || item.state === "publishing") return "accent";
  return "neutral";
}

export function reviewStateLabel(item: HistoryItem): string {
  if (item.state === "published" && incompleteCodeCoverage(item))
    return item.coverage.state === "unknown"
      ? "Published · Coverage unknown"
      : "Published · Incomplete coverage";
  if (item.state === "publishing" && item.next_attempt_at)
    return "Waiting to publish";
  return stateLabels[item.state];
}

/** Only show progress beyond the state label when the cause is known. */
export function ReviewProgress({ item }: { item: HistoryItem }) {
  let detail: string | null;
  switch (item.state) {
    case "queued":
      if (item.model_connection_paused)
        return <Text type="supporting">The model connection is paused.</Text>;
      detail = item.quota_wait_until
        ? "Waiting for account quota"
        : item.next_attempt_at
          ? "Review attempt scheduled"
          : null;
      break;
    case "running":
      detail =
        item.phase === "reviewing" && item.purpose === "documentation"
          ? "Reviewing documentation"
          : (phaseLabels[item.phase] ?? "Review in progress");
      break;
    case "publishing":
      detail = item.publication_failure_code
        ? "Publication retry scheduled"
        : "Delivering the result to GitHub";
      break;
    case "stalled":
      detail = "Worker lease expired. Waiting for recovery.";
      break;
    case "failed":
      detail = failureSentence(item.failure_code ?? "");
      break;
    case "superseded":
      detail = null;
      break;
    case "published":
      detail = incompleteCodeCoverage(item) ? diffSummary(item.coverage) : null;
      break;
  }
  return (
    <VStack gap={1}>
      {detail ? <Text type="supporting">{detail}</Text> : null}
      {item.quota_wait_until ? (
        <Text type="supporting">
          The next quota check is due {time(item.quota_wait_until)}. Work
          resumes after the provider confirms quota is available.
        </Text>
      ) : null}
      {item.next_attempt_at &&
      (!item.quota_wait_until ||
        Date.parse(item.next_attempt_at) >
          Date.parse(item.quota_wait_until)) ? (
        <Text type="supporting">
          Next attempt due: {time(item.next_attempt_at)}
        </Text>
      ) : null}
    </VStack>
  );
}

export function ReviewState({ item }: { item: HistoryItem }) {
  return (
    <HStack gap={2} vAlign="center">
      <StatusDot
        variant={reviewStateTone(item)}
        label={reviewStateLabel(item)}
        aria-hidden="true"
      />
      <Text>{reviewStateLabel(item)}</Text>
    </HStack>
  );
}

export function ReviewResult({
  item,
  showUsage = true,
}: {
  item: HistoryItem;
  showUsage?: boolean;
}) {
  return (
    <VStack gap={1}>
      <ReviewState item={item} />
      {item.posted_at !== null && (
        <Text type="supporting">{findingCountLabel(item)}</Text>
      )}
      <ReviewProgress item={item} />
      {item.recovered && (
        <Text type="supporting">Later review published</Text>
      )}
      {showUsage && <ReviewUsageSummary usage={item.usage} />}
    </VStack>
  );
}
