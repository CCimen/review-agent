import { Banner } from "@astryxdesign/core/Banner";
import { Button } from "@astryxdesign/core/Button";
import { HStack, VStack } from "@astryxdesign/core/Layout";
import { Tab, TabList } from "@astryxdesign/core/TabList";
import { Heading, Text } from "@astryxdesign/core/Text";
import { useMutationState, useQueryClient } from "@tanstack/react-query";
import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { useSearchParams } from "react-router-dom";
import { isTemporaryFailure } from "../api";
import { AuditLog } from "../audit";
import { RecheckMove } from "../documentation/RepositoryOwnership";
import { TeamDocumentationSection } from "../documentation/TeamDocumentation";
import { isAdmin, ScopedAnchor, teamTab, useScope } from "../scope";
import { Freshness } from "../ui";
import { type DraftStatus, UnsavedChanges } from "../unsavedChanges";
import { Members } from "./Members";
import { RepositoryRequests } from "./RepositoryRequests";
import { teamUpdateKey, teamAccessDenied, TeamEditor } from "./TeamEditor";
import { TeamModels } from "./TeamModels";
import { TeamRepositories } from "./TeamRepositories";
import { type MoveTracker, usePageMoves } from "./usePageMoves";

export function TeamDetail({ interruptedMoves: tracker }: { interruptedMoves: MoveTracker }) {
  const scope = useScope();
  const [params, setParams] = useSearchParams();
  const tab = teamTab(params, scope.current.role);
  const { interruptedMoves } = usePageMoves(tracker, tab);
  const [editor, setEditor] = useState<"open" | "saved" | "checking" | "denied" | null>(null);
  const client = useQueryClient();
  const cache = client.getQueryCache();
  // A visit to another team or an access revision change remounts this page.
  const update = useMutationState({
    filters: { mutationKey: teamUpdateKey(scope.current.id, scope.teamId), exact: true },
    select: ({ state, mutationId }) => ({
      pending: state.status === "pending",
      denial: teamAccessDenied(state.error) ? mutationId : null,
    }),
  }).at(-1);
  const checking = editor === "checking";
  function retryAccess() {
    void client.invalidateQueries({ queryKey: ["me"], exact: true }, { cancelRefetch: true });
    void client.invalidateQueries({ queryKey: scope.teamKey, exact: true }, { cancelRefetch: true });
  }
  useLayoutEffect(() => {
    if (!checking && update?.denial == null) return;
    // Invalidation survives paused or failed reads. Resetting either query
    // would discard a sibling policy draft even if access is unchanged.
    const account = cache.find({ queryKey: ["me"] });
    const team = cache.find({ queryKey: scope.teamKey });
    const verified = () => account?.state.isInvalidated === false && team?.state.isInvalidated === false;
    if (verified()) {
      // A completed check from an earlier visit should not reopen its notice.
      setEditor((previous) => previous === "open" || previous === "checking" ? "denied" : previous);
      return;
    }
    if (!checking) {
      setEditor("checking");
      return;
    }
    return cache.subscribe(() => {
      if (verified()) setEditor("denied");
    });
  }, [checking, update?.denial, cache, scope.teamKey]);
  const editing = editor === "open";
  const [details, setDetails] = useState<DraftStatus>(null);
  const [policy, setPolicy] = useState<DraftStatus>(null);
  const editButton = useRef<HTMLButtonElement>(null);
  const nameInput = useRef<HTMLInputElement>(null);
  useLayoutEffect(() => {
    if (editing) nameInput.current?.focus();
    else if (editor && document.activeElement === document.body)
      editButton.current?.focus();
  }, [editor, editing]);
  const query = scope.teamQuery;
  useEffect(() => {
    if (query.data) document.title = `Review Agent · ${query.data.name}`;
  }, [query.data]);
  const team = query.data;
  const maintain =
    isAdmin(scope.current.role) || team?.role === "maintainer";
  return (
    <>
      {tab === "repositories" && (!query.error || isTemporaryFailure(query.error)) &&
        interruptedMoves?.rechecks.map(move => !move.inForm && <RecheckMove key={move.repositoryId} {...move} />)}
      {team ? (
        <>
          {(details || policy) && (
            <UnsavedChanges
              title={
                details && policy
                  ? "Discard changes to team details and model policy?"
                  : details
                    ? "Discard your edits to this team?"
                    : "Discard model policy changes?"
              }
              pending={details === "saving" || policy === "saving"}
            />
          )}
          <VStack gap={3}>
            <Heading level={1}>{team.name}</Heading>
            <Text as="p" color="secondary">
              {team.description ||
                "Team repositories, membership, and access history."}
            </Text>
            {/* This page owns the team's setup; its reviews and its numbers
                are elsewhere. As one text link at the far edge of a wide
                header they were easy to miss and did not say that statistics
                were among them. */}
            <HStack gap={3} wrap="wrap" align="center">
              <Button
                label="Review activity"
                variant="secondary"
                href={`/?team_id=${team.id}`}
                as={ScopedAnchor}
              />
              <Button
                label="Statistics"
                variant="secondary"
                href={`/overview?team_id=${team.id}`}
                as={ScopedAnchor}
              />
              {isAdmin(scope.current.role) && !checking ? (
                <Button
                  ref={editButton}
                  label={
                    !editing ? "Edit details" : details ? "Discard team edits" : "Close details"
                  }
                  variant={editing ? "secondary" : "ghost"}
                  isDisabled={editor === null ? update?.pending : editing && details === "saving"}
                  aria-expanded={editing}
                  onClick={() => setEditor(editing ? null : "open")}
                />
              ) : null}
            </HStack>
            {(editor === "denied" || checking) && (
              <Banner
                status="error"
                title="Team details not saved"
                description={checking
                  ? "Your team edits were discarded. Editing stays locked until your account and team access are confirmed."
                  : "Access was denied. Your team edits were discarded."}
                collapsible={false}
                endContent={checking &&
                  <Button label="Retry access check" variant="secondary" onClick={retryAccess} />
                }
              />
            )}
            {editing && isAdmin(scope.current.role) ? (
              <TeamEditor
                tab={tab}
                team={team}
                nameInput={nameInput}
                reportDraft={setDetails}
                done={setEditor}
              />
            ) : null}
          </VStack>
          <TabList
            aria-label="Team views"
            value={tab}
            onChange={(value) => {
              const next = new URLSearchParams(params);
              next.set("tab", value);
              next.set("team_id", String(team.id));
              setParams(next);
            }}
            hasDivider
          >
            <Tab value="repositories" label="Repositories" />
            <Tab value="members" label="Members" />
            <Tab value="models" label="Model and account" />
            <Tab value="documentation" label="Documentation" />
            <Tab
              value="requests"
              label={`Requests${team.pending_requests ? ` (${team.pending_requests})` : ""}`}
            />
            {isAdmin(scope.current.role) ? (
              <Tab value="audit" label="Audit log" />
            ) : null}
          </TabList>
          {tab === "members" ? (
            <Members team={team} maintain={maintain} />
          ) : tab === "models" ? (
            <TeamModels
              key={`${team.id}:${scope.key}`}
              team={team}
              maintain={maintain}
              reportDraft={setPolicy}
            />
          ) : tab === "documentation" ? (
            <TeamDocumentationSection key={`${team.id}:${scope.key}`} teamId={team.id} />
          ) : tab === "requests" ? (
            <RepositoryRequests team={team} maintain={maintain} />
          ) : tab === "audit" && isAdmin(scope.current.role) ? (
            <AuditLog teamId={team.id} />
          ) : (
            <TeamRepositories
              key={team.id}
              team={team}
              maintain={maintain}
              interruptedMoves={interruptedMoves}
            />
          )}
        </>
      ) : (
        <Freshness query={query} />
      )}
    </>
  );
}
