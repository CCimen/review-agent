import { Button } from "@astryxdesign/core/Button";
import { HStack, VStack } from "@astryxdesign/core/Layout";
import {
  Table,
  pixel,
  proportional,
  type TableColumn,
} from "@astryxdesign/core/Table";
import { Heading, Text } from "@astryxdesign/core/Text";
import { useQuery } from "@tanstack/react-query";
import { useEffect, useRef } from "react";
import { useLocation, useNavigationType } from "react-router-dom";
import { isTemporaryFailure, read } from "../api";
import type { components } from "../api.generated";
import { reviewPurposeLabel, selectedReviewPurpose } from "../reviewPurpose";
import { ScopedAnchor, ScopedLink as Link, useScope } from "../scope";
import { Empty, ExternalLink, Loading, number, useFilters } from "../ui";
import { useTableLayout } from "../useTableLayout";
import { UsageRefresh } from "./UsageRefresh";

type View = "requests" | "unmatched";
type UsageRequest = components["schemas"]["UsageRequest"];
type Grant = components["schemas"]["UnmatchedGrant"];

const source = {
  manual: "Manual request",
  automatic: "Automatic",
  check_rerun: "Check rerun",
  unknown: "Unknown trigger",
};
const status = {
  running: "In progress",
  completed: "Completed",
  failed: "Failed",
  superseded: "Superseded",
};
const utcDate = new Intl.DateTimeFormat(undefined, {
  dateStyle: "medium",
  timeZone: "UTC",
});
const utcTime = new Intl.DateTimeFormat(undefined, {
  timeStyle: "medium",
  timeZone: "UTC",
});

function timestamp(value: string) {
  const instant = new Date(value);
  return `${utcDate.format(instant)} · ${utcTime.format(instant)} UTC`;
}

function UsageTime({ value, compact }: { value: string; compact: boolean }) {
  if (compact) return <time dateTime={value}>{timestamp(value)}</time>;
  const instant = new Date(value);
  return (
    <time dateTime={value}>
      <VStack as="span" gap={1}>
        <Text>{utcDate.format(instant)}</Text>
        <Text type="supporting" hasTabularNumbers>
          {utcTime.format(instant)} UTC
        </Text>
      </VStack>
    </time>
  );
}

function RequestSubject({ item }: { item: UsageRequest }) {
  const pr = `https://github.com/${item.repository}/pull/${item.pr_number}`;
  return (
    <VStack gap={1}>
      <Link to={`/history/${item.id}`}>
        <Text color="inherit" wordBreak="break-word">
          {item.repository} #{item.pr_number}
        </Text>
      </Link>
      <Text type="supporting">
        {reviewPurposeLabel(item.purpose)} · Request #{item.id}
      </Text>
      <ExternalLink
        href={
          item.trigger_comment_id
            ? `${pr}#issuecomment-${item.trigger_comment_id}`
            : pr
        }
      >
        {item.trigger_comment_id ? "GitHub comment" : "GitHub PR"}
      </ExternalLink>
    </VStack>
  );
}

function Origin({ item }: { item: UsageRequest }) {
  return (
    <VStack gap={1}>
      <Text wordBreak="break-word">{item.requester ?? "Unknown login"}</Text>
      <Text type="supporting">
        {source[item.trigger_kind]}
        {item.promoted && " · Later promoted"}
      </Text>
    </VStack>
  );
}

function Tokens({ item }: { item: UsageRequest }) {
  return (
    <VStack gap={1}>
      {item.total_tokens === null ? (
        <Text>Tokens not recorded</Text>
      ) : (
        <Text hasTabularNumbers>{number.format(item.total_tokens)} tokens</Text>
      )}
      <Text type="supporting">
        {item.started_attempts
          ? `${item.reported_attempts} of ${item.started_attempts} ${item.started_attempts === 1 ? "attempt" : "attempts"} reported`
          : "No job attempts"}
      </Text>
    </VStack>
  );
}

function RequestLog({
  items,
  compact,
}: {
  items: UsageRequest[];
  compact: boolean;
}) {
  const started = (item: UsageRequest) => (
    <UsageTime value={item.started_at} compact={compact} />
  );
  const columns: TableColumn<UsageRequest>[] = [
    {
      key: "id",
      header: "Review request",
      width: proportional(3, { minWidth: 240 }),
      renderCell: (item) => (
        <VStack gap={2}>
          <RequestSubject item={item} />
          {compact && (
            <>
              <Origin item={item} />
              <Text>
                {started(item)} · {status[item.run_status]}
              </Text>
              <Tokens item={item} />
            </>
          )}
        </VStack>
      ),
    },
    {
      key: "requester",
      header: "Recorded login",
      width: proportional(2, { minWidth: 160 }),
      renderCell: (item) => <Origin item={item} />,
    },
    {
      key: "started_at",
      header: "Started",
      width: pixel(190),
      renderCell: started,
    },
    {
      key: "run_status",
      header: "Run status",
      width: pixel(120),
      renderCell: (item) => status[item.run_status],
    },
    {
      key: "total_tokens",
      header: "Recorded tokens",
      width: pixel(174),
      renderCell: (item) => <Tokens item={item} />,
    },
  ];
  return (
    <Table
      aria-label="Review starts"
      data={items}
      idKey="id"
      columns={compact ? columns.slice(0, 1) : columns}
      dividers="rows"
      verticalAlign="top"
      hasHover
    />
  );
}

function GrantList({
  items,
  compact,
  end,
  sort,
}: {
  items: Grant[];
  compact: boolean;
  end: string;
  sort: string;
}) {
  const granted = (grant: Grant) => (
    <UsageTime value={grant.granted_at} compact={compact} />
  );
  const columns: TableColumn<Grant>[] = [
    {
      key: "requester",
      header: "GitHub login",
      width: proportional(1, { minWidth: 210 }),
      renderCell: (grant) => (
        <VStack gap={1}>
          <Link
            to={`/usage?${new URLSearchParams({ view: "requests", requester: grant.requester, repository: grant.repository, start: grant.checked_since, end, sort })}`}
          >
            <Text color="inherit" wordBreak="break-word">
              {grant.requester}
            </Text>
          </Link>
          {compact && (
            <>
              <Text wordBreak="break-word">{grant.repository}</Text>
              <Text type="supporting">Granted {granted(grant)}</Text>
            </>
          )}
        </VStack>
      ),
    },
    {
      key: "repository",
      header: "Repository",
      width: proportional(2, { minWidth: 290 }),
      renderCell: (grant) => (
        <Text wordBreak="break-word">{grant.repository}</Text>
      ),
    },
    {
      key: "granted_at",
      header: "Access granted",
      width: pixel(235),
      renderCell: granted,
    },
  ];
  return (
    <Table
      aria-label="Grants without matching manual starts"
      data={items}
      idKey="key"
      columns={compact ? columns.slice(0, 1) : columns}
      dividers="rows"
      verticalAlign="top"
      hasHover
    />
  );
}

export function UsageDetails({ view }: { view: View }) {
  const scope = useScope();
  const { params, period } = useFilters();
  const { ref, compact } = useTableLayout(900);
  const heading = useRef<HTMLHeadingElement>(null);
  const { key } = useLocation();
  const navigation = useNavigationType();
  const title = view === "requests" ? "Request log" : "Grant follow-up";
  useEffect(() => {
    document.title = `Review Agent · ${title}`;
    if (navigation === "PUSH") heading.current?.focus();
  }, [key, navigation, title]);
  const purpose = selectedReviewPurpose(params.get("purpose"));
  const repository = params.get("repository");
  const requester = params.get("requester");
  const cursor = params.get("cursor");
  const filters = new URLSearchParams(period);
  if (purpose) filters.set("purpose", purpose);
  if (repository) filters.set("repository", repository);
  if (requester) filters.set("requester", requester);
  const request = new URLSearchParams(filters);
  if (cursor) request.set("cursor", cursor);
  const query = useQuery({
    queryKey: ["usage", view, request.toString(), "scoped", scope.key],
    queryFn: async ({ signal }) => {
      const url = scope.path(`/api/usage/${view}?${request}`);
      return view === "requests"
        ? ({
            view,
            ...(await read<components["schemas"]["UsageRequestPage"]>(
              url,
              signal,
            )),
          } as const)
        : ({
            view,
            ...(await read<components["schemas"]["UnmatchedGrantPage"]>(
              url,
              signal,
            )),
          } as const);
    },
    refetchInterval: false,
  });
  const data =
    query.isError && !isTemporaryFailure(query.error) ? undefined : query.data;
  // Detail pages have a fixed order. Only navigation needs the ranking sort.
  const sort = params.get("sort") || "requests";
  const links = new URLSearchParams(filters);
  links.set("sort", sort);
  function pageHref(next?: string) {
    const link = new URLSearchParams(links);
    link.set("view", view);
    if (data) {
      link.delete("days");
      link.set("start", data.window_start);
      link.set("end", data.window_end);
    }
    if (next) link.set("cursor", next);
    return `/usage?${link}`;
  }
  return (
    <VStack gap={5} ref={ref}>
      <VStack gap={2}>
        <HStack gap={3} hAlign="between" vAlign="center" wrap="wrap">
          <Heading level={1} tabIndex={-1} ref={heading}>
            {title}
          </Heading>
          <Link
            state={{ focusUsageTab: true }}
            to={`/usage?${links}&dimension=${requester ? "repository" : "requester"}`}
          >
            Usage breakdown
          </Link>
        </HStack>
        <Text as="p" color="secondary" wordBreak="break-word">
          {[
            scope.team?.name ?? scope.allTeamsLabel,
            repository,
            requester,
            purpose && reviewPurposeLabel(purpose),
            data &&
              `${timestamp(data.window_start)} until ${timestamp(data.window_end)}`,
          ]
            .filter(Boolean)
            .join(" · ")}
        </Text>
      </VStack>
      <VStack gap={2} maxWidth={760}>
        {view === "requests" ? (
          <Text as="p">
            Each row shows the original review start. An automatic event can
            have a login. Later commands can share a run, and retries contribute
            to its recorded tokens.
          </Text>
        ) : (
          <>
            <Heading level={2}>Grants with no matching manual start</Heading>
            <Text as="p">
              These current repository grants have no retained manual start
              under the same login during this period after access was granted.
              Select a login to see all starts since then in this period.
            </Text>
            <Text as="p" color="secondary">
              Only explicit grants are checked. Renamed accounts and shared runs
              can hide activity. GitHub writers can request reviews without a
              grant.
            </Text>
          </>
        )}
      </VStack>
      <UsageRefresh query={query} showingData={!!data} />
      {query.isPending && <Loading label={`Loading ${title}`} />}
      {data &&
        (data.items.length === 0 ? (
          <Empty
            title={
              cursor
                ? "No more results"
                : view === "requests"
                  ? "No matching starts"
                  : "No unmatched grants"
            }
          >
            {view === "requests"
              ? "Check the period and filters in Usage."
              : "Only current grants that overlap this period are checked."}
          </Empty>
        ) : data.view === "requests" ? (
          <RequestLog items={data.items} compact={compact} />
        ) : (
          <GrantList
            items={data.items}
            compact={compact}
            end={data.window_end}
            sort={sort}
          />
        ))}
      <HStack gap={3} wrap="wrap">
        {cursor && (
          <Button
            as={ScopedAnchor}
            href={pageHref()}
            label="First page"
            variant="secondary"
          />
        )}
        {data?.next_cursor && (
          <Button
            as={ScopedAnchor}
            href={pageHref(data.next_cursor)}
            label="Next page"
            variant="secondary"
          />
        )}
      </HStack>
    </VStack>
  );
}
