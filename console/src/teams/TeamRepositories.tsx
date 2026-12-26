import { Button } from "@astryxdesign/core/Button";
import { Collapsible } from "@astryxdesign/core/Collapsible";
import { Grid } from "@astryxdesign/core/Grid";
import { HStack, VStack } from "@astryxdesign/core/Layout";
import { MetadataList, MetadataListItem } from "@astryxdesign/core/MetadataList";
import { Selector } from "@astryxdesign/core/Selector";
import { Table, pixel, proportional, type TableColumn } from "@astryxdesign/core/Table";
import { Heading, Text } from "@astryxdesign/core/Text";
import { TextInput } from "@astryxdesign/core/TextInput";
import { useMutation, useQuery } from "@tanstack/react-query";
import { type InputHTMLAttributes, useEffect, useLayoutEffect, useRef, useState } from "react";
import { useSearchParams } from "react-router-dom";
import {
  type Team,
  type TeamPage,
  type TeamRepositoryPage,
  APIError,
  isTemporaryFailure,
  read,
  write,
} from "../api";
import type { components } from "../api.generated";
import {
  OwnershipDocumentationAction,
  OwnershipReceipt,
  RecheckMove,
  usePendingOwnershipIds,
} from "../documentation/RepositoryOwnership";
import { isAdmin, ScopedLink as Link, ScopedAnchor, useScope } from "../scope";
import { ConfirmAction } from "../shared/ConfirmAction";
import { Empty, Form, Freshness, time } from "../ui";
import { useTableLayout } from "../useTableLayout";
import type { usePageMoves } from "./usePageMoves";
import { useTeamRefresh } from "./useTeamRefresh";

export function TeamRepositories({
  interruptedMoves,
  team,
  maintain,
}: {
  interruptedMoves: ReturnType<typeof usePageMoves>["interruptedMoves"];
  team: Team;
  maintain: boolean;
}) {
  const scope = useScope();
  const refresh = useTeamRefresh();
  const [params] = useSearchParams();
  const requested = params.get("request") === "1";
  const [after, setAfter] = useState(0);
  const [repository, setRepository] = useState("");
  const [destination, selectDestination] = useState("");
  /** The repository a move started from, so the panel names its subject and
   *  the confirmation applies to it rather than to whichever row is found. */
  const [moving, setMoving] = useState<(TeamRepository & { after: number }) | null>(null);
  function setDestination(value: string) {
    if (moving && value !== destination) interruptedMoves?.leaveDestination(moving.repository_id);
    selectDestination(value);
  }
  const pending = usePendingOwnershipIds();
  const transferring = moving !== null && pending.has(moving.repository_id);
  const checking = interruptedMoves?.rechecks.some(move => move.repositoryId === moving?.repository_id);
  const [teamSearch, setTeamSearch] = useState("");
  const [moved, setMoved] = useState<{ message: string; repositoryId: number } | null>(null);
  const destinationSearch = useRef<HTMLInputElement>(null);
  useEffect(() => {
    if (moving) destinationSearch.current?.focus();
  }, [moving]);
  const admin = isAdmin(scope.current.role);
  const query = useQuery({
    queryKey: ["team-repositories", team.id, after, "scoped", scope.key],
    queryFn: ({ signal }) =>
      read<TeamRepositoryPage>(
        `/api/teams/${team.id}/repositories?after_id=${after}`,
        signal,
      ),
  });
  const destinations = useQuery({
    queryKey: ["teams", "destination", teamSearch, "scoped", scope.key],
    queryFn: ({ signal }) =>
      read<TeamPage>(
        `/api/teams?limit=20&search=${encodeURIComponent(teamSearch)}`,
        signal,
      ),
    enabled: admin && teamSearch.length >= 2,
  });
  const submit = useMutation({
    mutationFn: () =>
      write(`/api/teams/${team.id}/repository-requests`, "POST", {
        repository,
        reason: "Repository access requested",
      } satisfies components["schemas"]["RepositorySubmission"]),
    onSuccess: async () => {
      setRepository("");
      await refresh();
    },
  });
  type TeamRepository = TeamRepositoryPage["items"][number];
  const { compact, ref, textScale } = useTableLayout(admin ? 900 : 700);
  const table = useRef<HTMLTableElement>(null);
  useLayoutEffect(() => {
    const active = document.activeElement;
    if (active instanceof HTMLElement && table.current?.contains(active) && active.matches(":focus-visible")) {
      active.scrollIntoView({ block: "nearest", inline: "nearest" });
    }
  }, [compact]);
  const reviewState = (repo: TeamRepository) => repo.enabled ? "Enabled" : "Disabled";
  const githubAccess = (repo: TeamRepository) => repo.access?.replaceAll("_", " ") ?? "Not granted";
  function identity(repo: TeamRepository) {
    return (
      <VStack gap={2}>
        <Link to={`/history?repository=${encodeURIComponent(repo.repository)}&team_id=${team.id}`}>
          <Text weight="medium" wordBreak="break-word">{repo.repository}</Text>
        </Link>
        <Text color="secondary" type="supporting">Assigned {time(repo.assigned_at)}</Text>
        {compact && (
          <MetadataList label={{ position: textScale > 1.25 ? "top" : "start" }}>
            <MetadataListItem label="Review Agent">{reviewState(repo)}</MetadataListItem>
            <MetadataListItem label="GitHub access">{githubAccess(repo)}</MetadataListItem>
            <MetadataListItem label="Profile">
              <Text wordBreak="break-word">{repo.profile ?? "—"}</Text>
            </MetadataListItem>
          </MetadataList>
        )}
        <Link to={`/repositories?documentation_repository=${repo.repository_id}&team_id=${team.id}`}>Documentation settings</Link>
        <Link to={`/repositories?review_requesters_repository=${repo.repository_id}&team_id=${team.id}`}>Who can request reviews</Link>
      </VStack>
    );
  }
  function actions(repo: TeamRepository) {
    const refreshOwnership = () => refresh(["ownership-documentation", repo.repository_id]);
    return (
      <VStack gap={1} hAlign="start">
        {moving?.repository_id === repo.repository_id ? (
          <Text type="supporting">{checking ? "Check the earlier move above" :
            destination ? "Confirm the move above" : "Choose a destination above"}</Text>
        ) : (
          <Button
            label="Move to team"
            isDisabled={transferring || pending.has(repo.repository_id)}
            variant="ghost"
            size="sm"
            onClick={() => {
              setDestination("");
              setTeamSearch("");
              if (moved) interruptedMoves?.dismiss(moved.repositoryId);
              setMoved(null);
              setMoving({ ...repo, after });
            }}
          />
        )}
        <ConfirmAction
          label="Remove repository"
          canConfirm={!pending.has(repo.repository_id)}
          path={`/api/teams/${team.id}/repositories/${repo.repository_id}/remove`}
          onConfirmed={refreshOwnership}
          onError={(error) => {
            // Removal may have committed even if the response was lost.
            if (isTemporaryFailure(error)) void refreshOwnership();
          }}
          description={`Disable reviews for ${repo.repository} and remove its team ownership. Stored review history is retained for platform administrators.`}
          danger
          variant="ghost"
          size="sm"
        />
      </VStack>
    );
  }
  // Keep links and confirmations in the same cell when the panel changes width.
  const repositoryColumn: TableColumn<TeamRepository> = {
    key: "repository",
    header: "Repository",
    width: compact ? proportional(1) : proportional(2, { minWidth: admin ? 460 : 260 }),
    renderCell: (repo) => (
      <Grid columns={admin && !compact ? 2 : 1} gap={3} align="start">
        {identity(repo)}
        {admin && actions(repo)}
      </Grid>
    ),
  };
  const scaledWidth = (width: number) => pixel(Math.ceil(width * textScale));
  const repositoryColumns: TableColumn<TeamRepository>[] = compact ? [repositoryColumn] : [
    repositoryColumn,
    { key: "enabled", header: "Review Agent", width: scaledWidth(120), renderCell: reviewState },
    { key: "access", header: "GitHub access", width: scaledWidth(140), renderCell: githubAccess },
    { key: "profile", header: "Profile", width: scaledWidth(144), renderCell: (repo) => repo.profile ?? "—" },
  ];
  return (
    <>
      <Heading level={2}>Repositories</Heading>
      <Text as="p">Each repository belongs to one team.</Text>
      {maintain ? (
        <Collapsible
          key={query.data ? (query.data.items.length ? "listed" : "empty") : "loading"}
          defaultIsOpen={requested || query.data?.items.length === 0}
          trigger={
            <HStack gap={3} wrap="wrap" vAlign="center">
              Request a repository
            </HStack>
          }
        >
          <VStack gap={4}>
            <Form
              onSubmit={(event) => {
                event.preventDefault();
                submit.mutate();
              }}
            >
              <TextInput
                label={"GitHub repository"}
                hasAutoFocus={requested}
                isRequired={true}
                width="min(100%, 420px)"
                placeholder="owner/repository or https://github.com/owner/repository"
                value={repository}
                onChange={(value) => setRepository(value)}
                {...({
                  required: true,
                  maxLength: 260,
                } satisfies InputHTMLAttributes<HTMLInputElement>)}
              />

              <Text as="p" color="secondary">
                An owner or admin checks the GitHub App&rsquo;s access, then
                assigns the repository to this team and enables reviews. Submit
                even if you are unsure the App has access; the administrator
                arranges it. Follow the decision in the Requests tab.
              </Text>
              {submit.isError ? (
                <Text as="p" role="alert">
                  {submit.error instanceof APIError && submit.error.status === 422
                    ? "Enter the repository as owner/repository or its GitHub address, for example example-org/service."
                    : submit.error.message}
                </Text>
              ) : null}
              {submit.isSuccess ? (
                <Text as="p" role="status">
                  Request submitted. Follow its status in{" "}
                  <Link
                    to={`/teams/${team.id}?tab=requests&team_id=${team.id}`}
                  >
                    Repository requests
                  </Link>
                  .
                </Text>
              ) : null}
              <HStack gap={3} wrap="wrap" align="center">
                <Button
                  label={String(
                    submit.isPending ? "Submitting…" : "Submit request",
                  )}
                  variant="primary"
                  type="submit"
                  isDisabled={submit.isPending}
                />
              </HStack>
            </Form>
          </VStack>
        </Collapsible>
      ) : (
        <Text as="p" color="secondary">
          Team maintainers request repositories for this team. Ask a
          maintainer if a repository is missing.
        </Text>
      )}
      {admin ? (
        <Collapsible
          isOpen={moving !== null}
          isDisabled={transferring}
          onOpenChange={(open) => {
            if (!open) {
              setMoving(null);
              setDestination("");
            }
          }}
          trigger={
            <HStack gap={3} wrap="wrap" vAlign="center">
              {moving
                ? `Moving ${moving.repository} to another team`
                : "Move a repository to another team"}
            </HStack>
          }
        >
          <VStack gap={4}>
            <Text as="p" color="secondary">
              {moving
                ? `Choose the team that should own ${moving.repository}. Its review history follows the repository.`
                : "Choose Move on a repository below, then pick the team that should own it. Review history follows the repository."}
            </Text>

            <TextInput
              ref={destinationSearch}
              label="Find destination team"
              isDisabled={transferring}
              placeholder="Type at least two characters"
              value={teamSearch}
              onChange={(value) => {
                setTeamSearch(value);
                setDestination("");
              }}
              {...({
                maxLength: 80,
              } satisfies InputHTMLAttributes<HTMLInputElement>)}
            />

            {teamSearch.length >= 2 ? (
              <>
                <Freshness query={destinations} />
                <Selector
                  label={"Destination"}
                  isDisabled={transferring}
                  options={[
                    { value: "", label: "Choose a team" },
                    ...(destinations.data?.items ?? [])
                      .filter((item) => item.id !== team.id)
                      .map((item) => ({ value: String(item.id), label: item.name })),
                  ]}
                  value={destination}
                  onChange={(value) => setDestination(value)}
                />
                {destinations.data?.next_after_id ? (
                  <Text as="p" color="secondary">
                    Refine the name to find more teams.
                  </Text>
                ) : null}
              </>
            ) : null}
            {moving && destination && !checking ? (
              <OwnershipDocumentationAction
                key={`${scope.current.id}:${team.id}:${moving.repository_id}:${destination}`}
                label="Confirm move"
                repositoryId={moving.repository_id}
                destinationTeamId={Number(destination)}
                expectedTeamId={team.id}
                missingFromSource={moving.after === after && query.isSuccess
                  ? !query.data.items.some(row => row.repository_id === moving.repository_id)
                  : undefined}
                trackMove={interruptedMoves?.trackMove}
                done={(message) => {
                  setMoved({ message, repositoryId: moving.repository_id });
                  setMoving(null);
                  selectDestination("");
                }}
              />
            ) : null}
          </VStack>
        </Collapsible>
      ) : null}
      {interruptedMoves?.rechecks.map(move => move.inForm && <RecheckMove key={move.repositoryId} {...move} />)}
      {admin && moved && (
        <OwnershipReceipt title={moved.message} dismiss={() => {
          interruptedMoves?.dismiss(moved.repositoryId);
          setMoved(null);
        }} />
      )}
      <Freshness query={query} />
      {query.data?.items.length ? (
        <VStack
          gap={4}
          ref={ref}
          role="region"
          aria-label="Team repositories"
        >
          <Table
            ref={table}
            aria-label="Team repositories"
            data={query.data.items}
            columns={repositoryColumns}
            idKey="repository_id"
            density="balanced"
            dividers="rows"
            hasHover
            verticalAlign="top"
          />
        </VStack>
      ) : query.data ? (
        <Empty title="No repositories assigned">
          <VStack gap={3} hAlign="center">
            <Text color="secondary">
              {isAdmin(scope.current.role)
                ? "Reviews for this team appear once it owns a repository."
                : maintain
                  ? "Request a repository above. An administrator then verifies its GitHub access and approves it."
                  : "A team maintainer can request repository access."}
            </Text>
            {isAdmin(scope.current.role) ? (
              <Button
                label="Assign a repository"
                variant="secondary"
                href="/repositories?team_id="
                as={ScopedAnchor}
              />
            ) : null}
          </VStack>
        </Empty>
      ) : null}
      {after || query.data?.next_after_id ? (
        <HStack gap={3} wrap="wrap" vAlign="center" hAlign="between">
          <Button
            label={"First page"}
            variant="secondary"
            type="submit"
            isDisabled={!after}
            onClick={() => setAfter(0)}
          />
          <Button
            label={"Next"}
            variant="secondary"
            type="submit"
            isDisabled={!query.data?.next_after_id}
            onClick={() => setAfter(query.data?.next_after_id ?? 0)}
          />
        </HStack>
      ) : null}
    </>
  );
}
