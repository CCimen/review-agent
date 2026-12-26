import { Button } from "@astryxdesign/core/Button";
import { Collapsible } from "@astryxdesign/core/Collapsible";
import { Grid } from "@astryxdesign/core/Grid";
import { HStack, VStack } from "@astryxdesign/core/Layout";
import { Table, pixel, proportional, type TableColumn } from "@astryxdesign/core/Table";
import { Heading, Text } from "@astryxdesign/core/Text";
import { TextInput } from "@astryxdesign/core/TextInput";
import { useQuery } from "@tanstack/react-query";
import { type InputHTMLAttributes, useEffect } from "react";
import { type RepositoryPage, read } from "../api";
import { RepositoryDocumentationSection } from "../documentation/RepositoryDocumentation";
import { RepositoryReviewRequestersSection } from "../reviewRequesters";
import { isAdmin, ScopedLink as Link, ScopedAnchor, useScope } from "../scope";
import {
  Empty,
  Freshness,
  Loading,
  Period,
  Prose,
  Stat,
  number,
  time,
  useFilters,
  useLiveSearch,
} from "../ui";
import { useTableLayout } from "../useTableLayout";
import { RepositoryTabs } from "./RepositoryTabs";
import { useRepositoryRequests } from "./useRepositoryRequests";

export function RepositoriesPage() {
  const scope = useScope();
  const { current } = scope;
  const admin = isAdmin(current.role);
  const maintainedTeam = scope.team?.role === "maintainer" ? scope.team : null;
  const pendingRequests = useRepositoryRequests({ status: "pending", enabled: admin });
  const pending = pendingRequests.data?.pending ?? 0;
  const { params, period, update } = useFilters();
  const search = params.get("search") ?? "";
  const documentationRepositoryId = Number(
    params.get("documentation_repository"),
  );
  const documentationRepository =
    Number.isSafeInteger(documentationRepositoryId) &&
    documentationRepositoryId > 0
      ? documentationRepositoryId
      : null;
  const offset = Math.max(0, Number(params.get("offset")) || 0);
  const requestersRepositoryId = Number(params.get("review_requesters_repository"));
  const requestersRepository = Number.isSafeInteger(requestersRepositoryId) && requestersRepositoryId > 0
    ? requestersRepositoryId : null;
  const { draft, setDraft, flush } = useLiveSearch(search, (value) =>
    update({ search: value }, { replace: true }),
  );
  useEffect(() => {
    document.title = "Review Agent · Repositories";
  }, []);
  const queryParams = new URLSearchParams({
    ...period,
    search,
    offset: String(offset),
    limit: "50",
  });
  const query = useQuery({
    queryKey: ["repositories", queryParams.toString(), "scoped", scope.key],
    queryFn: ({ signal }) =>
      read<RepositoryPage>(
        scope.path(`/api/repositories?${queryParams}`),
        signal,
      ),
  });
  const { compact, ref } = useTableLayout(854);
  const totals = query.data?.totals;
  function showPage(next: number) {
    update({ offset: String(next) }, { preventScrollReset: false });
  }
  function historyURL(repository: string, status = "all") {
    // Repository totals include both code and documentation reviews.
    return `/history?${new URLSearchParams({ repository, ...period, status, purpose: "" })}`;
  }
  type Repository = RepositoryPage["items"][number];
  const outcomes = [
    {
      key: "published_requests",
      status: "published",
      name: "Published",
      width: 108,
    },
    { key: "failed_requests", status: "failed", name: "Failed", width: 94 },
    {
      key: "active_requests",
      status: "active",
      name: "Active now",
      width: 104,
    },
  ] as const;
  function outcomeLink(repo: Repository, outcome: (typeof outcomes)[number]) {
    const value = number.format(repo[outcome.key]);
    return (
      <Link
        key={outcome.key}
        aria-label={`${outcome.name} ${value} for ${repo.repository}`}
        to={historyURL(repo.repository, outcome.status)}
      >
        {compact ? `${outcome.name} ${value}` : value}
      </Link>
    );
  }
  function latestFailures(repo: Repository) {
    if (!repo.latest_failed_prs)
      return <Text color="secondary">None in period</Text>;
    return (
      <Link to={historyURL(repo.repository, "latest_failed")}>
        {number.format(repo.latest_failed_prs)} PR
        {repo.latest_failed_prs === 1 ? "" : "s"} to check
      </Link>
    );
  }
  const repositoryColumns: TableColumn<Repository>[] = [
    {
      key: "repository",
      header: "Repository",
      width: proportional(2, { minWidth: 260 }),
      renderCell: (repo) => (
        <VStack gap={1}>
          <Link to={historyURL(repo.repository)}>
            <Text wordBreak="break-word">{repo.repository}</Text>
          </Link>
          {compact && (
            <>
              <Text type="supporting">
                {number.format(repo.prs_reviewed)}{" "}
                {repo.prs_reviewed === 1 ? "PR" : "PRs"} reviewed
              </Text>
              <HStack gap={3} wrap="wrap" align="center">
                {outcomes.map((outcome) => outcomeLink(repo, outcome))}
                {repo.latest_failed_prs > 0 && latestFailures(repo)}
              </HStack>
            </>
          )}
          <Link
            to={`/repositories?documentation_repository=${repo.repository_id}`}
          >
            Documentation settings
          </Link>
          <Link
            to={`/repositories?review_requesters_repository=${repo.repository_id}`}
          >
            Who can request reviews
          </Link>
          <Text type="supporting">
            {repo.last_activity_at
              ? `Last activity ${time(repo.last_activity_at)}`
              : "No activity in this period"}
          </Text>
          <Text type="supporting">
            {repo.team_id ? (
              <Link to={`/teams/${repo.team_id}?team_id=${repo.team_id}`}>
                {repo.team_name}
              </Link>
            ) : isAdmin(current.role) && Number.isSafeInteger(repo.repository_id) ? (
              <Link to={`/teams?assign_repository=${repo.repository_id}`}>
                Assign to a team
              </Link>
            ) : (
              "Unassigned"
            )}
          </Text>
        </VStack>
      ),
    },
    {
      key: "prs_reviewed",
      header: "PRs reviewed",
      width: pixel(118),
      renderCell: (repo) => <Text>{number.format(repo.prs_reviewed)}</Text>,
    },
    ...outcomes.map((outcome) => ({
      key: outcome.key,
      header: outcome.name,
      width: pixel(outcome.width),
      renderCell: (repo: Repository) => outcomeLink(repo, outcome),
    })),
    {
      key: "latest_failed_prs",
      header: "Latest failures",
      width: pixel(150),
      renderCell: latestFailures,
    },
  ];
  return (
    <>
      <VStack gap={3}>
        <Heading level={1}>Repositories &amp; access</Heading>
        <Text as="p" color="secondary">
          Review activity across your registered repositories.
        </Text>
        {/* The same treatment the team page gives its reporting links: a
            labelled action near the title rather than a bare link pinned to
            the far edge of a header the width of the screen. */}
        <HStack gap={3} wrap="wrap" align="center">
          {admin ? (
            <>
              <Button
                label="Add repository"
                variant="primary"
                href="/access?add=1"
                as={ScopedAnchor}
              />
              <Button
                label={pending ? `Repository requests (${pending})` : "Repository requests"}
                variant="secondary"
                href="/repository-requests"
                as={ScopedAnchor}
              />
            </>
          ) : maintainedTeam ? (
            <Button
              label="Request a repository"
              variant="primary"
              href={`/teams/${maintainedTeam.id}?team_id=${maintainedTeam.id}&request=1`}
              as={ScopedAnchor}
            />
          ) : null}
          <Button
            label="View all reviews"
            variant="secondary"
            href="/history"
            as={ScopedAnchor}
          />
        </HStack>
        {!admin && !maintainedTeam ? (
          <Text as="p" type="supporting">
            {scope.team
              ? `Missing a repository? Ask a maintainer of ${scope.team.name} to request it.`
              : "Missing a repository? Open a team where you are a maintainer to request it."}
          </Text>
        ) : null}
      </VStack>
      <RepositoryTabs role={current.role} />
      {requestersRepository !== null && (
        <RepositoryReviewRequestersSection
          key={`${requestersRepository}:${scope.key}`}
          repositoryId={requestersRepository}
          close={() => update({ review_requesters_repository: "" })}
        />
      )}
      {documentationRepository !== null && (
        <RepositoryDocumentationSection
          repositoryId={documentationRepository}
          close={() => update({ documentation_repository: "" })}
        />
      )}
      <HStack gap={4} wrap="wrap" align="end">
        <TextInput
          label={"Find a repository"}
          id="repo-search"
          startIcon="search"
          hasClear
          width={280}
          placeholder="owner/repository"
          value={draft}
          onChange={(value) => setDraft(value)}
          onEnter={flush}
          {...({
            maxLength: 200,
            list: "repository-name-options",
          } satisfies InputHTMLAttributes<HTMLInputElement>)}
        />
        <datalist id="repository-name-options">
          {query.data?.items.map((repo) => (
            <option key={repo.repository} value={repo.repository} />
          ))}
        </datalist>
        <Period period={period} change={(value) => update({ days: value })} />
      </HStack>
      <Freshness query={query} />
      {query.isPending && <Loading label="Loading repositories" rows={6} />}
      {/* With nothing matching, six zeroes and a sentence explaining what
          they would have counted say less than the empty state below. */}
      {query.data && totals && query.data.total > 0 && (
        <>
          {/* One row, as on Activity; three columns left half the width
              between figures that belong together. */}
          <Grid gap={4} columns={{ minWidth: 134, max: 6, repeat: "fit" }}>
            <Stat label="Repositories" value={query.data.total} />
            <Stat label="PRs reviewed" value={totals.prs_reviewed} />
            <Stat label="Published reviews" value={totals.published_requests} />
            <Stat label="Failed requests" value={totals.failed_requests} />
            <Stat label="Active now" value={totals.active_requests} />
            <Stat
              label="Needs attention"
              value={totals.latest_failed_prs}
              attention
            />
          </Grid>
          <Prose>
            <Text as="p" color="secondary">
              Totals cover all {query.data.total}{" "}
              {query.data.total === 1 ? "repository" : "repositories"}
              {search ? ` matching “${search}”` : ""} across both review
              purposes in the selected period.
              “Needs attention” counts PRs whose most recent request failed.
            </Text>
          </Prose>
        </>
      )}
      {query.data &&
        (query.data.items.length ? (
          <VStack gap={4} ref={ref}>
            <Text type="supporting" display="block">
              Requests started in the selected period. Active work is the
              current total.
            </Text>
            <Table
              aria-label="Repository statistics"
              data={query.data.items}
              columns={compact ? repositoryColumns.slice(0, 1) : repositoryColumns}
              idKey="repository"
              density="balanced"
              dividers="rows"
              hasHover
              verticalAlign="top"
            />
          </VStack>
        ) : (
          <Empty
            title={search ? "No matching repositories" : "No repositories yet"}
          >
            {search ? (
              <VStack gap={3} hAlign="center">
                <Text color="secondary">
                  No repository matches “{search}”. Try another name.
                </Text>
                <Button
                  label={"Clear the search"}
                  variant="secondary"
                  onClick={() => update({ search: "" })}
                />
              </VStack>
            ) : admin ? (
              "Add a repository, or approve a team's request, to start reviews. With automatic activation, a repository also appears after its first /review."
            ) : (
              "Repositories appear here once they are assigned to your team. A team maintainer can request one."
            )}
          </Empty>
        ))}
      {query.data && (offset > 0 || query.data.has_more) && (
        <HStack gap={3} wrap="wrap" vAlign="center" hAlign="between">
          <Button
            label={"Previous"}
            variant="secondary"
            type="button"
            isDisabled={offset === 0}
            onClick={() => showPage(Math.max(0, offset - 50))}
          />
          <Text>Page {Math.floor(offset / 50) + 1}</Text>
          <Button
            label={"Next"}
            variant="secondary"
            type="button"
            isDisabled={!query.data.has_more || offset >= 10000}
            onClick={() => showPage(offset + 50)}
          />
        </HStack>
      )}
      <Collapsible
        defaultIsOpen={false}
        trigger={
          <HStack gap={3} wrap="wrap" vAlign="center">
            How these counts work
          </HStack>
        }
      >
        <VStack gap={4}>
          <Text as="p">
            <strong>PRs reviewed</strong> counts distinct PRs with a published
            review from a request started in this period.{" "}
            <strong>Published reviews</strong> counts those requests, including
            repeat reviews. <strong>Failed requests</strong> includes failures
            later recovered by another request. <strong>Latest failures</strong>{" "}
            counts PRs whose most recent request failed in this period.
          </Text>
          <Text as="p">
            Publication means a result reached GitHub. It does not mean the PR
            is approved, defect-free, or fully covered. These statistics reflect
            retained Review Agent records.
          </Text>
        </VStack>
      </Collapsible>
    </>
  );
}
