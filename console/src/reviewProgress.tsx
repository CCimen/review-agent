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
function incompleteCodeCoverage(item: HistoryItem) {
  return item.purpose === "code" && item.coverage.state !== "complete";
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
    return "Incomplete";
  if (item.state === "publishing" && item.next_attempt_at)
    return "Waiting to publish";
  return stateLabels[item.state];
}

/** What the state column cannot already say.
 *
 *  Four of the eight states had a progress cell that only re-worded the state
 *  beside it — "Superseded" next to "A newer request or commit replaced this
 *  review" — and those four are the states most rows settle in, so a table of
 *  fifty requests carried fifty sentences that added nothing. A transient
 *  state says what it is waiting on, a failure says its cause, an incomplete
 *  review says how incomplete, and the rest say nothing. */
export function ReviewProgress({ item }: { item: HistoryItem }) {
  let detail: string | null;
  switch (item.state) {
    case "queued":
      detail = item.quota_wait_until
        ? "Waiting for account quota"
        : item.next_attempt_at
          ? "Review attempt scheduled"
          : "Waiting for a worker";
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
      detail =
        !incompleteCodeCoverage(item)
          ? null
          : item.coverage.changed_files_reported === null
            ? "Coverage was not established"
            : `Complete diffs for ${item.coverage.changed_paths_with_complete_diff} of ${item.coverage.changed_files_reported} changed files`;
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

export function ReviewResult({ item }: { item: HistoryItem }) {
  return (
    <VStack gap={1}>
      <HStack gap={2} vAlign="center">
        <StatusDot
          variant={reviewStateTone(item)}
          label={reviewStateLabel(item)}
          aria-hidden="true"
        />
        <Text>{reviewStateLabel(item)}</Text>
      </HStack>
      {item.posted_at !== null ? (
        <Text type="supporting">
          {item.findings_count === null
            ? "Unknown"
            : number.format(item.findings_count)}{" "}
          finding{item.findings_count === 1 ? "" : "s"}
        </Text>
      ) : null}
      <ReviewProgress item={item} />
      {item.recovered && (
        <Text type="supporting">Later review published</Text>
      )}
      <ReviewUsageSummary usage={item.usage} />
    </VStack>
  );
}
