import { Banner } from "@astryxdesign/core/Banner";
import { Button } from "@astryxdesign/core/Button";
import { Collapsible } from "@astryxdesign/core/Collapsible";
import { Grid } from "@astryxdesign/core/Grid";
import { HStack, VStack } from "@astryxdesign/core/Layout";
import { MetadataList, MetadataListItem } from "@astryxdesign/core/MetadataList";
import { Selector } from "@astryxdesign/core/Selector";
import { Heading, Text } from "@astryxdesign/core/Text";
import { useMediaQuery } from "@astryxdesign/core/hooks";
import { useMutation, useMutationState, useQuery, useQueryClient } from "@tanstack/react-query";
import { useLayoutEffect, useRef, useState } from "react";
import { APIError, read, write, type Team } from "../api";
import type { components } from "../api.generated";
import { IntegerInput, maxJobs } from "../integerInput";
import { effortLabel, providerNames } from "../modelField";
import { pauseEffect, stateNames } from "../models/connectionQueries";
import { isAdmin, ScopedLink as Link, useScope } from "../scope";
import { Form, Freshness, Saved } from "../ui";
import { type DraftStatus, useDraftStatus } from "../unsavedChanges";

type ModelPolicy = components["schemas"]["TeamModelPolicy"];

type ModelConnection = components["schemas"]["ModelConnection"];

type Model = Pick<components["schemas"]["ModelChoice"], "provider" | "model">;

type Fields = {
  connection: ModelConnection;
  model: Model | null;
  effort: string;
  limit: number | null;
};

function modelKey(route: Model | null) {
  return route ? `${route.provider}:${route.model}` : "inherit";
}

function modelLabel(route: Model | null) {
  if (!route) return "Inherit the deployment model";
  return `${providerNames[route.provider]} · ${route.model}`;
}

function fields(policy: ModelPolicy): Fields {
  return {
    connection: policy.connection,
    model:
      policy.provider && policy.model
        ? { provider: policy.provider, model: policy.model }
        : null,
    effort: policy.reasoning_effort ?? "",
    limit: policy.max_concurrency,
  };
}

// A different connection resets the model. A different model resets its effort.
// Keep other fields at their latest saved values when applying edits again.
function changes(base: ModelPolicy, draft: Fields): Partial<Fields> {
  const original = fields(base);
  const connection = original.connection.id !== draft.connection.id;
  const model =
    connection || modelKey(original.model) !== modelKey(draft.model);
  return {
    ...(connection && { connection: draft.connection }),
    ...(model && { model: draft.model }),
    ...((model || draft.effort !== original.effort) && {
      effort: draft.effort,
    }),
    ...(draft.limit !== original.limit && { limit: draft.limit }),
  };
}

// A page change can hide a newer list result while detail is still loading.
// Retain one revision per active selection, never an entire page of accounts.
function useLatestConnection(
  current: ModelConnection,
  ...observations: (ModelConnection | undefined)[]
) {
  const [known, setKnown] = useState(current);
  let latest = known.id === current.id ? known : current;
  for (const item of [current, ...observations]) {
    if (item?.id !== current.id || item === latest || item.revision < latest.revision)
      continue;
    if (item.revision > latest.revision) {
      latest = item;
      continue;
    }
    // First use can verify one provider without changing either revision.
    // A slower policy, list or detail response must not undo that observation.
    for (const account of item.accounts) {
      if (!account.verified) continue;
      const previous = latest.accounts.find(
        (a) => a.provider === account.provider && a.revision === account.revision,
      );
      if (previous && !previous.verified) {
        latest = {
          ...latest,
          accounts: latest.accounts.map((a) => (a === previous ? account : a)),
        };
      }
    }
  }
  if (latest !== known) setKnown(latest);
  return latest;
}

function connectionLabel(connection: ModelConnection) {
  return `${connection.name} (#${connection.id}) · revision ${connection.revision}`;
}

function parallelJobs(count: number) {
  return `${count} parallel job${count === 1 ? "" : "s"}`;
}

function connectionStatus(connection: ModelConnection) {
  return `${stateNames[connection.state]} · ${parallelJobs(connection.max_concurrency)}`;
}

function recordedAccount(connection: ModelConnection, provider: Model["provider"]) {
  const account = connection.accounts.find((item) => item.provider === provider);
  if (!account?.verified) return "No identity recorded";
  return account.label || "Identity recorded";
}

function Comparison({
  original,
  saved,
  draft,
  latest,
}: {
  original: Fields;
  saved: Fields;
  draft: Fields;
  latest: ModelConnection;
}) {
  const rows = [
    ["Connection", (value: Fields) => connectionLabel(value.connection)],
    ["Model", (value: Fields) => modelLabel(value.model)],
    ["Reasoning", (value: Fields) => effortLabel(value.effort) || "Inherited"],
    [
      "Maximum parallel jobs",
      (value: Fields) => value.limit ?? "Enter a limit",
    ],
  ] as const;
  return (
    <MetadataList label={{ position: "top" }}>
      {rows.map(([label, display]) =>
        display(original) === display(saved) &&
        display(original) === display(draft) ? null : (
          <MetadataListItem key={label} label={label}>
            Original {display(original)} · Saved {display(saved)} · Your draft{" "}
            {display(draft)}
          </MetadataListItem>
        ),
      )}
      {latest.revision !== draft.connection.revision && (
        <MetadataListItem label="Selected connection update">
          <VStack gap={1}>
            <Text>When selected {connectionStatus(draft.connection)}</Text>
            <Text>Now {connectionLabel(latest)} · {connectionStatus(latest)}</Text>
          </VStack>
        </MetadataListItem>
      )}
    </MetadataList>
  );
}

// A role refresh remounts the team view and reselecting a tab replaces the
// location. Neither changes the account and team that own the save.
function useSaveKey(teamId: number) {
  return ["save-team-model-policy", useScope().current.id, teamId];
}

function accessDenied(error: unknown) {
  return error instanceof APIError && [401, 403].includes(error.status);
}

function TeamModelEditor({
  policy,
  reportDraft,
}: {
  policy: ModelPolicy;
  reportDraft: (status: DraftStatus) => void;
}) {
  const scope = useScope();
  const client = useQueryClient();
  const admin = isAdmin(scope.current.role);
  const size = useMediaQuery("(pointer: coarse)") ? "lg" : "md";
  const [edit, setEdit] = useState<{ base: ModelPolicy; draft: Fields } | null>(
    null,
  );
  const [after, setAfter] = useState(0);
  const actions = useRef<HTMLDivElement>(null);
  const focusAfterReconcile = useRef(false);
  useLayoutEffect(() => {
    if (!focusAfterReconcile.current) return;
    focusAfterReconcile.current = false;
    const invalid = actions.current
      ?.closest("form")
      ?.querySelector<HTMLElement>('[aria-invalid="true"]');
    (invalid ?? actions.current)?.focus();
  }, [edit]);
  const selectedId = edit?.draft.connection.id ?? policy.connection.id;
  const connections = useQuery({
    queryKey: [
      "model-connections",
      "team-options",
      policy.team_id,
      after,
      "scoped",
      scope.key,
    ],
    queryFn: ({ signal }) =>
      read<components["schemas"]["ConnectionPage"]>(
        `/api/model-connections?team_id=${policy.team_id}&after_id=${after}`,
        signal,
      ),
    enabled: admin,
  });
  const page = connections.data?.items ?? [];
  const listed = page.find((c) => c.id === selectedId);
  const offPage = admin && selectedId !== policy.connection.id && !listed;
  const selectedConnection = useQuery({
    queryKey: [
      "model-connections",
      "detail",
      String(selectedId),
      "scoped",
      scope.key,
    ],
    queryFn: ({ signal }) =>
      read<ModelConnection>(
        scope.path(`/api/model-connections/${selectedId}`),
        signal,
      ),
    enabled: offPage && connections.isSuccess,
    retry: false,
  });
  const detail = selectedConnection.data;
  const observed = useLatestConnection(
    edit?.draft.connection ?? policy.connection,
    listed,
    detail,
    policy.connection,
    edit?.base.connection,
  );
  const assigned = useLatestConnection(
    policy.connection,
    page.find((c) => c.id === policy.connection.id),
    observed,
    edit?.base.connection,
  );
  const latest = observed.id === assigned.id ? assigned : observed;
  const saved = { ...policy, connection: assigned };
  const original = edit?.base ?? saved;
  const draft = edit?.draft ?? fields(saved);
  const selected = draft.connection;
  const conflict =
    original.revision !== saved.revision ||
    original.connection.revision !== assigned.revision ||
    latest.revision !== selected.revision;
  const choice = selected.allowed_routes.find(
    (route) => modelKey(route) === modelKey(draft.model),
  );
  const draftProvider = draft.model?.provider ??
    (policy.provider === null ? policy.effective_provider : null);
  const invalidModel = !choice && draft.model !== null;
  const invalidEffort = choice
    ? !choice.reasoning_efforts.includes(draft.effort)
    : !!draft.effort;
  const invalidConnection =
    selected.id !== policy.connection.id && selected.state !== "enabled";
  const teamPolicy = ["team-model-policy", policy.team_id];
  const policyKey = [...teamPolicy, "scoped", scope.key];
  const save = useMutation({
    mutationKey: useSaveKey(policy.team_id),
    meta: { scope: scope.key },
    // Fail offline immediately. Never queue a policy write for a later session.
    networkMode: "always",
    mutationFn: () =>
      write<ModelPolicy>(`/api/teams/${policy.team_id}/model-policy`, "PUT", {
        connection_id: selected.runtime_key === "shared" ? null : selected.id,
        provider: choice?.provider ?? null,
        model: choice?.model ?? null,
        reasoning_effort: choice ? draft.effort : null,
        max_concurrency: draft.limit,
        expected_revision: original.revision,
        expected_connection_revision: selected.revision,
        reason: "Team model policy updated",
      } satisfies components["schemas"]["TeamModelUpdate"]),
    onSuccess: async (saved) => {
      await client.cancelQueries({ queryKey: policyKey });
      client.setQueryData<ModelPolicy>(policyKey, (current) => {
        if (!current || current.revision > saved.revision) return current;
        if (
          current.revision === saved.revision &&
          current.connection.revision > saved.connection.revision
        )
          return current;
        return saved;
      });
      setEdit(null);
      // Other access scopes must read their own copy, never the PUT response.
      void client.invalidateQueries({ queryKey: teamPolicy });
      void client.invalidateQueries({ queryKey: ["audit"] });
    },
  });
  // Pass this to mutate so a late rejection after leaving the page cannot
  // reset a different editor. A slow refresh must not block draft recovery.
  function onError(error: Error) {
    if (!(error instanceof APIError)) return;
    if (accessDenied(error)) {
      setEdit(null);
      void client.resetQueries({ queryKey: ["team", String(policy.team_id)] });
      void client.resetQueries({ queryKey: policyKey });
      void client.resetQueries({ queryKey: ["me"] });
      return;
    }
    void client.invalidateQueries({ queryKey: policyKey });
    if (offPage) void selectedConnection.refetch();
    else if (admin) void connections.refetch();
  }
  function change(values: Partial<Fields>, base = original) {
    save.reset();
    const next = { ...draft, ...values };
    setEdit(
      Object.keys(changes(base, next)).length ? { base, draft: next } : null,
    );
  }
  function reconcile(keep: boolean) {
    const edits = keep ? changes(original, draft) : {};
    if (edits.connection) edits.connection = latest;
    change({ ...fields(saved), ...edits }, saved);
    focusAfterReconcile.current = true;
  }
  const canSave =
    edit &&
    !save.isPending &&
    !conflict &&
    draft.limit !== null &&
    !invalidModel &&
    !invalidEffort &&
    !invalidConnection;
  useDraftStatus(reportDraft, save.isPending ? "saving" : edit ? "editing" : null);
  const form = (
    <Form
      onSubmit={(event) => {
        event.preventDefault();
        if (canSave) save.mutate(undefined, { onError });
      }}
    >
      {admin && (
        <>
          <Freshness query={connections} quiet />
          {offPage && connections.isSuccess && (
            <Freshness query={selectedConnection} quiet />
          )}
          <Selector
            size={size}
            label="Assigned connection"
            presentation="adaptive"
            hasSearch={page.length > 10}
            isDisabled={save.isPending}
            options={(listed ? page : [selected, ...page]).map((c) => ({
              value: String(c.id),
              label:
                `${c.name} (#${c.id})` +
                (c.state === "enabled" ? "" : " (paused or unavailable)"),
            }))}
            value={String(selected.id)}
            onChange={(value) => {
              const connection = page.find((c) => c.id === Number(value));
              if (connection && connection.id !== selected.id)
                change({ connection, model: null, effort: "" });
            }}
            status={
              invalidConnection
                ? { type: "error", message: "Choose an enabled connection." }
                : undefined
            }
          />
          {(after > 0 || connections.data?.next_after_id) && (
            <HStack gap={3} wrap="wrap" vAlign="center" hAlign="between">
              <Button
                size={size}
                label="First connections"
                variant="secondary"
                type="button"
                isDisabled={after === 0 || save.isPending}
                onClick={() => setAfter(0)}
              />
              <Button
                size={size}
                label="Next connections"
                variant="secondary"
                type="button"
                isDisabled={!connections.data?.next_after_id || save.isPending}
                onClick={() => setAfter(connections.data?.next_after_id ?? 0)}
              />
            </HStack>
          )}
        </>
      )}
      <Grid gap={4} columns={{ minWidth: 240, max: 2, repeat: "fit" }}>
        <Selector
          size={size}
          label="Model"
          presentation="adaptive"
          hasSearch={selected.allowed_routes.length > 10}
          isDisabled={save.isPending}
          options={[
            null,
            ...selected.allowed_routes,
            ...(invalidModel ? [draft.model] : []),
          ].map((route) => ({
            value: modelKey(route),
            label: modelLabel(route),
          }))}
          value={modelKey(draft.model)}
          onChange={(value) => {
            const route = selected.allowed_routes.find(
              (c) => modelKey(c) === value,
            );
            change({
              model: route ?? null,
              effort: route?.reasoning_efforts[0] ?? "",
            });
          }}
          status={
            invalidModel
              ? {
                  type: "error",
                  message:
                    "This model is no longer available. Choose another model.",
                }
              : !choice && invalidEffort
                ? {
                    type: "error",
                    message:
                      "Select a model for your reasoning choice, or discard your changes.",
                  }
                : undefined
          }
          statusVariant="detached"
        />
        {choice && (
          <Selector
            size={size}
            label="Reasoning"
            presentation="adaptive"
            isRequired
            isDisabled={save.isPending}
            options={choice.reasoning_efforts.map((value) => ({
              value,
              label: effortLabel(value),
            }))}
            value={draft.effort}
            onChange={(effort) => change({ effort })}
            status={
              invalidEffort
                ? {
                    type: "error",
                    message: draft.effort
                      ? `${effortLabel(draft.effort)} is no longer available. Choose another level.`
                      : "Select an allowed reasoning level.",
                  }
                : undefined
            }
            statusVariant="detached"
          />
        )}
      </Grid>
      {!selected.allowed_routes.length && (
        <Text as="p" color="secondary">
          This connection allows only the deployment model. An administrator can
          add models its provider account offers.
        </Text>
      )}
      {admin && (
        <IntegerInput
          max={maxJobs}
          size={size}
          label="Maximum parallel jobs for this team"
          description="One review can use several jobs. Lower limits apply as running jobs finish."
          isDisabled={save.isPending}
          value={draft.limit}
          onChange={(limit) => change({ limit })}
        />
      )}
      {edit && !conflict && (
        <Text as="p">
          {draftProvider
            ? `Recorded account for ${providerNames[draftProvider]} · ${recordedAccount(latest, draftProvider)}`
            : "The deployment model determines which provider account is used."}
        </Text>
      )}
      <Text as="p" color="secondary">
        New reviews use the saved policy. Queued and running reviews keep their
        account and model.
      </Text>
      {conflict && !save.isPending && (
        <>
          <Banner
            status="warning"
            title="The saved policy or connection changed"
            description="Review the differences. Keep your edits to apply them to the latest values, then save."
          />
          <Comparison
            original={fields(original)}
            saved={fields(saved)}
            draft={draft}
            latest={latest}
          />
        </>
      )}
      {save.isError && !conflict && (
        <Text as="p" role="alert">
          {save.error instanceof APIError
            ? save.error.message
            : "Could not confirm the save. Check your connection and try again."}
        </Text>
      )}
      <HStack ref={actions} tabIndex={-1} gap={3} wrap="wrap" align="center">
        <Button
          size={size}
          type="submit"
          label={save.isPending ? "Saving…" : "Save model policy"}
          variant="primary"
          isDisabled={!canSave}
        />
        {conflict && !save.isPending ? (
          <>
            <Button
              size={size}
              type="button"
              label="Keep my changes"
              onClick={() => reconcile(true)}
            />
            <Button
              size={size}
              type="button"
              label="Use saved values"
              variant="secondary"
              onClick={() => reconcile(false)}
            />
          </>
        ) : (
          edit && (
            <Button
              size={size}
              type="button"
              label="Discard changes"
              variant="ghost"
              isDisabled={save.isPending}
              onClick={() => reconcile(false)}
            />
          )
        )}
        {save.isSuccess && <Saved>Team model policy saved.</Saved>}
      </HStack>
    </Form>
  );
  return (
    <>
      <PolicySummary policy={saved} />
      <Collapsible
        defaultIsOpen={false}
        trigger={
          <HStack minHeight={44} vAlign="center">
            Change the team's model policy
          </HStack>
        }
      >
        <VStack gap={4} maxWidth={700} paddingBlock={3}>
          {form}
        </VStack>
      </Collapsible>
    </>
  );
}

export function TeamModels({
  team,
  maintain,
  reportDraft,
}: {
  team: Team;
  maintain: boolean;
  reportDraft: (status: DraftStatus) => void;
}) {
  const scope = useScope();
  const failure = useMutationState({
    filters: { mutationKey: useSaveKey(team.id) },
    select: ({ state, meta }) => {
      if (state.status !== "error") return null;
      if (accessDenied(state.error)) return "denied";
      // The original editor shows inline feedback. After a scope change
      // report only the outcome, without carrying over the server message.
      if (meta?.scope === scope.key) return null;
      return state.error instanceof APIError && state.error.status < 500
        ? "rejected"
        : "unconfirmed";
    },
  }).at(-1);
  const query = useQuery({
    queryKey: ["team-model-policy", team.id, "scoped", scope.key],
    queryFn: ({ signal }) =>
      read<ModelPolicy>(`/api/teams/${team.id}/model-policy`, signal),
  });
  const policy = query.data;
  return (
    <VStack gap={4} as="section">
      <Heading level={2}>Model and account</Heading>
      {failure && (
        <Banner
          status="error"
          title={
            failure === "unconfirmed"
              ? "Could not confirm the save"
              : "Model policy not saved"
          }
          description={
            failure === "denied"
              ? "Access was denied and the draft was discarded. Check your permissions before trying again."
              : "Your access changed. Check the latest policy before trying again."
          }
        />
      )}
      <Freshness query={query} />
      {policy &&
        (maintain ? (
          <TeamModelEditor policy={policy} reportDraft={reportDraft} />
        ) : (
          <PolicySummary policy={policy} />
        ))}
    </VStack>
  );
}

function recoveryInstructions(connection: ModelConnection) {
  if (connection.state === "needs_attention") {
    return "A platform owner must reconcile this connection after a runtime restart.";
  }
  if (connection.can_manage) return "Open the connection to check the next step.";
  return connection.team_id === null ? "Contact a platform owner." : "Contact a team maintainer.";
}

function PolicySummary({ policy }: { policy: ModelPolicy }) {
  const { connection, effective_provider: provider } = policy;
  const shared = connection.team_id === null;
  const narrow = useMediaQuery("(max-width: 768px)");
  return (
    <>
      <MetadataList
        orientation={narrow ? "horizontal" : "vertical"}
        columns="multi"
        label={{ position: "top" }}
      >
        <MetadataListItem label="Model">
          {modelLabel({ provider, model: policy.effective_model })}
        </MetadataListItem>
        <MetadataListItem label="Reasoning">
          {effortLabel(policy.effective_reasoning_effort)}
        </MetadataListItem>
        <MetadataListItem label="Model source">
          {policy.provider === null
            ? "Inherited from the deployment model"
            : "Team model policy"}
        </MetadataListItem>
        <MetadataListItem label="Connection">
          <Link to={`/model-connections/${connection.id}?team_id=${policy.team_id}`}>
            {connection.name}
          </Link>
        </MetadataListItem>
        <MetadataListItem label="Status">
          {stateNames[connection.state]}
        </MetadataListItem>
        <MetadataListItem label={`${providerNames[provider]} account`}>
          {recordedAccount(connection, provider)}
        </MetadataListItem>
        <MetadataListItem label="Account managed by">
          {shared ? "Platform owner" : "Team maintainers and administrators"}
        </MetadataListItem>
        <MetadataListItem label="Team capacity">
          {parallelJobs(policy.max_concurrency)} across connections
        </MetadataListItem>
        <MetadataListItem label="Connection capacity">
          {parallelJobs(connection.max_concurrency)} {shared ? "shared by its teams" : "for this team"}
        </MetadataListItem>
      </MetadataList>
      {connection.state !== "enabled" && (
        <Text as="p">
          {connection.state === "disabled"
            ? pauseEffect
            : "New reviews cannot start on this connection."}{" "}
          {recoveryInstructions(connection)}
        </Text>
      )}
    </>
  );
}
