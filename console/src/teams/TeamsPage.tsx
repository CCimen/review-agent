import { Banner } from "@astryxdesign/core/Banner";
import { Button } from "@astryxdesign/core/Button";
import { HStack, VStack } from "@astryxdesign/core/Layout";
import { Tab, TabList } from "@astryxdesign/core/TabList";
import { Table, pixel, proportional, type TableColumn } from "@astryxdesign/core/Table";
import { Heading, Text } from "@astryxdesign/core/Text";
import { TextInput } from "@astryxdesign/core/TextInput";
import { useQuery } from "@tanstack/react-query";
import {
  type InputHTMLAttributes,
  useCallback,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
} from "react";
import { useSearchParams } from "react-router-dom";
import { type Team, type TeamPage, APIError, read } from "../api";
import {
  OwnershipDocumentationAction,
  OwnershipReceipt,
  RecheckMove,
  usePendingOwnershipIds,
} from "../documentation/RepositoryOwnership";
import { isAdmin, ScopedLink as Link, ScopedAnchor, useScope } from "../scope";
import { Empty, Freshness, useLiveSearch } from "../ui";
import { useTableLayout } from "../useTableLayout";
import { TeamEditor } from "./TeamEditor";
import { type MoveTracker, usePageMoves } from "./usePageMoves";

export function TeamsPage({ interruptedMoves: tracker }: { interruptedMoves: MoveTracker }) {
  const scope = useScope();
  const { view, interruptedMoves } = usePageMoves(tracker, `${scope.directoryKey}:${scope.team?.role ?? ""}`);
  const recheck = interruptedMoves?.rechecks[0];
  const visit = scope.directoryFocus;
  const restored = useRef<typeof visit | null>(null);
  const heading = useRef<HTMLHeadingElement>(null);
  const directoryTable = useRef<HTMLTableElement>(null);
  useLayoutEffect(() => () => {
    // Keep a deliberate focus move across a replacement of this account's list.
    const active = document.activeElement;
    if (!active || active === document.body) return;
    if (active === heading.current) visit.current = "heading";
    else visit.current = active.id.startsWith("team-link-") ? { link: active.id } : "other";
  }, [visit]);
  // A later poll can remove the focused row long after Back has settled.
  const trackRow = useCallback((row: HTMLDivElement | null) => {
    if (!row) return;
    return () => {
      if (row.contains(document.activeElement)) heading.current?.focus();
    };
  }, []);
  const [params, setParams] = useSearchParams();
  const search = params.get("search") ?? "";
  const [adding, setAdding] = useState(false);
  const after = params.get("after_id") ?? "0";
  const requestedRepository = params.get("assign_repository") ?? "";
  const assignRepository =
    isAdmin(scope.current.role) &&
    /^[1-9]\d{0,18}$/.test(requestedRepository) &&
    Number.isSafeInteger(Number(requestedRepository))
      ? Number(requestedRepository)
      : null;
  const [assigned, setAssigned] = useState<{ message: string; repositoryId: number } | null>(null);
  const [selection, setSelection] = useState<{ repo: number; team: number; view: symbol } | null>(null);
  const targetTeam = selection?.view === view && selection.repo === assignRepository ? selection.team : null;
  const pending = usePendingOwnershipIds();
  const assigning = assignRepository !== null && pending.has(assignRepository);
  function clearAssignment(confirmed = false) {
    setSelection(null);
    const next = new URLSearchParams(params);
    next.delete("assign_repository");
    next.delete("repository_name");
    setParams(next, {
      replace: confirmed,
      state: confirmed ? { assignedRepository: assignRepository } : null,
    });
  }
  const { compact, ref } = useTableLayout(assignRepository ? 928 : 712);
  function access(team: Team) {
    if (isAdmin(scope.current.role)) return "Platform admin";
    return scope.directoryRole(team) === "maintainer" ? "Maintainer" : "Viewer";
  }
  function teamLink(team: Team, target: "name" | "requests") {
    const requests = target === "requests";
    return (
      <Link
        id={requests ? undefined : `team-link-${team.id}`}
        to={`/teams/${team.id}?team_id=${team.id}${requests ? "&tab=requests" : ""}`}
        onClick={(event) => {
          if (event.defaultPrevented || event.button !== 0 ||
              event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
          scope.rememberTeam(String(team.id));
        }}
      >
        <HStack as="span" vAlign="center" minHeight={compact ? 44 : undefined}>
          {requests ? (
            compact ? `Pending requests (${team.pending_requests})` : team.pending_requests
          ) : (
            <Text wordBreak="break-word" weight={compact ? "semibold" : undefined}>{team.name}</Text>
          )}
        </HStack>
      </Link>
    );
  }
  const teamColumns: TableColumn<TeamPage["items"][number]>[] = [
    {
      key: "name",
      header: "Team",
      width: proportional(2, { minWidth: 220 }),
      renderCell: (team) => (
        <HStack gap={3} wrap="wrap" hAlign="between" vAlign="start">
          <VStack gap={1} ref={trackRow}>
            {teamLink(team, "name")}
            {compact && (
              <>
                <HStack gap={2} vAlign="center" wrap="wrap">
                  <Text type="supporting">Your access</Text>
                  <Text type="supporting" color="primary" weight="semibold">{access(team)}</Text>
                </HStack>
                <Text type="supporting">
                  {team.repository_count}{" "}
                  {team.repository_count === 1 ? "repository" : "repositories"} ·{" "}
                  {team.member_count}{" "}
                  {team.member_count === 1 ? "member" : "members"}
                </Text>
                {team.pending_requests > 0 && teamLink(team, "requests")}
              </>
            )}
            {team.description ? (
              <Text color="secondary" type="supporting">
                {team.description}
              </Text>
            ) : null}
          </VStack>
          {assignRepository && !recheck && (targetTeam === team.id ? (
            <Text type="supporting">Selected for assignment</Text>
          ) : (
            <Button
              label="Assign to this team"
              isDisabled={assigning}
              aria-expanded={false}
              onClick={() => {
                interruptedMoves?.leaveDestination(assignRepository);
                setSelection({ repo: assignRepository, team: team.id, view });
              }}
            />
          ))}
        </HStack>
      ),
    },
    {
      key: "role",
      header: "Your access",
      width: pixel(128),
      renderCell: access,
    },
    {
      key: "repository_count",
      header: "Repositories",
      align: "end",
      width: pixel(112),
    },
    {
      key: "member_count",
      header: "Members",
      align: "end",
      width: pixel(92),
    },
    {
      key: "pending_requests",
      header: "Pending requests",
      align: "end",
      width: pixel(140),
      renderCell: (team) =>
        team.pending_requests ? teamLink(team, "requests") : "0",
    },
  ];
  const { draft, setDraft, flush } = useLiveSearch(search, (value) => {
    const next = new URLSearchParams(params);
    if (value) next.set("search", value);
    else next.delete("search");
    next.delete("after_id");
    setParams(next, { replace: true, preventScrollReset: true });
  });
  const query = useQuery({
    queryKey: ["teams", "list", search, after, "scoped", scope.directoryKey],
    queryFn: ({ signal }) => {
      const request = AbortSignal.any([signal, AbortSignal.timeout(15_000)]);
      const params = new URLSearchParams({ search, after_id: after });
      return read<TeamPage>(`/api/teams?${params}`, request).catch(error => {
        if (request.reason?.name === "TimeoutError")
          throw new Error("The team list took too long to load.");
        if (error instanceof APIError && error.status >= 500)
          throw new APIError(error.status, "The team list is temporarily unavailable.");
        throw error;
      });
    },
  });
  useEffect(() => {
    document.title = "Review Agent · Teams";
  }, []);
  useLayoutEffect(() => {
    if (restored.current === visit || query.isPending) return;
    const teamId = scope.returnTeamId();
    if (!teamId) return;
    if (visit.current === "other") return;
    const target = visit.current === "heading"
      ? heading.current
      : document.getElementById(visit.current?.link ?? `team-link-${teamId}`);
    // Once a row is available, a refresh must not replay this visit's focus.
    if (target || (query.isSuccess && !query.isFetching)) restored.current = visit;
    // Let a user who started searching during a slow return keep the keyboard.
    if (document.activeElement !== document.body && document.activeElement !== heading.current) return;
    // The request link may have disappeared after approval. Prefer the team name.
    (target ?? heading.current)?.focus();
  }, [visit, query.isPending, query.isSuccess, query.isFetching, scope.returnTeamId]);
  // The compact layout can move the focused row after the list first renders.
  useLayoutEffect(() => {
    const active = document.activeElement;
    if (active && directoryTable.current?.contains(active))
      active.scrollIntoView({ block: "nearest", inline: "nearest" });
  }, [compact]);
  return (
    <>
      <HStack gap={3} wrap="wrap" vAlign="center" hAlign="between">
        <VStack gap={3}>
          <Heading level={1} tabIndex={-1} ref={heading}>Teams</Heading>
          <Text as="p">
            {isAdmin(scope.current.role)
              ? "Platform administration · Manage team membership and repository ownership."
              : "Your teams, repositories, and access."}
          </Text>
        </VStack>
        {isAdmin(scope.current.role) ? (
          <Button
            label={String(adding ? "Close form" : "Create team")}
            variant={adding ? "secondary" : "primary"}
            onClick={() => setAdding(!adding)}
            aria-expanded={adding}
          />
        ) : null}
      </HStack>
      <TabList
        aria-label="Team administration"
        value="/teams"
        onChange={() => {}}
        hasDivider
      >
        <Tab value="/teams" href="/teams" as={ScopedAnchor} label="Teams" />
        <Tab
          value="/repository-requests"
          href="/repository-requests"
          as={ScopedAnchor}
          label="Repository requests"
        />
      </TabList>
      {recheck ? (
        <RecheckMove {...recheck} onConfirmed={assignRepository ? () => clearAssignment(true) : undefined} />
      ) : assigned && !assignRepository && assigned.repositoryId === interruptedMoves?.assignmentId ? (
        <OwnershipReceipt title={assigned.message} dismiss={() => {
          interruptedMoves?.dismiss(assigned.repositoryId);
          setAssigned(null);
        }} />
      ) : null}
      {assignRepository && !recheck ? (
        <Banner
          status="info"
          title={`Assigning repository #${assignRepository}`}
          description="Pick its owning team below. This moves the retained review history; GitHub grants and review activation stay as they are."
          collapsible={false}
        >
          {/* On a phone the header keeps an end-aligned action on its own row
              and squeezes the title into three lines beside it. */}
          <HStack gap={3} wrap="wrap" align="center">
            <Button
              label="Close assignment"
              variant="secondary"
              size="sm"
              isDisabled={assigning}
              onClick={() => clearAssignment()}
            />
          </HStack>
        </Banner>
      ) : null}
      {/* The selected team can leave the table during search or a rename. */}
      {assignRepository && !recheck && targetTeam && (
        <OwnershipDocumentationAction
          key={`${scope.current.id}:${assignRepository}:${targetTeam}`}
          label="Assign to this team"
          repositoryId={assignRepository}
          destinationTeamId={targetTeam}
          expectedTeamId={null}
          trackMove={interruptedMoves?.trackMove}
          done={(message) => {
            setAssigned({ message, repositoryId: assignRepository });
            clearAssignment(true);
          }}
        />
      )}
      {adding ? (
        <VStack gap={4} as="section">
          <Heading level={2}>Create a team</Heading>
          <TeamEditor done={() => setAdding(false)} />
        </VStack>
      ) : null}
      <TextInput
        label={"Find a team"}
        value={draft}
        onChange={(value) => setDraft(value)}
        onEnter={flush}
        startIcon="search"
        hasClear
        width={280}
        {...({
          maxLength: 80,
          list: "team-name-options",
        } satisfies InputHTMLAttributes<HTMLInputElement>)}
      />
      {/* Team names are not guessable, so the field offers the ones the search
          has already found rather than asking the reader to spell one. */}
      <datalist id="team-name-options">
        {query.data?.items.map((team) => (
          <option key={team.id} value={team.name} />
        ))}
      </datalist>
      <Freshness query={query} />
      {/* A team that owns nothing filters activity, repositories and
          statistics to nothing, and the console reported that as a column of
          zeroes without ever naming the cause. Ownership is assigned from the
          repositories page, which is the one place this says so. */}
      {isAdmin(scope.current.role) &&
      query.data?.items.length &&
      query.data.items.every((team) => team.repository_count === 0) ? (
        <Banner
          status="info"
          title={
            query.data.items.length === 1
              ? "This team owns no repositories"
              : "No team owns a repository yet"
          }
          description="Until a repository belongs to a team, choosing that team shows no activity and no statistics, and the usage report has nothing to compare."
          collapsible={false}
        >
          <HStack gap={3} wrap="wrap" align="center">
            <Button
              label="Assign repositories"
              variant="secondary"
              size="sm"
              href="/repositories?team_id="
              as={ScopedAnchor}
            />
          </HStack>
        </Banner>
      ) : null}
      {query.data?.items.length ? (
        <VStack gap={4} ref={ref}>
          <Table
            ref={directoryTable}
            aria-label="Teams"
            data={query.data.items}
            columns={compact ? teamColumns.slice(0, 1) : teamColumns}
            idKey="id"
            density="balanced"
            dividers="rows"
            hasHover
            verticalAlign="top"
          />
        </VStack>
      ) : query.data ? (
        <Empty title={search ? "No matching teams" : "No teams yet"}>
          {search
            ? "Try another team name."
            : isAdmin(scope.current.role)
              ? "Create a team, add its maintainers, then approve their repository requests."
              : "Ask an administrator or team maintainer to add your account to a team."}
        </Empty>
      ) : null}
      {query.data && (after !== "0" || query.data.next_after_id) ? (
        <HStack gap={3} wrap="wrap" vAlign="center" hAlign="between">
          <Button
            label={"First page"}
            variant="secondary"
            type="submit"
            isDisabled={after === "0"}
            onClick={() => {
              const next = new URLSearchParams(params);
              next.delete("after_id");
              setParams(next);
            }}
          />
          <Text>{query.data.total} teams</Text>
          <Button
            label={"Next teams"}
            variant="secondary"
            type="submit"
            isDisabled={!query.data.next_after_id}
            onClick={() => {
              const next = new URLSearchParams(params);
              next.set("after_id", String(query.data?.next_after_id));
              setParams(next);
            }}
          />
        </HStack>
      ) : null}
    </>
  );
}
