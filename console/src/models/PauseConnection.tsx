import { Banner } from "@astryxdesign/core/Banner";
import { Button } from "@astryxdesign/core/Button";
import { Code } from "@astryxdesign/core/CodeBlock";
import { HStack, VStack } from "@astryxdesign/core/Layout";
import { Text } from "@astryxdesign/core/Text";
import { useMediaQuery } from "@astryxdesign/core/hooks";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useRef, useState } from "react";
import { APIError, isTemporaryFailure, read } from "../api";
import type { components } from "../api.generated";
import { useScope } from "../scope";
import { ConfirmAction } from "../shared/ConfirmAction";
import { time } from "../ui";
import { type Connection, connectionKey } from "./connectionQueries";

export function PauseConnection({
  connection,
  onConfirmed,
}: {
  connection: Connection;
  onConfirmed: () => Promise<unknown>;
}) {
  const scope = useScope();
  const base = `/api/model-connections/${connection.id}`;
  const size = useMediaQuery("(pointer: coarse)") ? "lg" : "md";
  const result = useRef<HTMLDivElement>(null);
  const client = useQueryClient();
  // Closing the form must not turn a known denial or conflict into an outage.
  const [mustVerify, setMustVerify] = useState(false);
  function recheck(error?: Error) {
    if (error instanceof APIError && [401, 403].includes(error.status)) {
      void client.invalidateQueries({ queryKey: ["me"] });
    }
    void client.invalidateQueries({
      queryKey: connectionKey(String(connection.id), scope.key),
    });
  }
  // A fresh snapshot for each confirmation. Never reuse names across openings.
  const preview = useMutation({
    networkMode: "always",
    gcTime: 0,
    mutationFn: () =>
      read<components["schemas"]["ConnectionPauseImpact"]>(
        scope.path(`${base}/pause-impact`),
        AbortSignal.timeout(10_000),
      ),
  });
  function check() {
    // Per-call callbacks apply only to the current opening.
    preview.mutate(undefined, {
      onSuccess: ({ revision }) => {
        setMustVerify(revision !== connection.revision);
        if (revision !== connection.revision) recheck();
      },
      onError: (error) => {
        if (isTemporaryFailure(error)) return;
        setMustVerify(true);
        recheck(error);
      },
    });
  }
  const temporary = preview.isError && isTemporaryFailure(preview.error);
  const allowWithoutPreview = temporary && !mustVerify;
  const current = preview.data?.revision === connection.revision;
  return (
    <ConfirmAction
      label="Pause connection"
      size={size}
      path={scope.path(`${base}/enabled`)}
      body={{ expected_revision: connection.revision, enabled: false }}
      description="Pausing stops dispatch, but new requests can still queue. Running reviews can finish. Queued reviews wait on this connection even if their team switches."
      onOpenChange={(open) => (open ? check() : preview.reset())}
      canConfirm={current || allowWithoutPreview}
      onError={(error) => {
        if (!isTemporaryFailure(error)) setMustVerify(true);
        preview.reset();
        recheck(error);
      }}
      onConfirmed={onConfirmed}
    >
      {scope.teamId && connection.team_id === null && (
        <Banner
          status="warning"
          title="Pauses the whole connection"
          description="Only the selected team is shown. Choose All teams to check platform-wide assignments."
        />
      )}
      {connection.runtime_key === "shared" && (
        <Text as="p">
          Repositories without a team also use this default connection.
        </Text>
      )}
      <VStack
        gap={2}
        ref={result}
        tabIndex={-1}
        role="region"
        aria-label="Team assignments"
      >
        {preview.isIdle ? null : preview.isPending ? (
          <Text role="status">Checking team assignments…</Text>
        ) : preview.isError ? (
          <Banner
            status={allowWithoutPreview ? "warning" : "error"}
            title={temporary ? "Team assignments unavailable" : "Cannot verify access"}
            description={
              allowWithoutPreview
                ? "Try again or pause without a preview."
                : "Check your access and reload the connection."
            }
          />
        ) : current && preview.data ? (
          <VStack gap={2} role="status">
            <Text weight="medium">
              {preview.data.team_names.length
                ? "Teams currently assigned in this view"
                : "No teams currently assigned in this view"}
            </Text>
            {preview.data.team_names.length > 0 && (
              <HStack gap={2} wrap="wrap">
                {preview.data.team_names.map((name) => (
                  <Code key={name}>{name}</Code>
                ))}
              </HStack>
            )}
            {preview.data.has_more && (
              <Text>Only the first {preview.data.team_names.length} teams are shown.</Text>
            )}
            <Text type="supporting">
              Checked {time(new Date(preview.submittedAt).toISOString())}.
              Assignments can change before you confirm.
            </Text>
          </VStack>
        ) : (
          <Text role="alert">This connection changed. Reload it before pausing.</Text>
        )}
      </VStack>
      {(temporary || current) && (
        <HStack>
          <Button
            label={temporary ? "Retry" : "Refresh list"}
            size={size}
            type="button"
            variant="secondary"
            onClick={() => {
              result.current?.focus();
              check();
            }}
          />
        </HStack>
      )}
    </ConfirmAction>
  );
}
