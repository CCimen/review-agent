import { Banner } from "@astryxdesign/core/Banner";
import { Button } from "@astryxdesign/core/Button";
import { HStack, VStack } from "@astryxdesign/core/Layout";
import { MetadataList, MetadataListItem } from "@astryxdesign/core/MetadataList";
import { Text } from "@astryxdesign/core/Text";
import { useMutation, useMutationState, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { useLocation } from "react-router-dom";
import { APIError, isTemporaryFailure, read, write, type Account } from "../api";
import type { components } from "../api.generated";
import { isAdmin, ScopedLink as Link, teamIdFromPath, useScope } from "../scope";
import { Form, Freshness } from "../ui";
import { EffectiveMode } from "./DocumentationMode";
import { type OwnershipPreview, refreshPolicyLists, usePolicyRefresh } from "./usePolicyRefresh";

type OwnershipAction = {
  repositoryId: number;
  destinationTeamId: number;
  expectedTeamId: number | null;
  missingFromSource?: boolean;
  label: string;
  done: (message: string) => void;
  trackMove?: (repositoryId: number, destinationTeamId: number) => {
    retrying: boolean;
    markUncertain: () => void;
    reject: () => void;
  };
};

// Replace lost focus without interrupting an operator who has moved on.
function focusIfLost(element: HTMLElement | null) {
  // The disabled submit can still hold focus until the next layout.
  const active = document.activeElement;
  if (active === document.body ||
      (active?.matches(":disabled") && element?.closest("form")?.contains(active))) {
    element?.focus();
  }
}

function ownershipMessage(confirmed: OwnershipPreview) {
  return `${confirmed.repository} now belongs to ${confirmed.destination_team_name}`;
}

function currentOwner(preview: OwnershipPreview) {
  return preview.previous_team_id === null
    ? `${preview.repository} is unassigned.`
    : `${preview.repository} is assigned to team #${preview.previous_team_id}.`;
}

function matchesAssignment(
  preview: OwnershipPreview | undefined,
  repositoryId: number,
  destinationTeamId: number,
): preview is OwnershipPreview {
  return preview?.repository_id === repositoryId &&
    preview.destination_team_id === destinationTeamId &&
    Boolean(preview.repository?.trim() && preview.destination_team_name?.trim() && preview.revision);
}

export function OwnershipReceipt({ title, dismiss }: { title: string; dismiss?: () => void }) {
  return (
    <Banner
      ref={focusIfLost}
      tabIndex={-1}
      status="success"
      title={title}
      description="Its retained review history is available to this team."
      collapsible={false}
      isDismissable={!!dismiss}
      onDismiss={dismiss}
    />
  );
}

function ownershipFailure(error: Error, retrying = false) {
  // Rejecting a retry says nothing about an earlier, possibly queued PUT.
  const temporary = isTemporaryFailure(error);
  const uncertain = temporary || retrying;
  return {
    uncertain,
    needsCheck: uncertain || (error instanceof APIError && error.status === 409),
    rejectedRetry: retrying && !temporary ? error.message : undefined,
  };
}

const ownershipKey = ["save-repository-owner"];

export function usePendingOwnershipIds() {
  const { current } = useScope();
  const pending = useMutationState({
    filters: { mutationKey: ownershipKey, status: "pending" },
    select: (mutation) => mutation.options.mutationKey,
  });
  const ids = new Set<number>();
  for (const key of pending) {
    if (key?.[1] === current.id && typeof key[2] === "number") ids.add(key[2]);
  }
  return ids;
}

function useOwnershipChange({
  repositoryId, destinationTeamId, expectedTeamId, label, done, trackMove,
}: OwnershipAction) {
  const refresh = usePolicyRefresh();
  const { current } = useScope();
  // Only the mounted selection may show a receipt or change the URL. If
  // it was replaced, refresh every preview, including a reselected team.
  const complete = useRef<typeof done | null>(null);
  useLayoutEffect(() => {
    complete.current = done;
    return () => { complete.current = null; };
  }, [done]);
  const save = useMutation({
    mutationKey: [...ownershipKey, current.id, repositoryId],
    onMutate: () => trackMove?.(repositoryId, destinationTeamId),
    networkMode: "always",
    retry: false,
    mutationFn: (confirmed: OwnershipPreview) =>
      write(`/api/repository-ownership/${repositoryId}`, "PUT", {
        team_id: destinationTeamId,
        expected_team_id: expectedTeamId,
        expected_documentation_revision: confirmed.revision,
        reason: label,
      } satisfies components["schemas"]["RepositoryAssignment"], AbortSignal.timeout(30_000)),
    onError: (error, _, move) => {
      const failure = ownershipFailure(error, move?.retrying);
      if (failure.uncertain) move?.markUncertain();
      if (!complete.current) {
        // The server may have committed after the new scope loaded its lists.
        void refresh();
        return;
      }
      if (!failure.needsCheck) move?.reject();
    },
    onSuccess: (_, confirmed) => {
      const current = complete.current;
      current?.(ownershipMessage(confirmed));
      void refresh(current ? confirmed : undefined);
    },
  });
  return { save, failure: save.isError ? ownershipFailure(save.error, save.context?.retrying) : undefined };
}

export function OwnershipDocumentationAction(props: OwnershipAction) {
  const { repositoryId, destinationTeamId, expectedTeamId, label } = props;
  const [open, setOpen] = useState(expectedTeamId === null);
  const toggle = useRef<HTMLButtonElement>(null);
  useEffect(() => {
    if (expectedTeamId === null) toggle.current?.focus();
  }, [expectedTeamId]);
  // Keep the write and its observer alive if the preview is collapsed.
  const { save, failure } = useOwnershipChange(props);
  if ([repositoryId, destinationTeamId, expectedTeamId].some(
    (id) => id !== null && (!Number.isSafeInteger(id) || id < 1),
  )) return <Text>Cannot verify the repository or team ID.</Text>;
  return (
    <VStack gap={3}>
      <HStack gap={3}>
        <Button
          ref={toggle}
          label={open ? "Hide preview" : expectedTeamId === null ? label : "Preview move"}
          aria-expanded={open}
          onClick={() => setOpen(!open)}
        />
      </HStack>
      {!open && save.isPending && <Text role="status">Saving assignment…</Text>}
      {!open && save.isError && (
        <Banner
          status="warning"
          title="Could not confirm the assignment"
          description={failure?.uncertain
            ? "The move may already have completed. Reopen the preview to check repository ownership."
            : "Reopen the preview to check repository ownership."}
          collapsible={false}
        >
          {failure?.rejectedRetry && <Text>Retry failed. {failure.rejectedRetry}</Text>}
        </Banner>
      )}
      {open && (
        <OwnershipDocumentationConfirmation
          {...props}
          save={save}
          failure={failure}
          close={() => setOpen(false)}
        />
      )}
    </VStack>
  );
}

function useOwnershipPreview(repositoryId: number, destinationTeamId: number, enabled = true) {
  const scope = useScope();
  return useQuery({
    enabled,
    // Keep the access boundary, but a failed team filter must not cancel
    // this global admin read. Discard its result on unmount.
    queryKey: ["ownership-documentation", repositoryId, destinationTeamId, scope.key],
    gcTime: 0,
    queryFn: ({ signal }) =>
      read<OwnershipPreview>(
        // This admin-only check must see unassigned repositories and ones
        // that have already left the selected team after a lost response.
        `/api/repository-ownership/${repositoryId}/preview?destination_team_id=${destinationTeamId}`,
        AbortSignal.any([signal, AbortSignal.timeout(15_000)]),
      ),
    networkMode: "always",
    retry: false,
    staleTime: 0,
    refetchInterval: false,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
  });
}

type TrackedMove = Pick<OwnershipAction, "repositoryId" | "destinationTeamId"> & {
  view: symbol;
  uncertain?: boolean;
  displaced?: boolean;
};

// The scope can remount on either an access revision or a late team role.
// Keep identifiers, never the old preview, across that boundary.
export function useInterruptedMoves(current: Account | null | undefined) {
  const { pathname, search, state } = useLocation();
  const source = teamIdFromPath(pathname);
  const assigning = pathname === "/teams";
  const params = new URLSearchParams(search);
  // Search, paging and tabs do not settle an in-flight write.
  const repository = assigning ? params.get("assign_repository") : null;
  const sessionFor = (repo: string | null) => JSON.stringify([
    pathname, params.get("team_id"), current?.id, current?.role, repo,
  ]);
  const session = sessionFor(repository);
  const [tracked, setTracked] = useState<{ session: string; moves: TrackedMove[] }>({
    session, moves: [],
  });
  if (tracked.moves.length && tracked.session !== session) {
    // Follow the successful URL cleanup once. Returning to the original
    // assignment later starts a new decision.
    const receipt = assigning && !repository && state?.assignedRepository;
    const retained = receipt && tracked.session === sessionFor(String(receipt));
    setTracked({ session, moves: retained ? tracked.moves : [] });
  }
  if ((!source && !assigning) || !current || !isAdmin(current.role)) return null;

  function replaceMove(move: TrackedMove, replacement?: TrackedMove) {
    setTracked((previous) => ({
      ...previous,
      moves: replacement
        ? previous.moves.map(item => item === move ? replacement : item)
        : previous.moves.filter(item => item !== move),
    }));
  }
  const moves = tracked.session === session ? tracked.moves : [];
  return (view: symbol) => ({
    trackMove(repositoryId: number, destinationTeamId: number) {
      // Rejecting a later attempt does not settle a previous ambiguous write.
      const prior = moves.find(item => item.repositoryId === repositoryId && item.uncertain);
      const move = { repositoryId, destinationTeamId, view };
      setTracked((previous) => ({
        session, moves: [...previous.moves.filter((item) => item.repositoryId !== repositoryId), move],
      }));
      return {
        retrying: prior?.destinationTeamId === destinationTeamId,
        markUncertain: () => replaceMove(move, { ...move, uncertain: true }),
        reject: () => replaceMove(move, prior),
      };
    },
    assignmentId: assigning ? moves[0]?.repositoryId : undefined,
    leaveDestination(repositoryId: number) {
      // Replacing the keyed form loses its error, not the queued request.
      const move = moves.find(item => item.repositoryId === repositoryId && item.view === view);
      if (move?.uncertain && !move.displaced) replaceMove(move, { ...move, displaced: true });
    },
    dismiss: (repositoryId: number) => {
      const match = moves.find((move) => move.repositoryId === repositoryId);
      if (match) replaceMove(match);
    },
    rechecks: moves.filter(move => move.view !== view || move.displaced)
      .map(move => ({ ...move, inForm: move.view === view, dismiss: () => replaceMove(move) })),
  });
}

export function RecheckMove({
  repositoryId, destinationTeamId, uncertain, dismiss, onConfirmed,
}: TrackedMove & { dismiss: () => void; onConfirmed?: () => void }) {
  const pending = usePendingOwnershipIds().has(repositoryId);
  const query = useOwnershipPreview(repositoryId, destinationTeamId, !pending);
  const preview = query.data;
  const verified = !pending && query.isSuccess && query.fetchStatus === "idle" &&
    matchesAssignment(preview, repositoryId, destinationTeamId);
  const confirmed = verified && preview.previous_team_id === destinationTeamId;
  const client = useQueryClient();
  // A lost write can commit after the lists loaded. Do not restart ownership checks.
  useEffect(() => {
    if (confirmed && uncertain) void refreshPolicyLists(client);
  }, [client, confirmed, uncertain]);
  useEffect(() => {
    if (confirmed) onConfirmed?.();
  }, [confirmed, onConfirmed]);
  if (pending) return <Text role="status">Saving assignment for repository #{repositoryId}…</Text>;
  if (query.isPending || query.isFetching) return <Text role="status">Checking repository ownership…</Text>;
  if (confirmed) return <OwnershipReceipt title={ownershipMessage(preview)} dismiss={dismiss} />;
  return (
    <Banner
      status="warning"
      title={`Could not confirm the assignment for repository #${repositoryId}`}
      description={verified ? currentOwner(preview) : "Check who owns the repository before trying again."}
      collapsible={false}
      isDismissable
      onDismiss={dismiss}
      endContent={<Button ref={focusIfLost} label="Refresh assignment preview" onClick={() => void query.refetch()} />}
    >
      {uncertain && verified && (
        <Text wordBreak="break-word">The earlier move to {preview.destination_team_name} may still complete.</Text>
      )}
    </Banner>
  );
}

function OwnershipDocumentationConfirmation({
  repositoryId,
  destinationTeamId,
  expectedTeamId,
  missingFromSource,
  label,
  done,
  close,
  save,
  failure,
}: OwnershipAction & { close: () => void } & ReturnType<typeof useOwnershipChange>) {
  const query = useOwnershipPreview(repositoryId, destinationTeamId);
  // A different target or a return to this page creates a new observer.
  const pending = usePendingOwnershipIds().has(repositoryId);
  const stale = failure?.needsCheck;
  const uncertain = failure?.uncertain;
  // A read can overtake a queued PUT. Permit an explicit retry for this
  // attempt only, without clearing the warning or the refresh action.
  const [checkedFailure, setCheckedFailure] = useState<Error | null>(null);
  const canRetry = uncertain && checkedFailure === save.error;
  // Keep the last confirmed preview mounted during a background refresh,
  // but never show another visit's cache or a failed read as current.
  const confirmedHere = !pending && query.isSuccess && query.isFetchedAfterMount;
  const settled = confirmedHere && query.fetchStatus === "idle";
  const preview = save.isPending ? save.variables : confirmedHere ? query.data : undefined;
  const verified = matchesAssignment(preview, repositoryId, destinationTeamId);
  const ownershipChanged = verified && preview.previous_team_id !== expectedTeamId;
  // A list poll can reveal a transfer before our access changes. Recheck
  // once, and only if a local removal hasn't already updated this preview.
  const [checkedMissing, setCheckedMissing] = useState(false);
  const checkMissing = missingFromSource && !checkedMissing && settled && verified && !ownershipChanged;
  useEffect(() => {
    // A different page or a failed list read does not prove the row returned.
    if (missingFromSource === false) setCheckedMissing(false);
    if (checkMissing) {
      setCheckedMissing(true);
      void query.refetch();
    }
  }, [missingFromSource, checkMissing, query.refetch]);
  const atDestination = ownershipChanged && preview.previous_team_id === destinationTeamId;
  const refresh = usePolicyRefresh();
  const recovered = atDestination && stale && settled;
  useEffect(() => {
    if (!recovered) return;
    save.reset();
    done(ownershipMessage(preview));
    void refresh(preview);
  }, [recovered, preview, save, done, refresh]);
  const canSave = verified && !ownershipChanged && !checkMissing && (!stale || canRetry) && settled && !save.isPending;
  return (
    <Form
      onSubmit={(event) => {
        event.preventDefault();
        if (canSave) save.mutate(preview);
      }}
    >
      <VStack gap={3}>
        <Freshness query={query} interval={false} />
        {pending && !save.isPending && <Text role="status">Saving an assignment for this repository…</Text>}
        {preview && !verified && (
          <Text role="alert">Cannot verify the repository or destination team. Reload before assigning.</Text>
        )}
        {atDestination && !stale && settled && (
          <OwnershipReceipt title={ownershipMessage(preview)} />
        )}
        {ownershipChanged && !atDestination && (
          <Banner
            status="warning"
            ref={focusIfLost}
            tabIndex={-1}
            title="Repository ownership changed"
            description={currentOwner(preview)}
            collapsible={false}
          >
            {preview.previous_team_id === null ? (
              <Text>
                In Repositories, choose{" "}
                <Link to={`/teams?assign_repository=${repositoryId}`}>Assign to a team</Link>.
              </Text>
            ) : (
              <Link to={`/teams/${preview.previous_team_id}?team_id=${preview.previous_team_id}`}>
                Open team #{preview.previous_team_id}
              </Link>
            )}
          </Banner>
        )}
        {verified && !ownershipChanged && (
          <>
            <Text as="p" wordBreak="break-word">
              Move {preview.repository} and its history to {preview.destination_team_name}.
              {expectedTeamId !== null && " The current team will lose access."}
            </Text>
            <Text as="p">
              In Usage, “Current team” groups past requests under the new owner.
              “At request time” keeps the team recorded for each request.
            </Text>
            <MetadataList columns="single" label={{ position: "top" }}>
              <MetadataListItem label="Documentation reviews now">
                <EffectiveMode mode={preview.before} />
              </MetadataListItem>
              <MetadataListItem label="After assignment">
                <EffectiveMode mode={preview.after} />
              </MetadataListItem>
            </MetadataList>
            <Text as="p">
              {preview.account_policy_changed
                ? "The destination team's model and account policy will apply to new requests."
                : "The model and account policy stays the same."}
            </Text>
          </>
        )}
        {save.isError && !ownershipChanged && (
          <Banner
            status={stale ? "warning" : "error"}
            title={
              uncertain
                ? "Could not confirm the assignment"
                : stale
                  ? "Ownership or policy changed"
                  : "Could not move the repository"
            }
            description={canRetry
              ? "Ownership was unchanged at the last check. The earlier request may still complete. Refresh again or confirm to retry."
              : uncertain
                ? "The move may already have completed. Refresh the preview to check who owns the repository before trying again."
                : save.error.message}
            collapsible={false}
          >
            {!canRetry && failure?.rejectedRetry && <Text>Retry failed. {failure.rejectedRetry}</Text>}
          </Banner>
        )}
        <HStack gap={3} wrap="wrap">
          {stale && !ownershipChanged && (
            <Button
              ref={focusIfLost}
              label="Refresh assignment preview"
              tooltip="Check current ownership without sending the assignment again."
              isDisabled={query.isFetching || save.isPending}
              onClick={async () => {
                setCheckedFailure(null);
                const result = await query.refetch();
                if (!result.isSuccess || result.isFetching ||
                    !matchesAssignment(result.data, repositoryId, destinationTeamId)) return;
                if (!uncertain && result.data.previous_team_id !== destinationTeamId) save.context?.reject();
                if (result.data.previous_team_id !== expectedTeamId) return;
                if (uncertain) setCheckedFailure(save.error);
                else save.reset();
              }}
            />
          )}
          <Button
            label={label}
            type="submit"
            variant="primary"
            isDisabled={!canSave}
            isLoading={save.isPending}
          />
          <Button label="Close" isDisabled={save.isPending} onClick={close} />
        </HStack>
      </VStack>
    </Form>
  );
}
