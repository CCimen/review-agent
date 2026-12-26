import { Collapsible } from "@astryxdesign/core/Collapsible";
import { HStack, VStack } from "@astryxdesign/core/Layout";
import { Link as AstryxLink } from "@astryxdesign/core/Link";
import { MetadataList, MetadataListItem } from "@astryxdesign/core/MetadataList";
import { Heading, Text } from "@astryxdesign/core/Text";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useState } from "react";
import { useParams } from "react-router-dom";
import { APIError, read } from "../api";
import type { components } from "../api.generated";
import { providerNames } from "../modelField";
import { ConnectionQuota } from "../modelQuota";
import { ScopedLink as Link, useScope } from "../scope";
import { ConfirmAction } from "../shared/ConfirmAction";
import { Freshness, time } from "../ui";
import { ConnectionEditor } from "./ConnectionEditor";
import { ConnectionLogin } from "./ConnectionLogin";
import { PauseConnection } from "./PauseConnection";
import {
  type Connection,
  stateNames,
  useConnectionRefresh,
  connectionKey,
} from "./connectionQueries";

type Runtime = components["schemas"]["ConnectionRuntime"];

const accountObservations: Record<components["schemas"]["AccountAvailability"], string> = {
  available: "One credential found",
  disconnected: "No credential found",
  multiple_accounts: "Multiple credentials · Operator action required",
  identity_unavailable: "Account identity unavailable",
  isolation_required: "Private credential storage required",
};

function ConnectionContent({ connection }: { connection: Connection }) {
  const scope = useScope();
  const refresh = useConnectionRefresh();
  const [editing, setEditing] = useState(false);
  const runtime = useQuery({
    queryKey: ["model-runtime", connection.id, "scoped", scope.key],
    queryFn: ({ signal }) =>
      read<Runtime>(
        scope.path(`/api/model-connections/${connection.id}/runtime`),
        signal,
      ),
    enabled: connection.can_manage,
    retry: false,
    staleTime: 60_000,
  });
  const body = { expected_revision: connection.revision };
  const base = `/api/model-connections/${connection.id}`;
  const client = useQueryClient();
  const onConfirmed = () => Promise.all([
    refresh(),
    client.invalidateQueries({ queryKey: ["me"] }),
  ]);
  return (
    <>
      <HStack gap={3} wrap="wrap" vAlign="center" hAlign="between">
        <VStack gap={3} maxWidth="100%">
          <Heading level={1} maxLines={3}>{connection.name}</Heading>
          <Text as="p">
            {connection.team_name
              ? `Dedicated to ${connection.team_name}`
              : "Platform-owned shared connection"}
          </Text>
        </VStack>
        <Link to="/model-connections">All connections</Link>
      </HStack>
      <VStack gap={4}>
        <MetadataList
          orientation="horizontal"
          columns="multi"
          label={{ position: "top" }}
        >
          <MetadataListItem label="Status">
            {stateNames[connection.state]}
          </MetadataListItem>
          <MetadataListItem label="Concurrent jobs">
            {connection.max_concurrency}
          </MetadataListItem>
          {connection.queued_jobs !== null && (
            <MetadataListItem
              label={
                connection.team_id === null
                  ? "Total workload on this connection"
                  : "Review workload"
              }
            >
              {connection.queued_jobs} queued · {connection.leased_jobs}{" "}
              claimed · {connection.active_executions} unfinished executions
            </MetadataListItem>
          )}
        </MetadataList>
        <VStack gap={2} maxWidth={760}>
          {connection.queued_jobs === null && (
            <Text as="p">
              Shared accounts are managed by a platform owner.
            </Text>
          )}
          {!!connection.active_executions && (
            <Text as="p">
              Unfinished executions reserve capacity until Hermes records
              completion. If this count remains after reviews stop, ask a
              platform owner to pause the connection and use “Recover after
              a runtime restart” below.
            </Text>
          )}
          {connection.state === "disabled" ? (
            <Text as="p">
              New dispatch is paused. Reviews already running can finish.
            </Text>
          ) : null}
          {connection.queued_jobs ||
          connection.leased_jobs ||
          connection.active_executions ? (
            <Text as="p">
              Account changes require these reviews to finish or be
              cancelled. <Link to="/history">View reviews</Link>.
            </Text>
          ) : null}
        </VStack>
        {connection.can_manage ? (
          <>
            <Freshness query={runtime} quiet />
            {runtime.data?.configured === false ? (
              <VStack gap={3}>
                <Text as="p">
                  Provider control is not configured for this runtime.
                  Existing review execution can continue.
                </Text>
                <AstryxLink
                  href="https://ccimen.github.io/review-agent/docs/admin-panel#managed-model-connections"
                  target="_blank"
                  rel="noreferrer"
                >
                  Open setup instructions
                </AstryxLink>
              </VStack>
            ) : null}
            <HStack gap={3} wrap="wrap" vAlign="center">
              {connection.state === "enabled" ? (
                <PauseConnection
                  key={connection.revision}
                  connection={connection}
                  onConfirmed={onConfirmed}
                />
              ) : connection.state === "disabled" ? (
                <ConfirmAction
                  key={`enabled:${connection.revision}`}
                  label="Enable connection"
                  path={scope.path(`${base}/enabled`)}
                  body={{ ...body, enabled: true }}
                  description="Verify the recorded account and allow queued reviews to run."
                  onConfirmed={onConfirmed}
                />
              ) : null}
              {connection.state === "disabled" &&
              runtime.data?.configured ? (
                <ConfirmAction
                  key={`reconcile:${connection.revision}`}
                  label="Record current accounts"
                  path={scope.path(`${base}/reconcile`)}
                  body={body}
                  description="Record an account connected or removed by the operator in this runtime. Queued and running reviews must be cleared first. The connection stays paused."
                  onConfirmed={onConfirmed}
                />
              ) : null}
            </HStack>
          </>
        ) : null}
      </VStack>
      <VStack gap={4} as="section">
        <Heading level={2}>Provider accounts</Heading>

        {connection.accounts.map((account) => {
          const status = runtime.data?.accounts.find(
            (item) => item.provider === account.provider,
          )?.availability;
          return (
            <MetadataList
              key={account.provider}
              columns="multi"
              title={<Heading level={3}>{providerNames[account.provider]}</Heading>}
            >
              <MetadataListItem label="Account record">
                {account.verified
                  ? `Recorded · Revision ${account.revision}`
                  : "No identity recorded"}
                {account.label ? (
                  <Text type="supporting" display="block">
                    {account.label}
                  </Text>
                ) : null}
              </MetadataListItem>
              <MetadataListItem label="Last recorded check">
                {account.observed_at ? time(account.observed_at) : "Unknown"}
              </MetadataListItem>
              {connection.can_manage ? (
                <MetadataListItem label="Runtime observation">
                  {runtime.data?.configured === false
                    ? "Control not configured"
                    : status
                      ? accountObservations[status]
                      : runtime.isPending ? "Checking…" : "Unavailable"}
                </MetadataListItem>
              ) : null}
            </MetadataList>
          );
        })}
        <Text as="p" color="secondary">
          {connection.accounts.length
            ? "These observations describe local credentials. They do not confirm provider availability or remaining quota."
            : "No provider account records are available for this connection."}
        </Text>
      </VStack>
      <ConnectionQuota connection={connection} />
      {connection.can_manage && connection.state !== "retired" ? (
        <ConnectionLogin
          connection={connection}
          configured={runtime.data?.configured === true}
        />
      ) : null}
      {connection.can_manage ? (
        <Collapsible
          defaultIsOpen={false}
          trigger={
            <HStack gap={3} wrap="wrap" vAlign="center">
              Anthropic and operator-managed credentials
            </HStack>
          }
        >
          <VStack gap={4}>
            <Text as="p">
              Pause this connection, clear queued and running reviews, then
              have the platform operator connect or remove the authorized
              provider credential in this runtime's private Hermes home.
              Choose Record current accounts before enabling it.
            </Text>
            <Text as="p">
              Anthropic API keys are supported. Provider secrets are never
              entered in this console.
            </Text>
          </VStack>
        </Collapsible>
      ) : null}
      {scope.current.role === "owner" &&
      (connection.state === "needs_attention" ||
        connection.state === "authenticating" ||
        !!connection.active_executions) ? (
        <Collapsible
          defaultIsOpen={false}
          trigger={
            <HStack gap={3} wrap="wrap" vAlign="center">
              Recover after a runtime restart
            </HStack>
          }
        >
          <VStack gap={4}>
            <Text as="p">
              Stop and restart this connection's complete runtime, including
              its provider control and login service. Confirm the old
              processes have stopped, then cancel remaining queued or
              claimed reviews. Recovery closes interrupted operations and
              records the current accounts.
            </Text>
            <ConfirmAction
              key={`recover:${connection.revision}`}
              label="Confirm restart and reconcile"
              path={scope.path(`${base}/reconcile`)}
              body={{ ...body, runtime_restarted: true }}
              description="I confirm all old runtime, login, and provider-control processes for this connection have stopped. The connection stays paused after recovery."
              onConfirmed={onConfirmed}
            />
          </VStack>
        </Collapsible>
      ) : null}
      {connection.can_configure &&
      ["enabled", "disabled"].includes(connection.state) ? (
        <Collapsible
          isOpen={editing}
          onOpenChange={setEditing}
          trigger={
            <HStack minHeight={44} vAlign="center">
              Edit name, capacity, and allowed models
            </HStack>
          }
        >
          <VStack gap={4}>
            <ConnectionEditor
              key={connection.team_id ?? "shared"}
              connection={connection}
              modelLookup={
                editing && runtime.isPending ? "loading"
                  : editing && runtime.data?.configured ? "ready" : "unavailable"
              }
            />
          </VStack>
        </Collapsible>
      ) : null}
      {connection.can_configure &&
      connection.runtime_key !== "shared" &&
      connection.state === "disabled" ? (
        <Collapsible
          defaultIsOpen={false}
          trigger={
            <HStack gap={3} wrap="wrap" vAlign="center">
              Retire this connection
            </HStack>
          }
        >
          <VStack gap={4}>
            <ConfirmAction
              key={`retire:${connection.revision}`}
              label="Retire connection"
              path={scope.path(`${base}/retire`)}
              body={body}
              description="Assign its teams elsewhere and clear queued or running reviews first. Review and audit history remain available."
              danger
              onConfirmed={onConfirmed}
            />
          </VStack>
        </Collapsible>
      ) : null}
    </>
  );
}

export function ModelConnectionPage() {
  const { connectionId } = useParams();
  const scope = useScope();
  const query = useQuery({
    queryKey: connectionKey(connectionId, scope.key),
    queryFn: ({ signal }) =>
      read<Connection>(
        scope.path(`/api/model-connections/${connectionId}`),
        signal,
      ),
    retry: false,
  });
  useEffect(() => {
    document.title = `Review Agent · ${query.data?.name ?? "Model connection"}`;
  }, [query.data?.name]);
  return (
    <>
      <Freshness query={query} />
      {query.data && !(query.error instanceof APIError && query.error.status === 404) ? (
        <ConnectionContent key={query.data.id} connection={query.data} />
      ) : null}
    </>
  );
}
