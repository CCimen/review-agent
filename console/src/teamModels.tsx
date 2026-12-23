import { Banner } from "@astryxdesign/core/Banner";
import { Button } from "@astryxdesign/core/Button";
import { Collapsible } from "@astryxdesign/core/Collapsible";
import { Dialog } from "@astryxdesign/core/Dialog";
import { Grid } from "@astryxdesign/core/Grid";
import { useMediaQuery } from "@astryxdesign/core/hooks";
import { HStack, VStack } from "@astryxdesign/core/Layout";
import {
  MetadataList,
  MetadataListItem,
} from "@astryxdesign/core/MetadataList";
import { NumberInput } from "@astryxdesign/core/NumberInput";
import { Selector } from "@astryxdesign/core/Selector";
import { Heading, Text } from "@astryxdesign/core/Text";
import {
  useMutation,
  useMutationState,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import {
  useContext,
  useLayoutEffect,
  useRef,
  useState,
  type InputHTMLAttributes,
} from "react";
import { useBeforeUnload, useBlocker } from "react-router-dom";
import { APIError, read, write, type Team } from "./api";
import type { components } from "./api.generated";
import { SignOutGuard } from "./console";
import { effortLabel, providerNames } from "./modelField";
import { isAdmin, ScopedLink as Link, useScope } from "./scope";
import { Form, Freshness, Saved } from "./ui";

type ModelPolicy = components["schemas"]["TeamModelPolicy"];
type ModelConnection = components["schemas"]["ModelConnection"];
type Model = Pick<components["schemas"]["ModelChoice"], "provider" | "model">;
type Fields = {
  connection: ModelConnection;
  model: Model | null;
  effort: string;
  limit: number | null;
};

const maxJobs = 2_147_483_647;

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
  let latest = current;
  for (const item of [known, ...observations]) {
    if (item?.id === current.id && item.revision > latest.revision)
      latest = item;
  }
  if (latest.id !== known.id || latest.revision > known.revision)
    setKnown(latest);
  return latest;
}

function connectionLabel(connection: ModelConnection) {
  return `${connection.name} (#${connection.id}) · revision ${connection.revision}`;
}

function parallelJobs(count: number) {
  return `${count} parallel job${count === 1 ? "" : "s"}`;
}

function connectionStatus(connection: ModelConnection) {
  return `${connection.state.replaceAll("_", " ")} · ${parallelJobs(connection.max_concurrency)}`;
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

function UnsavedChanges({ pending }: { pending: boolean }) {
  const signOutGuard = useContext(SignOutGuard);
  const [signOut, setSignOut] = useState<(() => void) | null>(null);
  useLayoutEffect(() => {
    if (!signOutGuard) return;
    signOutGuard.current = (logout) => setSignOut(() => logout);
    return () => {
      signOutGuard.current = null;
    };
  }, [signOutGuard]);
  const blocker = useBlocker(
    ({ currentLocation, nextLocation }) =>
      currentLocation.pathname !== nextLocation.pathname ||
      currentLocation.search !== nextLocation.search,
  );
  useBeforeUnload((event) => {
    event.preventDefault();
    event.returnValue = true;
  });
  const leave = signOut ?? blocker.proceed;
  if (!leave) return null;
  function stay() {
    setSignOut(null);
    blocker.reset?.();
  }
  return (
    <Dialog
      isOpen
      width={440}
      aria-labelledby="discard-policy-title"
      onOpenChange={(open) => {
        if (!open) stay();
      }}
    >
      <VStack padding={5} gap={4}>
        <Heading level={2} id="discard-policy-title">
          {pending ? "Leave while saving?" : "Discard model policy changes?"}
        </Heading>
        <Text>
          {pending
            ? "The save may still finish. If it fails after you leave, your changes will be lost."
            : "Leaving this page will discard your unsaved changes for this team."}
        </Text>
        <HStack gap={3} hAlign="end" wrap="wrap">
          <Button
            type="button"
            label={pending ? "Stay on page" : "Keep editing"}
            onClick={stay}
          />
          <Button
            type="button"
            label={
              signOut ? "Sign out" : pending ? "Leave page" : "Discard and leave"
            }
            variant="destructive"
            onClick={() => {
              setSignOut(null);
              leave();
            }}
          />
        </HStack>
      </VStack>
    </Dialog>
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

function TeamModelEditor({ policy }: { policy: ModelPolicy }) {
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
  const form = (
    <Form
      onSubmit={(event) => {
        event.preventDefault();
        if (canSave) save.mutate(undefined, { onError });
      }}
    >
      {edit && <UnsavedChanges pending={save.isPending} />}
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
        <NumberInput
          size={size}
          label="Maximum parallel jobs for this team"
          description="One review can use several jobs. Lower limits apply as running jobs finish."
          isIntegerOnly
          isRequired
          isDisabled={save.isPending}
          isWheelEnabled={false}
          min={1}
          max={maxJobs}
          value={draft.limit}
          onChange={(limit) => {
            // Keep keyboard steps, but never submit a value clamped on blur or Enter.
            if (draft.limit !== null) change({ limit });
          }}
          status={
            draft.limit === null
              ? {
                  type: "error",
                  message: `Enter a whole number from 1 to ${maxJobs}.`,
                }
              : undefined
          }
          statusVariant="detached"
          {...({
            required: true,
            // NumberInput otherwise commits on blur. Protect a typed draft when a refresh arrives first.
            onInput: (event) => {
              const text = event.currentTarget.value;
              const limit = Number(text);
              change({
                limit:
                  /^\d+$/.test(text) && limit >= 1 && limit <= maxJobs
                    ? limit
                    : null,
              });
            },
          } satisfies InputHTMLAttributes<HTMLInputElement>)}
        />
      )}
      <Text as="p" color="secondary">
        New reviews use the updated model. Queued and running reviews keep their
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
}: {
  team: Team;
  maintain: boolean;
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
          <TeamModelEditor policy={policy} />
        ) : (
          <PolicySummary policy={policy} />
        ))}
    </VStack>
  );
}

function PolicySummary({ policy }: { policy: ModelPolicy }) {
  return (
    <>
      <MetadataList
        orientation="horizontal"
        columns="multi"
        label={{ position: "top" }}
      >
        <MetadataListItem label="Connection">
          <Link
            to={`/model-connections/${policy.connection.id}?team_id=${policy.team_id}`}
          >
            {policy.connection.name}
          </Link>{" "}
          · {policy.connection.team_id ? "Dedicated" : "Shared"}
        </MetadataListItem>
        <MetadataListItem label="Model">
          {modelLabel({
            provider: policy.effective_provider,
            model: policy.effective_model,
          })}
        </MetadataListItem>
        <MetadataListItem label="Reasoning">
          {effortLabel(policy.effective_reasoning_effort)}
        </MetadataListItem>
        <MetadataListItem label="Team capacity">
          {parallelJobs(policy.max_concurrency)} across connections
        </MetadataListItem>
        <MetadataListItem label="Connection capacity">
          {parallelJobs(policy.connection.max_concurrency)} shared by its teams
        </MetadataListItem>
        <MetadataListItem label="Source">
          {policy.provider === null
            ? "Inherited from the deployment model"
            : "Team model policy"}
        </MetadataListItem>
      </MetadataList>
      {policy.connection.state !== "enabled" ? (
        <Text as="p">
          This connection is paused or needs attention. Open the connection
          to check its status.
        </Text>
      ) : null}
    </>
  );
}
