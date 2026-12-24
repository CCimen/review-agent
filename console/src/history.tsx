import { Banner } from "@astryxdesign/core/Banner";
import { Button } from "@astryxdesign/core/Button";
import { Code } from "@astryxdesign/core/CodeBlock";
import { Collapsible } from "@astryxdesign/core/Collapsible";
import { Grid, GridSpan } from "@astryxdesign/core/Grid";
import { useMediaQuery } from "@astryxdesign/core/hooks";
import { HStack, VStack } from "@astryxdesign/core/Layout";
import {
  MetadataList,
  MetadataListItem,
} from "@astryxdesign/core/MetadataList";
import { Link as AstryxLink } from "@astryxdesign/core/Link";
import {
  Table,
  TableBody,
  TableCell,
  TableHeader,
  TableHeaderCell,
  TableRow,
  pixel,
  proportional,
  type TableColumn,
} from "@astryxdesign/core/Table";
import { Selector } from "@astryxdesign/core/Selector";
import { StatusDot } from "@astryxdesign/core/StatusDot";
import { Heading, Text } from "@astryxdesign/core/Text";
import { VisuallyHidden } from "@astryxdesign/core/VisuallyHidden";
import { keepPreviousData, useQuery } from "@tanstack/react-query";
import { lazy, Suspense, useEffect } from "react";
import {
  useLocation,
  useNavigate,
  useParams,
  useSearchParams,
} from "react-router-dom";
import { ActivityTabs, RequestFilters, RequestPagination, RequestEmpty } from "./activity";
import { useRequestFilters } from "./activityQueries";
import type {
  HistoryItem,
  PullRequestGroup,
  PullRequestPage,
  ReviewDetail,
} from "./api";
import { APIError, read } from "./api";
import {
  ReviewPurposeFilter,
  selectedReviewPurpose,
  reviewPurposeLabel,
} from "./reviewPurpose";
import { ReviewFindings } from "./reviewFindings";
import { DocumentationReviewEvidence } from "./documentation";
import { ReviewUsageSummary } from "./reviewUsage";
import {
  ReviewProgress,
  ReviewResult,
  reviewStateLabel,
  reviewStateTone,
} from "./reviewProgress";
import { RunControls } from "./runControls";
import { routeIdKey, ScopedLink as Link, useScope } from "./scope";
import {
  Copy,
  duration,
  Empty,
  failureSentence,
  Freshness,
  Loading,
  number,
  time,
} from "./ui";
import { useTableLayout } from "./useTableLayout";
const ReviewMarkdown = lazy(() =>
  import("./reviewMarkdown").then((module) => ({
    default: module.ReviewMarkdown,
  })),
);

const pullRequestURL = (item: Pick<HistoryItem, "repository" | "pr_number">) =>
  `https://github.com/${item.repository}/pull/${item.pr_number}`;
/** Column widths follow content: the pull request and its supporting line are
 *  the long values, while the timestamp is fixed. Without them
 *  the table sized columns from header text and clipped the repository name. */
function pullRequestColumns(
  filters: string,
  compact: boolean,
): TableColumn<PullRequestGroup>[] {
  const hrefFor = (group: PullRequestGroup) =>
    `/history/${group.latest.id}${filters ? `?${filters}` : ""}`;
  const columns: TableColumn<PullRequestGroup>[] = [
    {
      key: "pull_request",
      header: "Pull request",
      width: proportional(2, { minWidth: compact ? 200 : 280 }),
      renderCell: (group) => (
        <VStack gap={1}>
          <Link to={hrefFor(group)}>
            <HStack
              as="span"
              minHeight={compact ? 44 : undefined}
              vAlign="center"
            >
              <Text wordBreak="break-word">
                {group.latest.repository} PR #{group.latest.pr_number}
              </Text>
            </HStack>
          </Link>
          <Text color="secondary" type="supporting">
            {number.format(group.matching_requests)} matching request
            {group.matching_requests === 1 ? "" : "s"}
            {group.total_requests !== group.matching_requests
              ? ` · ${number.format(group.total_requests)} total`
              : ""}
            {group.latest.is_latest
              ? " · Latest request"
              : " · Latest matching request"}
          </Text>
          {compact && (
            <>
              <Text type="supporting">
                {reviewPurposeLabel(group.latest.purpose)} ·{" "}
                {time(group.latest.started_at)}
              </Text>
              <ReviewResult item={group.latest} />
            </>
          )}
        </VStack>
      ),
    },
    {
      key: "result",
      header: "Latest matching result",
      width: proportional(1, { minWidth: 200 }),
      renderCell: (group) => (
        <VStack gap={1}>
          <Text type="supporting">
            {reviewPurposeLabel(group.latest.purpose)}
          </Text>
          <ReviewResult item={group.latest} />
        </VStack>
      ),
    },
    {
      key: "started",
      header: "Started",
      width: pixel(168),
      renderCell: (group) => (
        <time dateTime={group.latest.started_at}>
          {time(group.latest.started_at)}
        </time>
      ),
    },
  ];
  return compact ? columns.slice(0, 1) : columns;
}

function SupersededRequest({ detail }: { detail: ReviewDetail }) {
  const { item, requests } = detail;
  const [params] = useSearchParams();
  if (item.is_latest) {
    return (
      <Text as="p">
        No later {item.purpose} review request is recorded. To request another
        review, comment{" "}
        <Code>
          {item.purpose === "documentation" ? "/review docs" : "/review"}
        </Code>{" "}
        on the pull request.
      </Text>
    );
  }

  // The reader can be on an older page or filtered to the other purpose.
  const latest = requests.find(
    (request) =>
      request.purpose === item.purpose &&
      request.id > item.id &&
      request.is_latest,
  );
  const next = new URLSearchParams(params);
  next.delete("requests_before");
  if (!latest) next.set("purpose", item.purpose);
  return (
    <HStack gap={2} wrap="wrap" vAlign="center">
      <Link to={`/history/${latest?.id ?? item.id}?${next}`}>
        <HStack as="span" minHeight={44} vAlign="center">
          {latest
            ? `Open latest ${item.purpose} review request #${latest.id}`
            : `Show newest ${item.purpose} review requests`}
        </HStack>
      </Link>
      {latest && (
        <Text type="supporting">
          <Code>{latest.head_sha.slice(0, 10)}</Code> ·{" "}
          {reviewStateLabel(latest)}
        </Text>
      )}
    </HStack>
  );
}

function changedFileSummary(coverage: HistoryItem["coverage"]) {
  const reported = coverage.changed_files_reported;
  if (reported === null || coverage.state === "unknown") return null;

  const listed = coverage.changed_files_registered;
  const diffs = coverage.changed_paths_with_complete_diff;
  const files = `${number.format(reported)} changed file${reported === 1 ? "" : "s"}`;
  const inventory =
    listed < reported
      ? `${number.format(listed)} of ${files} listed`
      : coverage.registration_complete
        ? `${files} listed`
        : `${files} reported. File list unconfirmed`;
  return `${inventory}. ${number.format(diffs)} complete diff${diffs === 1 ? "" : "s"} available.`;
}

function ReviewOutcome({ item }: { item: HistoryItem }) {
  const superseded = item.publication_superseded || item.state === "superseded";
  return (
    <>
      {item.failure_code && !superseded && (
        <Banner
          status={item.recovered ? "info" : "error"}
          title={
            item.recovered
              ? "A later request published a review"
              : item.is_latest
                ? "The pull request needs a new review request"
                : "An earlier request; a later one may have published"
          }
          description={
            item.recovered ? (
              "Nothing is waiting on this failure. The cause is kept for the record."
            ) : (
              <>
                Check the review result on GitHub and the operator logs for
                request #{item.id}. After resolving the cause, request{" "}
                <Code>
                  {item.purpose === "documentation"
                    ? "/review docs"
                    : "/review"}
                </Code>{" "}
                on the PR again.
              </>
            )
          }
        >
          <VStack gap={2}>
            {/* The recorded token is what an operator greps for; it sits
                under the sentence rather than inside it. When the worker
                recorded the same cause, one token is enough. */}
            <Text as="p" type="supporting">
              Recorded cause{" "}
              <Copy value={item.failure_code} label="failure code">
                <Code>{item.failure_code}</Code>
              </Copy>
              {item.job_failure_code &&
              item.job_failure_code !== item.failure_code ? (
                <>
                  {" "}
                  · Worker cause{" "}
                  <Copy
                    value={item.job_failure_code}
                    label="worker failure code"
                  >
                    <Code>{item.job_failure_code}</Code>
                  </Copy>
                </>
              ) : null}
            </Text>
          </VStack>
        </Banner>
      )}
      {item.purpose !== "documentation" &&
        item.coverage.state !== "complete" &&
        item.posted_at !== null && (
          <Banner
            status="warning"
            title="Some changes may not have been reviewed"
            description={
              changedFileSummary(item.coverage) ??
              "Coverage has not been established. A published result may leave changes unreviewed."
            }
          />
        )}
    </>
  );
}

export function ReviewPage() {
  const { runId } = useParams();
  const location = useLocation();
  // Reset disclosure state when another run is selected, including browser Back.
  return (
    <ReviewReader key={runId} runId={runId ?? ""} search={location.search} />
  );
}

function ReviewReader({ runId, search }: { runId: string; search: string }) {
  const scope = useScope();
  const [params, setParams] = useSearchParams();
  const purpose = selectedReviewPurpose(params.get("purpose"));
  const navigate = useNavigate();
  const before = params.get("requests_before");
  const cursor = before && /^[1-9]\d*$/.test(before) ? before : null;
  const detailParams = new URLSearchParams();
  if (cursor) detailParams.set("before_id", cursor);
  if (purpose) detailParams.set("purpose", purpose);
  const query = useQuery({
    queryKey: [
      "review",
      routeIdKey(runId),
      cursor,
      ...(purpose ? [purpose] : []),
      "scoped",
      scope.key,
    ],
    refetchOnReconnect: "always",
    placeholderData: keepPreviousData,
    queryFn: ({ signal }) =>
      read<ReviewDetail>(
        scope.path(
          `/api/history/${encodeURIComponent(runId)}${detailParams.size ? `?${detailParams}` : ""}`,
        ),
        signal,
      ),
  });
  const item = query.data?.item;
  const backParams = new URLSearchParams(search);
  backParams.delete("requests_before");
  const backSearch = backParams.size ? `?${backParams}` : "";
  useEffect(() => {
    document.title = item
      ? `Review Agent · ${item.repository} PR #${item.pr_number} · Request #${item.id}`
      : "Review Agent · Review";
  }, [item]);
  function page(beforeId: number | null) {
    const next = new URLSearchParams(params);
    if (beforeId === null) next.delete("requests_before");
    else next.set("requests_before", String(beforeId));
    setParams(next, { preventScrollReset: true });
  }
  const selectedURL = (id: number) => `/history/${id}${search}`;
  const wide = useMediaQuery("(min-width: 1024px)");
  const isNarrow = useMediaQuery("(max-width: 768px)");
  const data = query.data;
  const missing = query.error instanceof APIError && query.error.status === 404;
  const fileProgress =
    item?.purpose === "code" &&
    item.state === "running" &&
    (item.phase === "collecting_diff" || item.phase === "reviewing")
      ? changedFileSummary(item.coverage)
      : null;
  return (
    <>
      <Link to={`/history${backSearch}`}>Back to review history</Link>
      {missing ? (
        <Empty title="Review request not found">
          It may have been removed by retention. Return to history to find an
          available review.
        </Empty>
      ) : null}
      {!missing && item && data ? (
        <>
          <HStack gap={3} wrap="wrap" vAlign="center" hAlign="between">
            <VStack gap={3}>
              <Heading level={1}>
                {item.repository} PR #{item.pr_number}
              </Heading>
              <Text as="p" color="secondary">
                {reviewPurposeLabel(item.purpose)} · Request #{item.id} ·{" "}
                {time(item.started_at)}
                {item.is_latest ? " · Latest request" : " · Earlier request"}
              </Text>
              <Freshness query={query} />
            </VStack>
            <AstryxLink
              href={pullRequestURL(item)}
              target="_blank"
              rel="noreferrer"
            >
              Open pull request
              <VisuallyHidden> on GitHub (opens in a new tab)</VisuallyHidden>
            </AstryxLink>
          </HStack>
          {/* Three fifths to the review, two to its history: the review leads,
              and the rail is wide enough for the retained requests table so it
              is read rather than scrolled. */}
          <Grid columns={wide ? 5 : 1} gap={6}>
            <GridSpan columns={wide ? 3 : 1}>
              <VStack
                gap={4}
                as="section"
                className="console-shrink"
                aria-label={`Review request ${item.id}`}
              >
                <VStack gap={4}>
                  <HStack gap={3} wrap="wrap" hAlign="between" vAlign="center">
                    <Heading level={2}>Result</Heading>
                    {data.can_maintain && (
                      <RunControls
                        item={item}
                        historyError={query.isRefetchError || query.fetchStatus === "paused"}
                        historyFetching={query.isFetching}
                      />
                    )}
                  </HStack>
                  {/* The outcome is the one thing the reader came to learn, so
                    it leads at a weight the body text does not use, with its
                    qualifier beside it; the facts about the request follow
                    as a labelled row instead of a sentence of chips. */}
                  <HStack gap={2} wrap="wrap" vAlign="center">
                    <StatusDot
                      variant={reviewStateTone(item)}
                      label={reviewStateLabel(item)}
                      aria-hidden="true"
                    />
                    <Text size="lg" weight="semibold">
                      {reviewStateLabel(item)}
                    </Text>
                    <Text color="secondary">
                      {item.posted_at !== null
                        ? `${
                            item.findings_count === null
                              ? "Unknown"
                              : number.format(item.findings_count)
                          } finding${item.findings_count === 1 ? "" : "s"}`
                        : item.state === "superseded"
                          ? "Stopped before publication"
                          : item.recovered
                            ? "A later review published"
                            : item.failure_code
                              ? failureSentence(item.failure_code)
                              : null}
                    </Text>
                  </HStack>
                  {item.publication_superseded && (
                    <Text as="p">A later review replaced this publication.</Text>
                  )}
                  {item.state === "superseded" || item.publication_superseded ? (
                    <SupersededRequest detail={data} />
                  ) : item.posted_at === null && !item.failure_code ? (
                    <ReviewProgress item={item} />
                  ) : null}
                  {/* Multi-column pairs hold a minimum width each, which on a
                    phone makes the column wider than the screen and takes the
                    actions beside it off the edge. Narrow screens stack the
                    pairs instead. */}
                  <MetadataList
                    orientation="horizontal"
                    columns={isNarrow ? "single" : "multi"}
                    label={{ position: isNarrow ? "start" : "top" }}
                  >
                    <MetadataListItem
                      label={item.posted_at ? "Reviewed commit" : "Requested commit"}
                    >
                      <Copy value={item.head_sha} label="head SHA">
                        <Code>{item.head_sha.slice(0, 12)}</Code>
                      </Copy>
                    </MetadataListItem>
                    {item.completed_at ? (
                      <MetadataListItem label="Duration">
                        {duration(
                          Math.max(
                            0,
                            (Date.parse(item.completed_at) -
                              Date.parse(item.started_at)) /
                              1000,
                          ),
                        )}
                      </MetadataListItem>
                    ) : null}
                    <MetadataListItem label="Recorded tokens">
                      <ReviewUsageSummary usage={item.usage} details />
                    </MetadataListItem>
                    {item.previous_head_sha &&
                    item.previous_head_sha !== item.head_sha ? (
                      <MetadataListItem label="Since previous request">
                        <AstryxLink
                          href={`https://github.com/${item.repository}/compare/${item.previous_head_sha}...${item.head_sha}`}
                          target="_blank"
                          rel="noreferrer"
                        >
                          Compare commits
                          <VisuallyHidden>
                            {" "}
                            on GitHub (opens in a new tab)
                          </VisuallyHidden>
                        </AstryxLink>
                      </MetadataListItem>
                    ) : null}
                  </MetadataList>
                </VStack>
                <ReviewOutcome item={item} />
                {data.documentation && (
                  <DocumentationReviewEvidence
                    result={data.documentation}
                    repository={item.repository}
                  />
                )}
                <ReviewFindings
                  runId={item.id}
                  repository={item.repository}
                  purpose={item.purpose}
                />
                {data.markdown !== null ? (
                  <>
                    <VStack gap={3}>
                      {data.publication_links.map((link) => (
                        <AstryxLink
                          key={link.url}
                          href={link.url}
                          target="_blank"
                          rel="noreferrer"
                        >
                          {link.label}
                          <VisuallyHidden> (opens in a new tab)</VisuallyHidden>
                        </AstryxLink>
                      ))}
                    </VStack>
                    <Text as="p">
                      Recorded publication from {time(item.posted_at)}. Later
                      edits and discussion on GitHub are not reflected here.
                    </Text>
                    {data.content_truncated || data.links_truncated ? (
                      <Text as="p">
                        This large review exceeds the reader limit. Open the
                        published review on GitHub for the complete result.
                      </Text>
                    ) : null}
                    <Suspense
                      fallback={
                        <Text as="p" role="status">
                          Loading review text…
                        </Text>
                      }
                    >
                      <ReviewMarkdown
                        markdown={data.markdown}
                        repository={item.repository}
                        headSha={item.head_sha}
                      />
                    </Suspense>
                  </>
                ) : item.state === "superseded" ? null : item.state === "failed" ? (
                  <Empty title="No published review">
                    This request failed before a complete review was published.
                    The failure information above explains the recorded cause.
                  </Empty>
                ) : item.posted_at ? (
                  <Empty title="Review content unavailable">
                    The retained record does not contain a published review body.
                    Check the pull request on GitHub.
                  </Empty>
                ) : (
                  <Text as="p">
                    {fileProgress ??
                      "This page updates automatically as the review progresses."}
                  </Text>
                )}
                <Collapsible
                  defaultIsOpen={false}
                  trigger={
                    <HStack gap={3} wrap="wrap" vAlign="center">
                      Execution details
                    </HStack>
                  }
                >
                  <VStack gap={4}>
                    <RunDetails item={item} />
                  </VStack>
                </Collapsible>
              </VStack>
            </GridSpan>
            {/* A grid item's automatic minimum is its content, and the table
                of retained requests is wider than a phone, so without a span
                to shrink inside, the single column grew past the screen and
                took the review with it. */}
            <GridSpan columns={wide ? 2 : 1}>
              <VStack
                as="aside"
                gap={3}
                className="console-shrink"
                aria-labelledby="request-history-title"
              >
                <Heading level={2} id="request-history-title">
                  Review history
                </Heading>
                <Text as="p" color="secondary">
                  {purpose
                    ? `${purpose === "documentation" ? "Documentation" : "Code"} requests for this PR.`
                    : "All retained requests for this PR."}
                </Text>
                <ReviewPurposeFilter
                  value={purpose}
                  onChange={(value) => {
                    const next = new URLSearchParams(params);
                    value ? next.set("purpose", value) : next.delete("purpose");
                    next.delete("requests_before");
                    setParams(next, { preventScrollReset: true });
                  }}
                />
                <Selector
                  label={"Selected request"}
                  options={[
                    !data.requests.some((request) => request.id === item.id)
                      ? {
                          value: String(item.id),
                          label:
                            "#" +
                            String(item.id) +
                            " · " +
                            reviewPurposeLabel(item.purpose) +
                            " · " +
                            time(item.started_at) +
                            " · " +
                            " " +
                            reviewStateLabel(item),
                        }
                      : null,
                    data.requests.map((request) => ({
                      value: String(request.id),
                      label:
                        "#" +
                        String(request.id) +
                        " · " +
                        reviewPurposeLabel(request.purpose) +
                        " · " +
                        time(request.started_at) +
                        " · " +
                        " " +
                        reviewStateLabel(request),
                    })),
                  ]
                    .flat()
                    .filter((option) => option != null)}
                  value={String(item.id)}
                  onChange={(value) => navigate(selectedURL(Number(value)))}
                />

                <Table
                  density="compact"
                  dividers="rows"
                  aria-label="Requests, newest first"
                >
                  <TableHeader>
                    <TableRow>
                      <TableHeaderCell>Request</TableHeaderCell>
                      <TableHeaderCell>Result</TableHeaderCell>
                    </TableRow>
                  </TableHeader>
                  <TableBody>
                    {data.requests.map((request) => (
                      <TableRow key={request.id}>
                        <TableHeaderCell scope="row">
                          <VStack gap={1}>
                            <Link
                              to={selectedURL(request.id)}
                              aria-current={
                                request.id === item.id ? "page" : undefined
                              }
                            >
                              <Text textWrap="wrap" wordBreak="break-word">
                                {reviewPurposeLabel(request.purpose)} · Request #
                                {request.id}
                              </Text>
                            </Link>
                            <Text color="secondary" type="supporting" textWrap="wrap">
                              <time dateTime={request.started_at}>
                                {time(request.started_at)}
                              </time>
                            </Text>
                            <Text color="secondary" type="supporting" textWrap="wrap">
                              <Code>{request.head_sha.slice(0, 10)}</Code>
                              {request.previous_head_sha === null
                                ? " · First request"
                                : request.previous_head_sha === request.head_sha
                                  ? " · Same head"
                                  : " · New head"}
                            </Text>
                          </VStack>
                        </TableHeaderCell>
                        <TableCell>
                          <ReviewResult item={request} />
                        </TableCell>
                      </TableRow>
                    ))}
                  </TableBody>
                </Table>

                {data.requests.length === 0 ? (
                  <Text as="p">No older retained requests.</Text>
                ) : null}
                {cursor || data.next_cursor !== null ? (
                  <HStack gap={3} wrap="wrap" vAlign="center" hAlign="between">
                    <Button
                      label={"Newest"}
                      variant="secondary"
                              isDisabled={!cursor || query.isFetching}
                      onClick={() => page(null)}
                    />
                    <Button
                      label={"Older"}
                      variant="secondary"
                              isDisabled={data.next_cursor === null || query.isFetching}
                      onClick={() => page(data.next_cursor)}
                    />
                  </HStack>
                ) : null}
              </VStack>
            </GridSpan>
          </Grid>
        </>
      ) : missing ? null : (
        <Freshness query={query} />
      )}
    </>
  );
}

function RunDetails({ item }: { item: HistoryItem }) {
  const isNarrow = useMediaQuery("(max-width: 768px)");
  const {
    changed_files_reported: reported,
    changed_files_registered: registered,
    changed_paths_with_complete_diff: diffs,
  } = item.coverage;
  const elapsed = item.completed_at
    ? Math.max(
        0,
        Math.round(
          (Date.parse(item.completed_at) - Date.parse(item.started_at)) / 1000,
        ),
      )
    : null;
  return (
    /* Eleven pairs written as a row each pushed every label to one edge of
       the reader and its value to the other. The design system places a label
       above its value and lays the pairs out in columns. */
    <MetadataList
      orientation="horizontal"
      columns={isNarrow ? "single" : "multi"}
      label={{ position: isNarrow ? "start" : "top" }}
    >
      <MetadataListItem label="Review request">
        <Copy value={String(item.id)} label="request ID">
          #{item.id}
        </Copy>
      </MetadataListItem>
      <MetadataListItem label="Phase">
        {item.phase.replaceAll("_", " ")}
      </MetadataListItem>
      <MetadataListItem label="Head commit">
        <Copy value={item.head_sha} label="head commit SHA">
          <Code>{item.head_sha.slice(0, 12)}</Code>
        </Copy>
      </MetadataListItem>
      <MetadataListItem label="Base commit">
        <Copy value={item.base_sha} label="base commit SHA">
          <Code>{item.base_sha.slice(0, 12)}</Code>
        </Copy>
      </MetadataListItem>
      <MetadataListItem label="Started">
        {time(item.started_at)}
      </MetadataListItem>
      <MetadataListItem label="Last heartbeat">
        {time(item.last_heartbeat_at)}
      </MetadataListItem>
      <MetadataListItem label="Finished">
        {time(item.completed_at)}
        {elapsed === null
          ? ""
          : elapsed === 0
            ? " · under a second"
            : ` · ${duration(elapsed)}`}
      </MetadataListItem>
      <MetadataListItem label="Attempts for one job">
        {item.max_attempts === null
          ? "No durable job recorded"
          : `${item.attempt_count} of ${item.max_attempts}`}
      </MetadataListItem>
      <MetadataListItem label="Changed-file coverage">
        {number.format(diffs)} complete {diffs === 1 ? "diff" : "diffs"} of{" "}
        {reported === null ? "an unknown number of" : number.format(reported)}{" "}
        {reported === 1 ? "file" : "files"}
      </MetadataListItem>
      <MetadataListItem label="Inventory">
        {item.coverage.registration_complete ? "Complete" : "Incomplete"} ·{" "}
        {number.format(registered)} {registered === 1 ? "file" : "files"} registered
      </MetadataListItem>
    </MetadataList>
  );
}

export function History() {
  const scope = useScope();
  const filters = useRequestFilters();
  const { params, queryParams, results } = filters;
  const { ref, compact } = useTableLayout(780);
  const repository = params.get("repository") ?? "";
  useEffect(() => {
    document.title = `Review Agent · ${repository || "Review history"}`;
  }, [repository]);
  const query = useQuery({
    queryKey: ["pull-requests", queryParams, "scoped", scope.key],
    queryFn: ({ signal }) =>
      read<PullRequestPage>(
        scope.path(`/api/pull-requests?${queryParams}`),
        signal,
      ),
  });
  return (
    <>
      <VStack gap={2}>
        <Heading level={1}>Pull requests</Heading>
        <Text color="secondary">
          Compare the latest matching review for each pull request.
        </Text>
        {repository && <Link to="/repositories">All repositories</Link>}
      </VStack>
      <ActivityTabs repositoryDraft={filters.repository.draft} />
      <RequestFilters
        filters={filters}
        compact={compact}
        items={query.data?.items.map((group) => group.latest)}
      />
      <VStack ref={ref} gap={3}>
        <VStack
          gap={3}
          tabIndex={-1}
          ref={results}
          role="region"
          aria-label="Pull request results"
        >
          <Freshness query={query} />
          {query.isPending && (
            <Loading label="Loading pull requests" rows={8} />
          )}
          {query.data && (
            <Text as="p" role="status">
              {params.has("before_id") ? "Older results · " : ""}
              Showing {number.format(query.data.items.length)} of{" "}
              {number.format(query.data.total)} pull request
              {query.data.total === 1 ? "" : "s"}
              {repository ? ` for ${repository}` : ""}.
            </Text>
          )}
          {query.data &&
            (query.data.items.length ? (
              <Table
                aria-label="Pull requests"
                data={query.data.items}
                columns={pullRequestColumns(params.toString(), compact)}
                idKey="pull_request_id"
                density="balanced"
                dividers="rows"
                hasHover
                verticalAlign="top"
              />
            ) : (
              <RequestEmpty filters={filters} noun="pull requests" />
            ))}
          {query.data && (
            <RequestPagination
              filters={filters}
              next={query.data.next_cursor}
              noun="pull requests"
            />
          )}
        </VStack>
      </VStack>
      {!!query.data?.items.length && (
        <Text as="p">
          Results describe the recorded commit. Request another review on GitHub.
        </Text>
      )}
    </>
  );
}
