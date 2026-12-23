import { Button } from "@astryxdesign/core/Button";
import { Collapsible } from "@astryxdesign/core/Collapsible";
import { DateRangeInput } from "@astryxdesign/core/DateRangeInput";
import { Grid, GridSpan } from "@astryxdesign/core/Grid";
import { HStack, VStack } from "@astryxdesign/core/Layout";
import { Link } from "@astryxdesign/core/Link";
import { List, ListItem } from "@astryxdesign/core/List";
import { RadioList, RadioListItem } from "@astryxdesign/core/RadioList";
import { Selector } from "@astryxdesign/core/Selector";
import { Tab, TabList } from "@astryxdesign/core/TabList";
import { Token } from "@astryxdesign/core/Token";
import {
  Table,
  pixel,
  proportional,
  type TableColumn,
} from "@astryxdesign/core/Table";
import { Heading, Text } from "@astryxdesign/core/Text";
import { TextInput } from "@astryxdesign/core/TextInput";
import { useQuery } from "@tanstack/react-query";
import { RefreshCw } from "lucide-react";
import {
  useEffect,
  useRef,
  type RefObject,
  type InputHTMLAttributes,
} from "react";
import { Navigate, useLocation, useNavigationType } from "react-router-dom";
import type { UsageReport, UsageRow } from "./api";
import { read } from "./api";
import { ReviewPurposeFilter, selectedReviewPurpose } from "./reviewPurpose";
import { ScopedAnchor, isAdmin, useScope } from "./scope";
import {
  Empty,
  Freshness,
  Loading,
  Period,
  calendarFilter,
  rangeLabel,
  Prose,
  Stat,
  Unknown,
  number,
  useFilters,
  useLiveSearch,
} from "./ui";
import { useTableLayout } from "./useTableLayout";

const groupings = [
  { value: "team", label: "Teams", noun: "teams", column: "Team" },
  {
    value: "repository",
    label: "Repositories",
    noun: "repositories",
    column: "Repository",
  },
  {
    value: "requester",
    label: "GitHub users",
    noun: "GitHub users",
    column: "GitHub user",
  },
] as const;
const percent = new Intl.NumberFormat(undefined, {
  style: "percent",
  maximumFractionDigits: 1,
});
export const usageReset = {
  purpose: "",
  repository: "",
  requester: "",
  search: "",
  days: "30",
} as const;
const pageSize = 25;
const maxOffset = 10000;

function TokenReports({
  row,
  table = false,
}: {
  row: UsageRow | UsageReport["totals"];
  table?: boolean;
}) {
  function coverage(reports: number, total: number, unit: string) {
    const ratio = `${number.format(reports)} of ${number.format(total)} ${unit}${total === 1 ? "" : "s"}`;
    return "groups" in row
      ? `${ratio} (${percent.format(reports / total)})`
      : ratio;
  }

  return (
    <VStack as="span" gap={0.5}>
      <Text type="supporting" hasTabularNumbers>
        {row.started_attempts
          ? (table ? "" : "Tokens reported for ") +
            coverage(row.reported_attempts, row.started_attempts, "job attempt")
          : "No job attempts"}
      </Text>
      <Text type="supporting" hasTabularNumbers>
        {row.model_starts
          ? (table ? "" : "and ") +
            coverage(row.reported_model_starts, row.model_starts, "model start")
          : "No model starts recorded"}
      </Text>
    </VStack>
  );
}

function groupDetails(
  row: UsageRow | UsageReport["totals"],
  dimension?: UsageReport["dimension"],
) {
  const details = [];
  if (dimension !== "repository")
    details.push(
      `${number.format(row.repository_count)} ${row.repository_count === 1 ? "repository" : "repositories"}`,
    );
  if (dimension !== "requester")
    details.push(
      `${number.format(row.requester_count)} known GitHub ${row.requester_count === 1 ? "user" : "users"}`,
    );
  return details.join(" · ");
}

export function UsagePage() {
  return isAdmin(useScope().current.role) ? (
    <UsageContent />
  ) : (
    <Navigate to="/" replace />
  );
}

function UsageContent() {
  const scope = useScope();
  const { params, period, update } = useFilters();
  const { ref, compact, textScale } = useTableLayout(840);
  const dates = calendarFilter(period, update);
  const searchField = useRef<HTMLInputElement>(null);
  const purpose = selectedReviewPurpose(params.get("purpose"));
  const requested = params.get("dimension");
  const historical = requested === "admission_team";
  const tab = historical ? "team" : requested;
  const grouping = groupings.find((item) => item.value === tab) ?? groupings[1];
  const dimension = historical ? "admission_team" : grouping.value;
  const { state } = useLocation();
  const navigation = useNavigationType();
  const requestedSort = params.get("sort");
  const sort =
    requestedSort === "total_tokens" || requestedSort === "published_requests"
      ? requestedSort
      : "requests";
  const repository = params.get("repository") ?? "";
  const requester = params.get("requester") ?? "";
  const search = params.get("search") ?? "";
  const offset = Math.min(
    maxOffset,
    Math.max(0, Math.floor(Number(params.get("offset")) || 0)),
  );
  const { draft, setDraft, flush } = useLiveSearch(search, (value) =>
    update({ search: value }, { replace: true }),
  );
  const narrowed =
    !!purpose ||
    !!search ||
    !!repository ||
    !!requester ||
    "start" in period ||
    period.days !== "30";
  const queryParams = new URLSearchParams({
    ...period,
    dimension,
    sort,
    search,
    offset: String(offset),
    limit: String(pageSize),
  });
  if (purpose) queryParams.set("purpose", purpose);
  if (repository) queryParams.set("repository", repository);
  if (requester) queryParams.set("requester", requester);
  const query = useQuery({
    queryKey: ["usage", queryParams.toString(), "scoped", scope.key],
    queryFn: ({ signal }) =>
      read<UsageReport>(scope.path(`/api/usage?${queryParams}`), signal),
    staleTime: 60_000,
    refetchInterval: false,
  });
  const data = query.data;
  const totals = data?.totals;
  const missingUsers = totals?.unknown_requester_requests ?? 0;
  const missingUserHint = missingUsers
    ? `${number.format(missingUsers)} ${missingUsers === 1 ? "request has" : "requests have"} no recorded user`
    : undefined;
  const wideFigures =
    Math.max(totals?.requests ?? 0, totals?.total_tokens ?? 0) >= 100_000_000;
  useEffect(() => {
    document.title = "Review Agent · Usage";
  }, []);
  // Changing team remounts this page. Focus the new tab after navigation,
  // leaving the browser's back and forward scroll restoration alone.
  useEffect(() => {
    if (navigation === "PUSH" && state?.focusUsageTab)
      document.getElementById(`usage-tab-${grouping.value}`)?.focus();
  }, [navigation, state, grouping.value]);

  function clear(filters: Record<string, string>) {
    update(filters);
    searchField.current?.focus();
  }

  function reset() {
    setDraft("");
    clear(usageReset);
  }

  function goToPage(next: number) {
    update(
      { offset: next ? String(next) : "" },
      { state: { focusUsageTab: true } },
    );
  }

  return (
    <VStack gap={4} ref={ref}>
      <HStack gap={3} wrap="wrap" hAlign="between" vAlign="center">
        <Heading level={1}>Usage</Heading>
        <HStack gap={3} wrap="wrap" vAlign="center">
          <Freshness query={query} interval={false} />
          {!query.isError && (
            <Button
              label={query.isFetching ? "Refreshing…" : "Refresh"}
              icon={<RefreshCw size="1em" aria-hidden="true" />}
              onClick={() => void query.refetch()}
              isDisabled={query.isFetching}
            />
          )}
        </HStack>
      </HStack>
      <Grid
        columns={{ minWidth: 136 * textScale, max: compact ? 2 : 4 }}
        maxWidth={840 * textScale}
        gap={3}
        align="end"
      >
        <Period
          period={period}
          showDates={!dates.value}
          change={(value) => update({ days: value })}
        />
        <ReviewPurposeFilter
          value={purpose}
          onChange={(value) => update({ purpose: value })}
        />
        <GridSpan columns={compact ? "full" : 2}>
          <DateRangeInput
            label="Custom dates (UTC)"
            placeholder="Start and end"
            width="100%"
            numberOfMonths={compact ? 1 : 2}
            maxRangeSpan={366}
            {...dates}
          />
        </GridSpan>
      </Grid>
      {(scope.teamId || repository || requester) && (
        <HStack gap={3} wrap="wrap" vAlign="center">
          {scope.teamId && (
            <Button
              label="Show all teams"
              variant="ghost"
              onClick={() =>
                update({ team_id: "" }, { state: { focusUsageTab: true } })
              }
            />
          )}
          {repository && (
            <Token
              label={repository}
              onRemove={() => clear({ repository: "" })}
              description="Repository filter"
            />
          )}
          {requester && (
            <Token
              label={requester}
              onRemove={() => clear({ requester: "" })}
              description="GitHub user filter"
            />
          )}
          {repository && data && !historical && (
            <Link
              as={ScopedAnchor}
              href={`/history?${new URLSearchParams({
                repository,
                start: data.window_start,
                end: data.window_end,
              })}`}
            >
              {requester
                ? "View pull requests for all requesters in this repository"
                : "View pull requests for this repository"}
            </Link>
          )}
        </HStack>
      )}
      {(query.isPending || (totals && totals.requests > 0)) && (
        <Grid
          gap={4}
          columns={{
            minWidth: (wideFigures ? 198 : 134) * textScale,
            max: compact ? 2 : 4,
            repeat: "fit",
          }}
        >
          <Stat
            label="Review requests"
            value={totals?.requests}
            hint={
              totals &&
              `${number.format(totals.published_requests)} published · ${number.format(totals.failed_requests)} failed`
            }
          />
          <Stat
            label="Recorded tokens"
            value={totals?.total_tokens}
            hint={totals && <TokenReports row={totals} />}
          />
          {!compact && (
            <>
              <Stat
                label="Repositories"
                value={totals?.repository_count}
                hint={
                  historical ? "Each repository counted once" : "By current team"
                }
              />
              <Stat
                label="Known GitHub users"
                value={totals?.requester_count}
                hint={missingUserHint}
              />
            </>
          )}
        </Grid>
      )}
      {data && (
        <VStack gap={1}>
          {compact && totals && totals.requests > 0 && (
            <Text type="supporting">
              {groupDetails(totals)}
              {missingUserHint && ` · ${missingUserHint}`}
            </Text>
          )}
          <Text type="supporting">
            Requests started {rangeLabel(data.window_start, data.window_end)}.
          </Text>
        </VStack>
      )}
      <Collapsible
        trigger={
          <HStack as="span" minHeight={40} vAlign="center">
            How usage is counted
          </HStack>
        }
        defaultIsOpen={false}
      >
        <Prose>
          <VStack gap={3}>
            {totals &&
              totals.prompt_tokens !== null &&
              totals.completion_tokens !== null && (
                <Text as="p">
                  Recorded tokens include {number.format(totals.prompt_tokens)}{" "}
                  prompt and {number.format(totals.completion_tokens)}{" "}
                  completion tokens.
                </Text>
              )}
            <Text as="p">
              Totals cover all matching rows. Each accepted review request
              counts once. Ignored triggers and duplicate deliveries do not
              create additional requests. Published and failed counts show the
              current outcomes.
            </Text>
            <Text as="p">
              Tokens include all reported attempts for matching requests, even
              after the period ended. Missing reports and deleted history are
              excluded.
            </Text>
            <Text as="p">
              A job attempt starts when a worker takes a job. It can stop before
              reaching the model. Each model start counts one registered session.
              A token report matches only the session for that attempt. Older
              reports can lack a recorded start. The two counts overlap.
            </Text>
            <Text as="p">
              By default, usage follows the repository’s current owner. Select
              “At request time” to see the team recorded when each request was
              accepted. Missing team records stay unknown.
            </Text>
            <Text as="p">
              GitHub users are grouped by login, ignoring letter case. Login
              changes may appear as separate users.
            </Text>
            <Text as="p">
              <Link as={ScopedAnchor} href="/overview">
                Statistics
              </Link>{" "}
              shows delivery times and daily activity using different reporting
              rules.
            </Text>
          </VStack>
        </Prose>
      </Collapsible>
      <TabList
        role="tablist"
        aria-label="Group usage by"
        value={grouping.value}
        onChange={(value) => {
          if (value === grouping.value) return;
          setDraft("");
          update({ dimension: value, search: "" });
        }}
        hasDivider
      >
        {groupings.map((item) => (
          <Tab
            key={item.value}
            id={`usage-tab-${item.value}`}
            value={item.value}
            label={item.label}
            panelId={`usage-panel-${item.value}`}
          />
        ))}
      </TabList>
      {groupings.map((item) => (
        <section
          key={item.value}
          id={`usage-panel-${item.value}`}
          role="tabpanel"
          aria-labelledby={`usage-tab-${item.value}`}
          hidden={grouping.value !== item.value}
          tabIndex={0}
        >
          {grouping.value === item.value && (
            <VStack gap={3}>
              {item.value === "team" && (
                <VStack gap={2}>
                  <RadioList
                    label="Repository ownership"
                    orientation="horizontal"
                    value={dimension}
                    onChange={(value) => update({ dimension: value })}
                  >
                    <RadioListItem value="team" label="Current team" />
                    <RadioListItem
                      value="admission_team"
                      label="At request time"
                    />
                  </RadioList>
                  {historical && (
                    <Text type="supporting" maxLines={8}>
                      {scope.teamId
                        ? `Only repositories currently owned by ${scope.team?.name ?? "the selected team"}. Earlier requests may belong to other teams.`
                        : "Across all teams, each request stays with the team that owned the repository when it was accepted."}
                    </Text>
                  )}
                </VStack>
              )}
              <Grid
                gap={3}
                columns={{ minWidth: 136 * textScale, max: 3, repeat: "fit" }}
                align="end"
              >
                <TextInput
                  ref={searchField}
                  label={`Find ${grouping.noun}`}
                  value={draft}
                  onChange={setDraft}
                  onEnter={flush}
                  startIcon="search"
                  hasClear
                  width="100%"
                  {...({
                    maxLength: 200,
                  } satisfies InputHTMLAttributes<HTMLInputElement>)}
                />
                <Selector
                  label="Sort by"
                  value={sort}
                  onChange={(value) => update({ sort: value })}
                  width="100%"
                  presentation="adaptive"
                  options={[
                    { value: "requests", label: "Requests" },
                    {
                      value: "total_tokens",
                      label: compact ? "Tokens" : "Recorded tokens",
                    },
                    { value: "published_requests", label: "Published" },
                  ]}
                />
                {narrowed && (
                  <Button
                    label="Reset filters"
                    variant="ghost"
                    onClick={reset}
                  />
                )}
              </Grid>
              {query.isPending && <Loading label="Loading usage" />}
              {data && data.items.length > 0 ? (
                <>
                  <UsageRows
                    data={data}
                    grouping={grouping}
                    compact={compact}
                    offset={offset}
                    params={params}
                  />
                  <HStack gap={3} wrap="wrap" hAlign="between" vAlign="center">
                    <Text type="supporting" role="status">
                      {data.totals.groups === 1 ? (
                        "1 result"
                      ) : (
                        <>
                          {number.format(offset + 1)}–
                          {number.format(offset + data.items.length)} of{" "}
                          {number.format(data.totals.groups)} {grouping.noun}
                        </>
                      )}
                    </Text>
                    <HStack gap={2}>
                      <Button
                        label="Previous"
                        variant="ghost"
                        isDisabled={offset === 0 || query.isFetching}
                        onClick={() => goToPage(Math.max(0, offset - pageSize))}
                      />
                      <Button
                        label="Next"
                        variant="ghost"
                        isDisabled={
                          !data.has_more ||
                          query.isFetching ||
                          offset + pageSize > maxOffset
                        }
                        onClick={() => goToPage(offset + pageSize)}
                      />
                    </HStack>
                  </HStack>
                  {data.has_more && offset + pageSize > maxOffset && (
                    <Text>Filter the report to see more results.</Text>
                  )}
                </>
              ) : data && data.totals.groups > 0 ? (
                <Empty title="This page is empty">
                  <Button
                    label="Go to first page"
                    onClick={() => goToPage(0)}
                  />
                </Empty>
              ) : (
                data && (
                  <Empty
                    title={
                      narrowed ? "No matching usage" : "Nothing recorded yet"
                    }
                  >
                    {narrowed
                      ? "Change your filters or reset them to see the last 30 days."
                      : "No retained review requests in the last 30 days. Try a longer period."}
                  </Empty>
                )
              )}
            </VStack>
          )}
        </section>
      ))}
    </VStack>
  );
}

function UsageRows({
  data,
  grouping,
  compact,
  offset,
  params,
}: {
  data: UsageReport;
  grouping: (typeof groupings)[number];
  compact: boolean;
  offset: number;
  params: URLSearchParams;
}) {
  const { dimension } = data;
  function groupHref(row: UsageRow) {
    const next = new URLSearchParams();
    if (dimension === "team" && row.team_id !== null) {
      next.set("dimension", "repository");
      next.set("team_id", String(row.team_id));
    } else if (dimension === "repository" && row.repository) {
      next.set("dimension", "requester");
      next.set("repository", row.repository);
    } else if (dimension === "requester" && row.requester) {
      next.set("dimension", "repository");
      next.set("requester", row.requester);
    } else {
      return undefined;
    }
    for (const key of ["repository", "requester", "sort"]) {
      const current = params.get(key);
      if (current && !next.has(key)) next.set(key, current);
    }
    return `/usage?${next}`;
  }

  function share(row: UsageRow) {
    return percent.format(row.requests / data.totals.requests);
  }

  if (compact)
    return (
      <List hasDividers aria-label={`${grouping.label} ranked by usage`}>
        {data.items.map((row) => (
          <UsageItem
            key={row.key}
            row={row}
            dimension={dimension}
            href={groupHref(row)}
            share={share(row)}
          />
        ))}
      </List>
    );
  const columns: TableColumn<UsageRow>[] = [
    {
      key: "label",
      header:
        dimension === "admission_team" ? "Team at request time" : grouping.column,
      width: proportional(2, { minWidth: 220 }),
      renderCell: (row) => (
        <VStack gap={1}>
          <GroupName row={row} href={groupHref(row)} />
          <Text type="supporting">{groupDetails(row, dimension)}</Text>
        </VStack>
      ),
    },
    {
      key: "requests",
      header: "Requests",
      width: pixel(120),
      renderCell: (row) => (
        <VStack gap={1}>
          <Text weight="medium" hasTabularNumbers>
            {number.format(row.requests)}
          </Text>
          <Text type="supporting">{share(row)} of total</Text>
        </VStack>
      ),
    },
    {
      key: "total_tokens",
      header: "Recorded tokens",
      width: pixel(145),
      renderCell: (row) =>
        row.total_tokens === null ? (
          <Unknown />
        ) : (
          <Text hasTabularNumbers>{number.format(row.total_tokens)}</Text>
        ),
    },
    {
      key: "reported_attempts",
      header: "Token reporting",
      width: pixel(155),
      renderCell: (row) => <TokenReports row={row} table />,
    },
    {
      key: "published_requests",
      header: "Published",
      width: pixel(105),
      renderCell: (row) => <Text>{number.format(row.published_requests)}</Text>,
    },
    {
      key: "failed_requests",
      header: "Failed",
      width: pixel(85),
      renderCell: (row) => <Text>{number.format(row.failed_requests)}</Text>,
    },
  ];

  return (
    <Table
      aria-label={`${grouping.label} ranked by usage`}
      data={data.items}
      columns={columns}
      idKey="key"
      rowCount={data.totals.groups}
      rowIndexStart={offset + 1}
    />
  );
}

function GroupName({
  row,
  href,
  link,
}: {
  row: UsageRow;
  href: string | undefined;
  link?: RefObject<HTMLAnchorElement | null>;
}) {
  return href ? (
    <Link as={ScopedAnchor} ref={link} href={href} maxLines={6}>
      {row.label}
    </Link>
  ) : (
    <Text weight="medium" maxLines={6}>
      {row.label}
    </Text>
  );
}

function UsageItem({
  row,
  href,
  share,
  dimension,
}: {
  row: UsageRow;
  href: string | undefined;
  share: string;
  dimension: UsageReport["dimension"];
}) {
  const link = useRef<HTMLAnchorElement>(null);
  return (
    <ListItem
      interactiveRef={href ? link : undefined}
      label={
        <VStack as="span">
          <GroupName row={row} href={href} link={link} />
        </VStack>
      }
      description={
        <VStack gap={1}>
          <Text type="supporting">{groupDetails(row, dimension)}</Text>
          <Text hasTabularNumbers maxLines={6}>
            {number.format(row.requests)}{" "}
            {row.requests === 1 ? "request" : "requests"} ({share}) ·{" "}
            {row.total_tokens === null
              ? "Tokens not recorded"
              : `${number.format(row.total_tokens)} tokens`}
          </Text>
          <TokenReports row={row} />
          <Text type="supporting">
            {number.format(row.published_requests)} published ·{" "}
            {number.format(row.failed_requests)} failed
          </Text>
        </VStack>
      }
    />
  );
}
