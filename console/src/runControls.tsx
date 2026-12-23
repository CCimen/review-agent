import { Button } from "@astryxdesign/core/Button";
import { Collapsible } from "@astryxdesign/core/Collapsible";
import { Dialog } from "@astryxdesign/core/Dialog";
import { HStack, VStack } from "@astryxdesign/core/Layout";
import { NumberInput } from "@astryxdesign/core/NumberInput";
import { Section } from "@astryxdesign/core/Section";
import { Heading, Text } from "@astryxdesign/core/Text";
import {
  onlineManager,
  useMutation,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import type { InputHTMLAttributes } from "react";
import { useState, useSyncExternalStore } from "react";
import { APIError, type HistoryItem, isTemporaryFailure, read, write } from "./api";
import type { components } from "./api.generated";
import { useScope } from "./scope";
import { Form, time } from "./ui";

type RunControlsResponse = components["schemas"]["RunControls"];
type RunAction = "release_retry" | "cancel" | "mark_stalled";

const labels: Record<RunAction, string> = {
  release_retry: "Remove retry delay",
  cancel: "Cancel review",
  mark_stalled: "Mark as stalled",
};

const summaries: Record<RunAction, string> = {
  release_retry:
    "This keeps the same review request and attempt limit. Removing the delay does not bypass a pause, quota limit or the worker queue.",
  cancel:
    "Cancel this review and stop further processing of its queued or running job.",
  mark_stalled:
    "Fail the entire review if its last heartbeat is older than the cutoff and no worker holds a live lease.",
};

// Switching steps removes the focused button, including after a conflict.
function focusStep(heading: HTMLElement | null) {
  if (heading && document.activeElement === document.body) heading.focus();
}

export function RunControls({
  item,
  historyError,
  historyFetching,
}: {
  item: HistoryItem;
  historyError: boolean;
  historyFetching: boolean;
}) {
  const runId = item.id;
  const scope = useScope();
  const queryClient = useQueryClient();
  const [isOpen, setIsOpen] = useState(false);
  const [action, setAction] = useState<RunAction | null>(null);
  const [snapshot, setSnapshot] =
    useState<RunControlsResponse["job"]>(null);
  const [staleAfterMinutes, setStaleAfterMinutes] = useState(15);
  const online = useSyncExternalStore(
    onlineManager.subscribe,
    () => onlineManager.isOnline(),
    () => true,
  );
  const query = useQuery({
    refetchOnReconnect: "always",
    queryKey: ["run-controls", runId, "scoped", scope.key],
    queryFn: ({ signal }) =>
      read<RunControlsResponse>(
        scope.path(`/api/history/${runId}/controls`),
        AbortSignal.any([signal, AbortSignal.timeout(15_000)]),
      ),
  });
  const refreshReview = () =>
    queryClient.invalidateQueries({ queryKey: ["review", String(runId)] });
  const mutation = useMutation({
    // Operator actions must never be replayed automatically on reconnect.
    networkMode: "always",
    retry: false,
    mutationFn: async () => {
      const job = snapshot;
      if (!action || !job)
        throw new Error("Refresh the run controls and try again.");
      return write<RunControlsResponse>(
        scope.path(`/api/history/${runId}/actions`),
        "POST",
        {
          action,
          expected_job_id: job.id,
          expected_lease_generation: job.lease_generation,
          expected_status: job.status,
          expected_available_at: job.available_at,
          reason: labels[action],
          ...(action === "mark_stalled"
            ? { stale_after_minutes: staleAfterMinutes }
            : {}),
        },
        AbortSignal.timeout(30_000),
      );
    },
    onSuccess: (data) => {
      queryClient.setQueryData(
        ["run-controls", runId, "scoped", scope.key],
        data,
      );
      setSnapshot(null);
      setAction(null);
      setIsOpen(false);
      void refreshReview();
      void queryClient.invalidateQueries({ queryKey: ["overview"] });
      void queryClient.invalidateQueries({ queryKey: ["activity"] });
    },
    onError: (error) => {
      if (isTemporaryFailure(error) || (error instanceof APIError && error.status === 409)) {
        setAction(null);
        setSnapshot(null);
        void query.refetch();
        void refreshReview();
      }
    },
  });

  function confirm(nextAction: RunAction) {
    mutation.reset();
    setSnapshot(query.data?.job ?? null);
    setAction(nextAction);
  }

  const controls = query.data;
  const checkingActions = !online || query.fetchStatus !== "idle";
  // History may describe another part. Only the connection and quota
  // apply to the whole review. The job snapshot owns the retry delay.
  const waitReason = !online ? (
    <Text as="p" role="alert">You’re offline. Reconnect to use review actions.</Text>
  ) : (
    !query.isError && controls?.job?.status === "queued" && item.state === "queued" && (
      historyFetching ? (
        <Text as="p">Checking the waiting reason…</Text>
      ) : historyError ? (
        <Text as="p">Could not refresh the waiting reason.</Text>
      ) : (item.model_connection_paused || item.quota_wait_until) ? (
        <Text as="p">
          {item.model_connection_paused && "The model connection is paused. "}
          {item.quota_wait_until &&
            `The next quota check is due ${time(item.quota_wait_until)}.`}
        </Text>
      ) : null
    )
  );
  return (
    <>
      <Button
        label={"Review actions"}
        variant="secondary"
        type="button"
        aria-haspopup="dialog"
        onClick={() => {
          mutation.reset();
          setAction(null);
          setIsOpen(true);
          void query.refetch();
          if (item.state === "queued") void refreshReview();
        }}
      />
      <Dialog
        isOpen={isOpen}
        width={560}
        onOpenChange={(open) => {
          if (!mutation.isPending) setIsOpen(open);
        }}
        aria-labelledby="run-action-heading"
      >
        <Section padding={6}>
          <VStack gap={4}>
            {!action ? (
              <>
                <HStack
                  gap={3}
                  wrap="wrap"
                  vAlign="center"
                  hAlign="between"
                >
                  <Heading level={2} id="run-action-heading" ref={focusStep} tabIndex={-1}>
                    Review actions
                  </Heading>
                  <Button
                    label={"Close"}
                    variant="secondary"
                    type="button"
                    onClick={() => setIsOpen(false)}
                  />
                </HStack>
                <Text as="p" color="secondary">
                  Request #{runId}
                </Text>
                {query.isFetching && (
                  <Text as="p" role="status">
                    Checking available actions…
                  </Text>
                )}
                {query.isError && (
                  <VStack gap={3} role="alert">
                    <Text as="p">Could not check available actions.</Text>
                    <Button
                      label={"Try again"}
                      variant="primary"
                      type="button"
                      onClick={() => void query.refetch()}
                    />
                  </VStack>
                )}
                {mutation.isError && (
                  <Text as="p" role="alert">
                    {isTemporaryFailure(mutation.error)
                      ? "Could not confirm the action. It may have succeeded. Check the latest review status before trying again."
                      : mutation.error.message}
                  </Text>
                )}
                {controls && !query.isError && (
                  <>
                    {waitReason}
                    <HStack gap={3} wrap="wrap" vAlign="center">
                      {controls.actions.release_retry.available && (
                        <VStack gap={3}>
                          <Button
                            label={labels.release_retry}
                            variant="primary"
                            type="button"
                            isDisabled={checkingActions}
                            onClick={() => confirm("release_retry")}
                          />
                          <Text as="p">
                            Remove the scheduled wait for this job. A pause or
                            quota limit can still delay it.
                          </Text>
                        </VStack>
                      )}
                      {controls.actions.cancel.available && (
                        <VStack gap={3}>
                          <Button
                            label={"Cancel review"}
                            variant="destructive"
                            type="button"
                            isDisabled={checkingActions}
                            onClick={() => confirm("cancel")}
                          />
                          <Text as="p">
                            Stop further processing of this request.
                          </Text>
                        </VStack>
                      )}
                    </HStack>
                    {controls.actions.mark_stalled.available && (
                      <Collapsible
                        defaultIsOpen={false}
                        trigger={
                          <HStack gap={3} wrap="wrap" vAlign="center">
                            Advanced actions
                          </HStack>
                        }
                      >
                        <VStack gap={4}>
                          <Text as="p">
                            Mark the review as failed if its heartbeat is
                            stale and no worker holds a live lease.
                          </Text>
                          <Button
                            label={"Mark as stalled"}
                            variant="destructive"
                            type="button"
                            isDisabled={checkingActions}
                            onClick={() => confirm("mark_stalled")}
                          />
                        </VStack>
                      </Collapsible>
                    )}
                    {!Object.values(controls.actions).some(
                      (availability) => availability.available,
                    ) && (
                      <Text as="p">
                        No actions are available for this request in its
                        current state.
                      </Text>
                    )}
                    {controls.audit.length > 0 && (
                      <Collapsible
                        defaultIsOpen={false}
                        trigger={
                          <HStack gap={3} wrap="wrap" vAlign="center">
                            Administrative history ({controls.audit.length})
                          </HStack>
                        }
                      >
                        <VStack gap={4}>
                          <VStack as="ol" gap={3}>
                            {controls.audit.map((event) => (
                              <li key={event.id}>
                                <strong>{labels[event.action]}</strong> by{" "}
                                {event.actor}: {event.reason}
                              </li>
                            ))}
                          </VStack>
                        </VStack>
                      </Collapsible>
                    )}
                  </>
                )}
              </>
            ) : (
              <Form
                method="dialog"
                onSubmit={(event) => {
                  event.preventDefault();
                  if (online && !mutation.isPending) mutation.mutate();
                }}
              >
                <Heading level={2} id="run-action-heading" ref={focusStep} tabIndex={-1}>
                  {labels[action]}
                </Heading>
                <Text as="p">{summaries[action]}</Text>
                {waitReason}
                {action === "mark_stalled" && controls && !query.isError && (
                  <Text as="p">
                    Last review heartbeat: {time(controls.run.last_heartbeat_at)}
                  </Text>
                )}
                {action === "mark_stalled" && (
                  <NumberInput
                    label="Stale after (minutes)"
                    isRequired
                    min={1}
                    max={1440}
                    isIntegerOnly
                    value={staleAfterMinutes}
                    isDisabled={mutation.isPending}
                    onChange={setStaleAfterMinutes}
                    {...({
                      required: true,
                    } satisfies InputHTMLAttributes<HTMLInputElement>)}
                  />
                )}

                {mutation.isError && (
                  <Text as="p" role="alert">
                    {mutation.error.message}
                  </Text>
                )}
                <HStack
                  gap={3}
                  wrap="wrap"
                  vAlign="center"
                  hAlign="between"
                >
                  <Button
                    label={
                      mutation.isPending
                        ? "Saving…"
                        : action === "mark_stalled"
                          ? "Mark review as failed"
                          : labels[action]
                    }
                    variant={action === "release_retry" ? "primary" : "destructive"}
                    isDisabled={!online || mutation.isPending}
                    type="submit"
                  />
                  <Button
                    label={"Go back"}
                    variant="secondary"
                    type="button"
                    isDisabled={mutation.isPending}
                    onClick={() => {
                      setAction(null);
                      mutation.reset();
                    }}
                  />
                </HStack>
              </Form>
            )}
          </VStack>
        </Section>
      </Dialog>
    </>
  );
}
