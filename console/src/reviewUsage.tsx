import { VStack } from "@astryxdesign/core/Layout";
import { Text } from "@astryxdesign/core/Text";
import type { HistoryItem } from "./api";
import { number } from "./ui";

type ReviewUsage = HistoryItem["usage"];

const tokens = (value: number | null) =>
  value === null ? "Not reported" : number.format(value);

/** Usage counts attempts across jobs, including both parts and retries. */
export function ReviewUsageSummary({
  usage,
  details = false,
}: {
  usage: ReviewUsage;
  details?: boolean;
}) {
  const { reported_attempts: reported, started_attempts: started } = usage;
  const partial = reported < started;
  return (
    <VStack gap={1}>
      <Text hasTabularNumbers>
        {usage.total_tokens === null
          ? details ? "Not reported" : "Tokens not reported"
          : `${tokens(usage.total_tokens)} ${details ? "total" : "tokens"}`}
      </Text>
      {details &&
      (usage.prompt_tokens !== null || usage.completion_tokens !== null) ? (
        <Text type="supporting" hasTabularNumbers>
          {tokens(usage.prompt_tokens)} prompt · {tokens(usage.completion_tokens)} completion
        </Text>
      ) : null}
      {started > 0 && (details || partial) ? (
        <Text type="supporting" color="secondary" hasTabularNumbers>
          {partial && reported > 0 && "Partial · "}
          {number.format(reported)} of {number.format(started)} attempts reported
          {details && started > 1 && " across all jobs"}
        </Text>
      ) : null}
    </VStack>
  );
}
