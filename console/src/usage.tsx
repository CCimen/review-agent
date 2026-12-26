import { Button } from "@astryxdesign/core/Button";
import { Collapsible } from "@astryxdesign/core/Collapsible";
import { DateRangeInput } from "@astryxdesign/core/DateRangeInput";
import { Grid, GridSpan } from "@astryxdesign/core/Grid";
import { HStack, VStack } from "@astryxdesign/core/Layout";
import { Link } from "@astryxdesign/core/Link";
import { RadioList, RadioListItem } from "@astryxdesign/core/RadioList";
import { Selector } from "@astryxdesign/core/Selector";
import { Tab, TabList } from "@astryxdesign/core/TabList";
import { Token } from "@astryxdesign/core/Token";
import { Heading, Text } from "@astryxdesign/core/Text";
import { TextInput } from "@astryxdesign/core/TextInput";
import { useQuery } from "@tanstack/react-query";
import { UsageRefresh } from "./usage/UsageRefresh";
import { useEffect, useRef, type InputHTMLAttributes } from "react";
import {
  Navigate,
  useLocation,
  useNavigationType,
  useSearchParams,
} from "react-router-dom";
import type { UsageReport } from "./api";
import { APIError, isTemporaryFailure, read } from "./api";
import { ReviewPurposeFilter, selectedReviewPurpose } from "./reviewPurpose";
import { ScopedAnchor, isAdmin, useScope } from "./scope";
import {
  Empty,
  Loading,
  Period,
  calendarFilter,
  rangeLabel,
  Prose,
  Stat,
  number,
  useFilters,
  useLiveSearch,
} from "./ui";
import { UsageDetails } from "./usage/UsageDetails";
import {
  groupDetails,
  groupings,
  TokenReports,
  UsageRows,
} from "./usage/UsageRows";
import { useTableLayout } from "./useTableLayout";

export const usageReset = {
  purpose: "",
  repository: "",
  requester: "",
  search: "",
  days: "30",
} as const;
const pageSize = 25;
const maxOffset = 10000;

export function UsagePage() {
  const [params] = useSearchParams();
  if (!isAdmin(useScope().current.role)) return <Navigate to="/" replace />;
  const view = params.get("view");
  return view === "requests" || view === "unmatched" ? (
    <UsageDetails view={view} />
  ) : (
    <UsageContent />
  );
}

function UsageContent() {
  const scope = useScope();
  const { params, period, update } = useFilters();
  const { ref, compact, textScale } = useTableLayout(940);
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
    requestedSort === "total_tokens" ||
    requestedSort === "published_requests" ||
    requestedSort === "manual_requests"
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
    queryFn: async ({ signal }) => {
      const report = (params: URLSearchParams) =>
        read<UsageReport>(scope.path(`/api/usage?${params}`), signal);
      try {
        return await report(queryParams);
      } catch (error) {
        // A rolled-back server rejects the new sort before it can return totals.
        if (
          sort !== "manual_requests" ||
          !(error instanceof APIError) ||
          error.status !== 422
        )
          throw error;
        const fallback = new URLSearchParams(queryParams);
        fallback.set("sort", "requests");
        const legacy = await report(fallback);
        if (legacy.totals.manual_requests != null) throw error;
        return legacy;
      }
    },
    staleTime: 60_000,
    refetchInterval: false,
  });
  const data =
    query.isError && !isTemporaryFailure(query.error) ? undefined : query.data;
  const totals = data?.totals;
  // A tab can outlive a rollback to the grouped-report-only API.
  const hasDetails =
    totals?.manual_requester_count != null &&
    totals.manual_requests != null &&
    totals.active_days != null;
  const missingUsers = totals?.unknown_requester_requests ?? 0;
  const missingUserHint = missingUsers
    ? `${number.format(missingUsers)} ${missingUsers === 1 ? "request has" : "requests have"} no recorded user`
    : undefined;
  const userHint =
    totals &&
    [
      hasDetails &&
        `${number.format(totals.manual_requester_count)} with manual starts`,
      missingUserHint,
    ]
      .filter(Boolean)
      .join(" · ");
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

  function detailHref(view: "requests" | "unmatched", report: UsageReport) {
    const next = new URLSearchParams({
      view,
      sort,
      start: report.window_start,
      end: report.window_end,
    });
    if (repository) next.set("repository", repository);
    if (requester) next.set("requester", requester);
    return `/usage?${next}`;
  }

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
    <VStack gap={5} ref={ref}>
      <HStack gap={3} wrap="wrap" hAlign="between" vAlign="center">
        <Heading level={1}>Usage</Heading>
        <UsageRefresh query={query} showingData={!!data} />
      </HStack>
      <HStack gap={4} wrap="wrap" hAlign="between" vAlign="end">
        <Grid
          columns={{ minWidth: 136 * textScale, max: compact ? 2 : 4 }}
          width="100%"
          maxWidth={680 * textScale}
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
        {data && hasDetails && !historical && !search && (
          <HStack gap={2} wrap="wrap" vAlign="center">
            <Button
              as={ScopedAnchor}
              variant="secondary"
              label="Request log"
              href={detailHref("requests", data)}
            />
            <Button
              as={ScopedAnchor}
              variant="secondary"
              label="Grant follow-up"
              href={detailHref("unmatched", data)}
            />
          </HStack>
        )}
      </HStack>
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
            hint={totals && <TokenReports row={totals} table />}
          />
          {!compact && (
            <>
              <Stat
                label="Repositories"
                value={totals?.repository_count}
                hint={
                  historical
                    ? "Each repository counted once"
                    : "By current team"
                }
              />
              <Stat
                label="Known GitHub users"
                value={totals?.requester_count}
                hint={userHint}
              />
            </>
          )}
        </Grid>
      )}
      {data && (
        <VStack gap={2}>
          {compact && totals && totals.requests > 0 && (
            <Text type="supporting">
              {groupDetails(totals)}
              {userHint && ` · ${userHint}`}
            </Text>
          )}
          <Text type="supporting">
            Requests started {rangeLabel(data.window_start, data.window_end)}.
            {hasDetails &&
              data.totals.requests > 0 &&
              ` ${number.format(data.totals.manual_requests)} manual · ${number.format(data.totals.active_days)} active UTC ${data.totals.active_days === 1 ? "day" : "days"}.`}
          </Text>
        </VStack>
      )}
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
            <VStack gap={4}>
              {hasDetails && item.value === "requester" && (
                <Text as="p" color="secondary">
                  Select a login to see dated requests. Token totals include
                  automatic events associated with that login.
                </Text>
              )}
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
                  value={data?.sort ?? sort}
                  onChange={(value) => update({ sort: value })}
                  width="100%"
                  presentation="adaptive"
                  options={[
                    { value: "requests", label: "Requests" },
                    ...(hasDetails || (!data && sort === "manual_requests")
                      ? [
                          {
                            value: "manual_requests",
                            label: compact ? "Manual" : "Manual starts",
                          },
                        ]
                      : []),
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
                    hasDetails={hasDetails}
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
              reaching the model. Each model start counts one registered
              session. A token report matches only the session for that attempt.
              Older reports can lack a recorded start. The two counts overlap.
            </Text>
            <Text as="p">
              By default, usage follows the repository’s current owner. Select
              “At request time” to see the team recorded when each request was
              accepted. Missing team records stay unknown.
            </Text>
            <Text as="p">
              GitHub users are grouped by the original event login, ignoring
              letter case. Login changes may appear as separate users. Automatic
              events can carry a login. Only manual requests and explicit check
              reruns count as manual starts. A later command can share a run
              without creating a new start.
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
    </VStack>
  );
}
