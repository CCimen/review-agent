import { Button } from "@astryxdesign/core/Button";
import { Code } from "@astryxdesign/core/CodeBlock";
import { Grid, GridSpan } from "@astryxdesign/core/Grid";
import { HStack, StackItem, VStack } from "@astryxdesign/core/Layout";
import { NumberInput } from "@astryxdesign/core/NumberInput";
import { Selector } from "@astryxdesign/core/Selector";
import { List, ListItem } from "@astryxdesign/core/List";
import {
  Table,
  pixel,
  proportional,
  type TableColumn,
} from "@astryxdesign/core/Table";
import { Tab, TabList } from "@astryxdesign/core/TabList";
import { Heading, Text } from "@astryxdesign/core/Text";
import { TextInput } from "@astryxdesign/core/TextInput";
import { useQuery } from "@tanstack/react-query";
import type { InputHTMLAttributes, Ref } from "react";
import { useEffect, useLayoutEffect, useRef } from "react";
import { useLocation, useSearchParams } from "react-router-dom";
import { useOverview, useRequestFilters } from "./activityQueries";
import type { HistoryItem, HistoryPage } from "./api";
import { read } from "./api";
import { ReviewPurposeFilter, reviewPurposeLabel } from "./reviewPurpose";
import {
  ReviewProgress,
  ReviewResult,
  ReviewState,
} from "./reviewProgress";
import { ReviewUsageSummary } from "./reviewUsage";
import { ScopedLink as Link, ScopedAnchor, useScope } from "./scope";
import {
  Empty,
  Freshness,
  Loading,
  Period,
  ResultsHeader,
  Stat,
  number,
  repositoryFilter,
  since,
  time,
} from "./ui";
import { useTableLayout } from "./useTableLayout";

export function ActivityTabs({ repositoryDraft }: { repositoryDraft?: string }) {
  const { pathname } = useLocation();
  const [params] = useSearchParams();
  const shared = new URLSearchParams();
  const current = params.get("repository") ?? "";
  const repository = repositoryFilter(repositoryDraft ?? current) ?? current;
  if (repository) shared.set("repository", repository);
  for (const key of ["pr_number", "status"]) {
    const value = params.get(key);
    if (value) shared.set(key, value);
  }
  const filters = shared.size ? `?${shared}` : "";
  const value = pathname.startsWith("/history")
    ? "/history"
    : pathname === "/overview"
      ? "/overview"
      : "/";
  return (
    <TabList
      aria-label="Activity views"
      value={value}
      // ScopedAnchor navigates; the current route owns the selected tab.
      onChange={() => {}}
      hasDivider
    >
      <Tab value="/" href={`/${filters}`} as={ScopedAnchor} label="Requests" />
      <Tab
        value="/history"
        href={`/history${filters}`}
        as={ScopedAnchor}
        label="Pull requests"
      />
      <Tab
        value="/overview"
        href="/overview"
        as={ScopedAnchor}
        label="Statistics"
      />
    </TabList>
  );
}

export function RequestFilters({
  filters,
  compact,
  items,
}: {
  filters: ReturnType<typeof useRequestFilters>;
  compact: boolean;
  items?: HistoryItem[];
}) {
  const { params, purpose, status, period, update, filtered, repository } =
    filters;
  const pr = params.get("pr_number");
  const search = useRef<HTMLInputElement>(null);
  const incomplete = repositoryFilter(repository.draft) === null;
  return (
    <VStack gap={3}>
      <Grid
        columns={{ minWidth: 136, max: compact ? 4 : 5, repeat: "fit" }}
        gap={3}
        align={incomplete ? "start" : "end"}
      >
        <Period period={period} change={(value) => update({ days: value })} />
        <ReviewPurposeFilter
          value={purpose}
          onChange={(value) => update({ purpose: value })}
        />
        <Selector
          label="Review state"
          presentation="adaptive"
          options={[
            { value: "all", label: "All requests" },
            { value: "active", label: "Active now" },
            { value: "published", label: "Published" },
            { value: "failed", label: "Failed" },
            { value: "latest_failed", label: "Latest failures" },
            { value: "superseded", label: "Superseded" },
          ]}
          value={status}
          onChange={(value) => update({ status: value })}
        />
        <NumberInput
          isIntegerOnly
          label="PR number"
          min={1}
          max={2147483647}
          hasClear
          width="100%"
          placeholder="Any"
          value={pr ? Number(pr) : null}
          onChange={(value) =>
            update(
              { pr_number: value === null ? "" : String(value) },
              { replace: true },
            )
          }
        />
        <GridSpan columns={compact ? "full" : 1}>
          <StackItem>
            <TextInput
              label="Repository"
              ref={search}
              startIcon="search"
              hasClear
              width="100%"
              placeholder="owner/repository"
              value={repository.draft}
              onChange={repository.setDraft}
              onEnter={repository.flush}
              {...({
                maxLength: 200,
                list: "activity-repository-options",
                "aria-details": incomplete ? "repository-hint" : undefined,
              } satisfies InputHTMLAttributes<HTMLInputElement>)}
            />
            {incomplete && (
              <Text id="repository-hint" type="supporting" role="status">
                Enter owner/repository or clear the field.
              </Text>
            )}
          </StackItem>
        </GridSpan>
      </Grid>
      <datalist id="activity-repository-options">
        {[...new Set(items?.map((item) => item.repository))].map((name) => (
          <option key={name} value={name} />
        ))}
      </datalist>
      {filtered && (
        <HStack gap={3} wrap="wrap" align="center">
          <Button
            label="Clear filters"
            variant="ghost"
            onClick={() => {
              repository.setDraft("");
              update({
                status: "",
                repository: "",
                pr_number: "",
                purpose: "",
              });
              search.current?.focus();
            }}
          />
          {status === "active" && (
            <Text type="supporting">
              Active requests include work started before this period.
            </Text>
          )}
        </HStack>
      )}
    </VStack>
  );
}

function jobAttempts(item: HistoryItem) {
  return item.max_attempts === null
    ? "—"
    : `${item.attempt_count} of ${item.max_attempts}`;
}

function LastActivity({ item }: { item: HistoryItem }) {
  return (
    <time dateTime={item.last_heartbeat_at} title={time(item.last_heartbeat_at)}>
      {since(item.last_heartbeat_at)}
    </time>
  );
}

type RequestLinkProps = { item: HistoryItem; to: string };

function RequestLink({
  item,
  to,
  ref,
}: RequestLinkProps & { ref?: Ref<HTMLAnchorElement> }) {
  return (
    <Link id={`review-request-${item.id}`} to={to} ref={ref}>
      <Text color="inherit" wordBreak="break-word">
        {item.repository} #{item.pr_number}
      </Text>
    </Link>
  );
}

function RequestRow({ item, to }: RequestLinkProps) {
  const link = useRef<HTMLAnchorElement>(null);
  return (
    <ListItem
      interactiveRef={link}
      label={
        <VStack as="span">
          <RequestLink item={item} to={to} ref={link} />
        </VStack>
      }
      description={
        <VStack gap={1}>
          <ReviewResult item={item} />
          <Text type="supporting">
            {reviewPurposeLabel(item.purpose)} · Request #{item.id} ·{" "}
            {item.head_sha.slice(0, 8)}
          </Text>
          <Text type="supporting">Started {time(item.started_at)}</Text>
          <Text type="supporting">
            {item.max_attempts !== null &&
              `Job attempts: ${jobAttempts(item)} · `}
            Last activity <LastActivity item={item} />
          </Text>
        </VStack>
      }
    />
  );
}

export function ActivityPage() {
  const scope = useScope();
  const filters = useRequestFilters();
  const { params, period, purpose, queryParams, results } = filters;
  // The seven laptop columns need 870px. Split state and progress
  // once both can fit alongside the request and its timestamps.
  const { ref, compact, condensed } = useTableLayout(880, 1100);
  useEffect(() => {
    document.title = "Review Agent · Activity";
  }, []);
  const query = useQuery({
    queryKey: ["activity", queryParams, "scoped", scope.key],
    queryFn: ({ signal }) =>
      read<HistoryPage>(scope.path(`/api/history?${queryParams}`), signal),
  });
  // A layout switch replaces the anchor. A poll can remove it altogether
  // without a blur event, in which case there is no focus to restore.
  const focusedLink = useRef("");
  useLayoutEffect(() => {
    if (!focusedLink.current) return;
    const link = document.getElementById(focusedLink.current);
    if (!link) focusedLink.current = "";
    else if (document.activeElement === document.body) link.focus();
  }, [compact, query.data?.items]);
  const overview = useOverview(period, purpose);
  const data = overview.data;
  const columns: TableColumn<HistoryItem>[] = [
    {
      key: "repository",
      header: "Pull request",
      width: proportional(3, { minWidth: 198 }),
      renderCell: (item) => (
        <VStack gap={0}>
          <RequestLink item={item} to={`/history/${item.id}?${params}`} />
          <Text type="supporting" color="secondary">
            {reviewPurposeLabel(item.purpose)} · Request #{item.id}
          </Text>
          <Text type="supporting">
            Started {time(item.started_at)}
          </Text>
          {item.recovered ? (
            <Text type="supporting">Recovered: a later review published</Text>
          ) : null}
        </VStack>
      ),
    },
    {
      key: "state",
      header: "State",
      width: condensed ? proportional(2, { minWidth: 132 }) : pixel(118),
      renderCell: (item) => (
        <VStack gap={1}>
          <ReviewState item={item} />
          {condensed && <ReviewProgress item={item} />}
        </VStack>
      ),
    },
    {
      key: "phase",
      header: "Progress",
      width: proportional(2, { minWidth: 140 }),
      renderCell: (item) => <ReviewProgress item={item} />,
    },
    {
      key: "head_sha",
      header: "Commit",
      width: pixel(100),
      renderCell: (item) => (
        <abbr title={item.head_sha}>
          <Code>{item.head_sha.slice(0, 8)}</Code>
        </abbr>
      ),
    },
    {
      key: "findings_count",
      header: "Findings",
      align: "end",
      width: pixel(80),
      renderCell: (item) =>
        item.posted_at !== null ? (item.findings_count ?? "—") : "—",
    },
    {
      key: "attempt_count",
      header: "Job attempts",
      align: "end",
      width: pixel(112),
      renderCell: jobAttempts,
    },
    {
      key: "usage",
      header: "Recorded tokens",
      width: proportional(2, { minWidth: 132 }),
      renderCell: (item) => <ReviewUsageSummary usage={item.usage} />,
    },
    {
      key: "last_heartbeat_at",
      header: "Last activity",
      width: pixel(116),
      renderCell: (item) => <LastActivity item={item} />,
    },
  ];
  return (
    <VStack gap={4} ref={ref}>
      <Heading level={1}>Activity</Heading>
      <ActivityTabs repositoryDraft={filters.repository.draft} />
      {/* Once the request has failed with nothing cached, a shimmering tile
          promises a figure that is not coming. */}
      {overview.isError && !data ? null : (
        <Grid gap={4} columns={{ minWidth: 134, max: 4, repeat: "fit" }}>
          <Stat
            label="Active requests"
            value={data?.active_requests}
            hint="All periods"
          />
          <Stat
            label="Published"
            value={data?.window.published_reviews}
            hint={
              "days" in period ? `Last ${period.days} days` : "Selected period"
            }
          />
          <Stat
            label="Failed"
            value={data?.window.failed_requests}
            hint="Includes recovered requests"
            attention={(data?.window.failed_requests ?? 0) > 0}
          />
          {data?.live_review_workers != null ? (
            <Stat
              label="Workers online"
              value={data.live_review_workers}
              hint={`${data.review_capacity} review slots`}
            />
          ) : null}
        </Grid>
      )}
      {data &&
        (params.get("repository") ||
          params.get("pr_number") ||
          filters.status !== "all") && (
          <Text type="supporting">
            Totals cover {scope.team?.name ?? scope.allTeamsLabel.toLowerCase()}{" "}
            for the selected purpose. Repository, PR number and state filter
            only the list below.
          </Text>
        )}
      <Freshness query={overview} quiet />
      <VStack gap={4}>
        <RequestFilters
          filters={filters}
          compact={compact}
          items={query.data?.items}
        />
        <VStack
          gap={3}
          tabIndex={-1}
          ref={results}
          role="region"
          aria-label="Request results"
          onFocusCapture={({ target }) => {
            focusedLink.current =
              target instanceof HTMLAnchorElement ? target.id : "";
          }}
          onBlurCapture={() => {
            focusedLink.current = "";
          }}
        >
          <ResultsHeader query={query}>
            {!!query.data?.items.length && (
              <HStack gap={3} wrap="wrap" vAlign="center">
                <Heading level={2}>
                  {params.has("before_id") ? "Older requests" : "Review requests"}
                </Heading>
                <Text type="supporting" role="status">
                  Showing {query.data.items.length} of {number.format(query.data.total)}
                </Text>
              </HStack>
            )}
          </ResultsHeader>
          {query.isPending && (
            <Loading label="Loading review requests" rows={8} />
          )}
          {query.data &&
            (query.data.items.length ? (
              compact ? (
                <List aria-label="Review requests" hasDividers>
                  {query.data.items.map((item) => (
                    <RequestRow
                      key={item.id}
                      item={item}
                      to={`/history/${item.id}?${params}`}
                    />
                  ))}
                </List>
              ) : (
                <Table
                  aria-label="Review requests"
                  data={query.data.items}
                  columns={
                    condensed
                      ? columns.filter((column) => column.key !== "phase")
                      : columns
                  }
                  idKey="id"
                  density="balanced"
                  dividers="rows"
                  hasHover
                  verticalAlign="top"
                />
              )
            ) : (
              <RequestEmpty filters={filters} noun="requests" />
            ))}
          {query.data && (
            <RequestPagination
              filters={filters}
              next={query.data.next_cursor}
              noun="requests"
            />
          )}
        </VStack>
      </VStack>
    </VStack>
  );
}

type RequestListProps = {
  filters: ReturnType<typeof useRequestFilters>;
  noun: "requests" | "pull requests";
};

export function RequestEmpty({ filters, noun }: RequestListProps) {
  const older = filters.params.has("before_id");
  return (
    <Empty
      title={
        older
          ? `No older ${noun}`
          : filters.filtered
            ? `No matching ${noun}`
            : `No ${noun} in this period`
      }
    >
      {older
        ? "Return to the newest results to see recent reviews."
        : filters.filtered
          ? "Try a different reporting period or clear the filters above."
          : "Select a different reporting period above."}
    </Empty>
  );
}

export function RequestPagination({
  filters,
  next,
  noun,
}: RequestListProps & { next: number | null }) {
  const older = filters.params.has("before_id");
  if (!older && next === null) return null;
  return (
    <HStack gap={3} justify="between" wrap="wrap" align="center">
      <Button
        label={`Newest ${noun}`}
        isDisabled={!older}
        onClick={() => filters.showPage(null)}
      />
      <Text type="supporting">Up to 50 per page</Text>
      <Button
        label={`Older ${noun}`}
        isDisabled={next === null}
        onClick={() => filters.showPage(next)}
      />
    </HStack>
  );
}
