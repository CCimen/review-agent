import { Banner } from "@astryxdesign/core/Banner";
import { Button } from "@astryxdesign/core/Button";
import { CheckboxInput } from "@astryxdesign/core/CheckboxInput";
import { Code } from "@astryxdesign/core/CodeBlock";
import { Collapsible } from "@astryxdesign/core/Collapsible";
import { Grid } from "@astryxdesign/core/Grid";
import { useMediaQuery } from "@astryxdesign/core/hooks";
import { HStack, VStack } from "@astryxdesign/core/Layout";
import { Link as AstryxLink } from "@astryxdesign/core/Link";
import {
  MetadataList,
  MetadataListItem,
} from "@astryxdesign/core/MetadataList";
import { Selector } from "@astryxdesign/core/Selector";
import {
  Table,
  TableBody,
  TableCell,
  TableHeader,
  TableHeaderCell,
  TableRow,
} from "@astryxdesign/core/Table";
import { Heading, Text } from "@astryxdesign/core/Text";
import { TextInput } from "@astryxdesign/core/TextInput";
import { VisuallyHidden } from "@astryxdesign/core/VisuallyHidden";
import {
  useMutation,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import type { InputHTMLAttributes } from "react";
import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { useNavigate, useParams, useSearchParams } from "react-router-dom";
import type { TeamPage } from "./api";
import { APIError, isTemporaryFailure, read, write } from "./api";
import type { components } from "./api.generated";
import { IntegerInput, maxJobs } from "./integerInput";
import {
  ModelField,
  defaultProvider,
  effortOptions,
  providerOptions,
  providerNames,
} from "./modelField";
import { ConnectionQuota } from "./modelQuota";
import { routeIdKey, ScopedLink as Link, useScope } from "./scope";
import { ConfirmAction } from "./shared/ConfirmAction";
import { Copy, Empty, Form, Freshness, time } from "./ui";
import { UnsavedChanges } from "./unsavedChanges";

type Connection = components["schemas"]["ModelConnection"];
type ConnectionPage = components["schemas"]["ConnectionPage"];
type ModelChoice = components["schemas"]["ModelChoiceInput"];
type ProviderModel = components["schemas"]["ProviderModel"];
type ModelLogin = components["schemas"]["ModelLogin"];
type Runtime = components["schemas"]["ConnectionRuntime"];

const stateNames: Record<Connection["state"], string> = {
  enabled: "Enabled",
  disabled: "Paused",
  authenticating: "Login in progress",
  needs_attention: "Needs attention",
  retired: "Retired",
};

const accountObservations: Record<components["schemas"]["AccountAvailability"], string> = {
  available: "One credential found",
  disconnected: "No credential found",
  multiple_accounts: "Multiple credentials · Operator action required",
  identity_unavailable: "Account identity unavailable",
  isolation_required: "Private credential storage required",
};

function useConnectionRefresh() {
  const client = useQueryClient();
  return () =>
    Promise.all(
      [
        "model-connections",
        "team-model-policy",
        "model-login",
        "model-runtime",
        "model-quota",
        "audit",
      ].map((key) => client.invalidateQueries({ queryKey: [key] })),
    );
}

export function nextModelProvider(
  choices: readonly ModelChoice[],
  accounts?: Connection["accounts"],
) {
  return (
    choices.at(-1)?.provider ??
    accounts?.find((account) => account.verified)?.provider ??
    defaultProvider
  );
}

type Fields = {
  name: string;
  max_concurrency: number | null;
  allowed_routes: ModelChoice[];
};

function fields(connection?: Connection): Fields {
  return {
    name: connection?.name ?? "",
    max_concurrency: connection?.max_concurrency ?? 4,
    allowed_routes: connection?.allowed_routes ?? [],
  };
}

// The API replaces all routes at once. Never combine lists by row position.
function changes(base: Fields, draft: Fields): Partial<Fields> {
  const routes =
    base.allowed_routes !== draft.allowed_routes &&
    JSON.stringify(base.allowed_routes) !== JSON.stringify(draft.allowed_routes);
  return {
    ...(base.name !== draft.name && { name: draft.name }),
    ...(base.max_concurrency !== draft.max_concurrency && {
      max_concurrency: draft.max_concurrency,
    }),
    ...(routes && { allowed_routes: draft.allowed_routes }),
  };
}

function connectionKey(id: string | undefined, scope: string) {
  return ["model-connections", "detail", routeIdKey(id), "scoped", scope];
}

function ConnectionEditor({
  connection,
  done,
}: {
  connection?: Connection;
  done?: () => void;
}) {
  const scope = useScope();
  const navigate = useNavigate();
  const client = useQueryClient();
  const detail = connectionKey(useParams().connectionId, scope.key);
  const size = useMediaQuery("(pointer: coarse)") ? "lg" : "md";
  const refresh = useConnectionRefresh();
  const [edit, setEdit] = useState<{
    base: Fields;
    revision: number;
    draft: Fields;
  } | null>(null);
  const saved = fields(connection);
  const draft = edit?.draft ?? saved;
  const { name, max_concurrency: maxConcurrency, allowed_routes: choices } = draft;
  const dirty = edit && edit.base !== edit.draft;
  const conflict = edit && connection && edit.revision !== connection.revision;
  const [runtimeKey, setRuntimeKey] = useState("");
  const [teamId, setTeamId] = useState(scope.teamId ?? "");
  const [teamSearch, setTeamSearch] = useState("");
  const nameInput = useRef<HTMLInputElement>(null);
  const choiceList = useRef<HTMLDivElement>(null);
  const addChoice = useRef<HTMLButtonElement>(null);
  const focusChoice = useRef<number | null>(null);
  useLayoutEffect(() => {
    const index = focusChoice.current;
    if (index === null) return;
    focusChoice.current = null;
    // Follow the added choice or the nearest remaining one after removal.
    const groups = choiceList.current?.querySelectorAll("fieldset");
    const group = groups?.[Math.min(index, choices.length - 1)];
    const provider = group?.querySelector<HTMLElement>('[role="combobox"]');
    (provider ?? addChoice.current)?.focus();
  }, [choices.length]);
  const listed = useQuery({
    queryKey: [
      "model-connections",
      connection?.id,
      "models",
      "scoped",
      scope.key,
      connection?.accounts.map(({ provider, revision }) => [provider, revision]),
    ],
    queryFn: ({ signal }) =>
      read<ProviderModel[]>(
        scope.path(`/api/model-connections/${connection?.id}/models`),
        signal,
      ),
    enabled: connection !== undefined,
    refetchInterval: false,
    staleTime: 300_000,
  });
  const runtimes = useQuery({
    queryKey: ["model-connections", "runtimes", "scoped", scope.key],
    queryFn: ({ signal }) =>
      read<string[]>("/api/model-connections/runtimes", signal),
    enabled: !connection,
  });
  const teams = useQuery({
    queryKey: ["teams", "model-owner", teamSearch, "scoped", scope.key],
    queryFn: ({ signal }) =>
      read<TeamPage>(
        `/api/teams?limit=20&search=${encodeURIComponent(teamSearch)}`,
        signal,
      ),
    enabled: !connection && teamSearch.trim().length >= 2,
  });
  const save = useMutation({
    networkMode: "always",
    mutationFn: () =>
      connection
        ? write<Connection>(
            scope.path(`/api/model-connections/${connection.id}`),
            "PATCH",
            {
              ...draft,
              expected_revision: edit?.revision ?? connection.revision,
              reason: "Model connection updated",
            } satisfies components["schemas"]["ConnectionUpdate"],
          )
        : write<Connection>("/api/model-connections", "POST", {
            ...draft,
            runtime_key: runtimeKey,
            team_id: teamId ? Number(teamId) : null,
            reason: "Model connection created",
          } satisfies components["schemas"]["ConnectionCreate"]),
    onSuccess: async (value) => {
      if (connection) {
        await client.cancelQueries({ queryKey: detail });
        client.setQueryData<Connection>(detail, (current) =>
          current?.can_configure &&
          current.team_id === value.team_id &&
          current.revision <= value.revision
            ? value
            : current,
        );
        setEdit(null);
      }
      void refresh();
    },
  });
  function onError(error: Error) {
    if (error instanceof APIError && [401, 403].includes(error.status)) {
      if (connection) void client.resetQueries({ queryKey: detail });
      void client.resetQueries({ queryKey: ["me"] });
    } else if (connection && error instanceof APIError && error.status === 404) {
      // A missing connection invalidates this editor. A missing team on
      // creation is recoverable by choosing another owner in the same form.
      void client.resetQueries({ queryKey: detail });
    } else if (connection) {
      void client.invalidateQueries({ queryKey: detail });
    }
  }
  function change(
    values: Partial<Fields>,
    base = edit?.base ?? saved,
    revision = edit?.revision ?? connection?.revision ?? 0,
  ) {
    if (save.isPending) return;
    save.reset();
    const next = { ...draft, ...values };
    const changed = Object.keys(changes(base, next)).length > 0;
    // A name or number can pass through its original value between keystrokes.
    // Keep the revision until focus leaves the editor or the user reconciles it.
    const pinned = connection && (
      revision !== connection.revision ||
      nameInput.current?.form?.contains(document.activeElement)
    );
    setEdit(changed || pinned ? { base, revision, draft: changed ? next : base } : null);
  }
  function reconcile(keep: boolean) {
    if (!connection || !edit) return;
    const edits = keep ? changes(edit.base, draft) : {};
    change({ ...saved, ...edits }, saved, connection.revision);
    nameInput.current?.focus();
  }
  function updateChoice(index: number, value: Partial<ModelChoice>) {
    change({
      allowed_routes: choices.map((item, at) =>
        at === index ? { ...item, ...value } : item,
      ),
    });
  }
  const ownerOptions = (teams.data?.items ?? []).map((team) => ({
    value: String(team.id),
    label: team.name,
  }));
  // Keep the selection visible when the search returns a different page.
  if (teamId && !ownerOptions.some((option) => option.value === teamId)) {
    ownerOptions.unshift({
      value: teamId,
      label: scope.team && String(scope.team.id) === teamId ? scope.team.name : `Team ${teamId}`,
    });
  }
  const canSave =
    !save.isPending &&
    !conflict &&
    !!name.trim() &&
    maxConcurrency !== null &&
    (connection ? dirty : !!runtimeKey) &&
    choices.every((choice) => choice.model && choice.reasoning_efforts.length > 0);
  return (
    <Form
      onBlur={(event) => {
        // Touch selection can blur the picker before its option commits.
        if (
          !conflict &&
          event.target.getAttribute("aria-expanded") !== "true" &&
          !event.currentTarget.contains(event.relatedTarget)
        )
          setEdit((active) => active?.base === active?.draft ? null : active);
      }}
      onSubmit={(event) => {
        event.preventDefault();
        if (!canSave) return;
        save.mutate(undefined, {
          onError,
          onSuccess: (value) => {
            done?.();
            if (!connection)
              navigate(
                `/model-connections/${value.id}${value.team_id ? `?team_id=${value.team_id}` : ""}`,
              );
          },
        });
      }}
    >
      {connection && dirty && (
        <UnsavedChanges title="Discard connection changes?" pending={save.isPending} />
      )}
      <TextInput
        ref={nameInput}
        size={size}
        label={"Connection name"}
        isRequired={true}
        isDisabled={save.isPending}
        value={name}
        onChange={(value) => change({ name: value })}
        {...({
          required: true,
          maxLength: 80,
        } satisfies InputHTMLAttributes<HTMLInputElement>)}
      />

      <IntegerInput
        max={maxJobs}
        size={size}
        isDisabled={save.isPending}
        label="Maximum concurrent jobs"
        value={maxConcurrency}
        onChange={(limit) => change({ max_concurrency: limit })}
      />

      <Text as="p" color="secondary">
        Shared by all workers using this connection. Lowering the limit lets
        reviews already claimed finish.
      </Text>
      {!connection ? (
        <>
          <Freshness query={runtimes} />
          <Selector
            label={"Provisioned runtime"}
            isDisabled={save.isPending}
            options={[
              { value: "", label: "Choose a runtime" },
              ...(runtimes.data ?? [])
                .filter((key) => key !== "shared")
                .map((key) => ({ value: key, label: key })),
            ]}
            isRequired={true}
            value={runtimeKey}
            onChange={(value) => setRuntimeKey(value)}
          />
          <Text as="p" color="secondary">
            A platform operator provisions each runtime and its private
            credential storage first.
          </Text>
          {runtimes.data && !runtimes.data.some((key) => key !== "shared") ? (
            <Text as="p">
              No additional runtime is configured.{" "}
              <AstryxLink
                href="https://ccimen.github.io/review-agent/docs/admin-panel#managed-model-connections"
                target="_blank"
                rel="noreferrer"
              >
                Open setup instructions
              </AstryxLink>
              .
            </Text>
          ) : null}

          <TextInput
            label={"Find an owning team"}
            isDisabled={save.isPending}
            placeholder="Type at least two characters"
            value={teamSearch}
            onChange={(value) => setTeamSearch(value)}
            {...({
              maxLength: 80,
            } satisfies InputHTMLAttributes<HTMLInputElement>)}
          />

          {teamSearch.trim().length >= 2 ? <Freshness query={teams} /> : null}
          <Selector
            label={"Connection owner"}
            isDisabled={save.isPending}
            options={[
              { value: "", label: "Platform · Shared connection" },
              ...ownerOptions,
            ]}
            value={teamId}
            onChange={(value) => setTeamId(value)}
          />
          {teams.data?.next_after_id ? (
            <Text as="p" color="secondary">
              Refine the team name to find more results.
            </Text>
          ) : null}
        </>
      ) : null}
      <Heading level={3}>Allowed team choices</Heading>
      <Text as="p">
        Teams may inherit the deployment model or choose one of these models and
        reasoning levels.
      </Text>
      {/* In a flex column, WebKit can shrink a fieldset by its legend height
          on blur and move the Remove button between touch and click. */}
      <Grid columns={1} gap={4} ref={choiceList}>
        {choices.map((choice, index) => (
          <fieldset
            key={index}
            className="console-shrink"
            onFocus={() => {
              // A picker can still be open when a refresh moves another model
              // into this row. Bind the choice to the revision the user saw.
              if (connection && !edit)
                setEdit({ base: saved, draft: saved, revision: connection.revision });
            }}
          >
            <legend>Model {index + 1}</legend>
            <VStack gap={4} paddingBlockStart={4}>
              <Grid gap={4} columns={{ minWidth: 240, max: 4, repeat: "fit" }}>
                <Selector
                  label={"Provider"}
                  isDisabled={save.isPending}
                  options={providerOptions}
                  value={choice.provider}
                  onChange={(value) =>
                    updateChoice(index, {
                      provider: value as ModelChoice["provider"],
                      model: value === choice.provider ? choice.model : "",
                    })
                  }
                />

                <ModelField
                  label="Model"
                  isDisabled={save.isPending}
                  provider={choice.provider}
                  value={choice.model}
                  onChange={(model) => updateChoice(index, { model })}
                  listed={listed.data}
                  state={
                    connection === undefined || listed.isError
                      ? "unavailable"
                      : listed.isPending
                        ? "loading"
                        : "listed"
                  }
                />
              </Grid>
              <Text weight="medium">Allowed reasoning levels</Text>
              <Grid columns={{ minWidth: 168, max: 4, repeat: "fit" }} gap={3}>
                {effortOptions.map(({ value: effort, label }) => (
                  <CheckboxInput
                    isDisabled={save.isPending}
                    key={effort}
                    label={label}
                    value={choice.reasoning_efforts.includes(effort)}
                    onChange={(value, event) => {
                      // WebKit can toggle without focusing the row.
                      event.currentTarget.focus({ preventScroll: true });
                      const efforts = value
                        ? [...choice.reasoning_efforts, effort]
                        : choice.reasoning_efforts.filter((item) => item !== effort);
                      // The first level is the default. Undoing a toggle must
                      // restore this model's original order, even during a conflict.
                      const original = (edit?.base ?? saved).allowed_routes.find(
                        (item) => item.provider === choice.provider && item.model === choice.model,
                      )?.reasoning_efforts;
                      const restored =
                        original?.length === efforts.length &&
                        original.every((item) => efforts.includes(item));
                      updateChoice(index, {
                        reasoning_efforts: restored ? original : efforts,
                      });
                    }}
                  />
                ))}
              </Grid>
              <Button
                label={"Remove model"}
                size={size}
                isDisabled={save.isPending}
                variant="secondary"
                type="button"
                onClick={() => {
                  focusChoice.current = index;
                  change({
                    allowed_routes: choices.filter((_item, at) => at !== index),
                  });
                }}
              />
            </VStack>
          </fieldset>
        ))}
      </Grid>
      <Button
        ref={addChoice}
        size={size}
        label={"Add a model choice"}
        variant="secondary"
        type="button"
        isDisabled={save.isPending || choices.length >= 50}
        onClick={() => {
          focusChoice.current = choices.length;
          change({
            allowed_routes: [
              ...choices,
              {
                provider: nextModelProvider(choices, connection?.accounts),
                model: "",
                reasoning_efforts: ["high"],
              },
            ],
          });
        }}
      />

      {conflict && !save.isPending && (
        <>
          <Banner
            status="warning"
            title="The saved connection changed"
            description="Compare your edits with the saved values. Choose which to keep before saving."
          />
          <Text as="p">
            Saved name <Code>{saved.name}</Code> · Maximum concurrent jobs{" "}
            {saved.max_concurrency}
          </Text>
          {changes(edit.base, saved).allowed_routes && (
            <VStack gap={2}>
              <Text weight="medium">Saved model choices</Text>
              {!saved.allowed_routes.length && <Text>None</Text>}
              {saved.allowed_routes.map((choice, index) => (
                <Text key={index}>
                  {providerNames[choice.provider]} · <Code>{choice.model}</Code>{" "}
                  · {choice.reasoning_efforts.join(", ")}
                </Text>
              ))}
              {changes(edit.base, draft).allowed_routes && (
                <Text>Keeping your changes will replace the entire saved model list.</Text>
              )}
            </VStack>
          )}
          <HStack gap={3} wrap="wrap">
            <Button
              size={size}
              type="button"
              label="Keep my changes"
              isDisabled={!dirty}
              onClick={() => reconcile(true)}
            />
            <Button
              size={size}
              type="button"
              label="Use saved values"
              variant="secondary"
              onClick={() => reconcile(false)}
            />
          </HStack>
        </>
      )}
      {save.isError && !conflict ? (
        <Text as="p" role="alert">
          {save.error instanceof APIError
            ? save.error.message
            : "Could not confirm the save. Check the connection before trying again."}
        </Text>
      ) : null}
      {save.isSuccess ? (
        <Text as="p" role="status">
          Connection saved.
        </Text>
      ) : null}
      <Button
        size={size}
        label={String(
          save.isPending
            ? "Saving…"
            : connection
              ? "Save connection"
              : "Add connection",
        )}
        variant="primary"
        type="submit"
        isDisabled={!canSave}
      />
    </Form>
  );
}

export function ModelConnectionsPage() {
  const scope = useScope();
  const [params, setParams] = useSearchParams();
  const [adding, setAdding] = useState(false);
  const after = params.get("after_id") ?? "0";
  const query = useQuery({
    queryKey: ["model-connections", "list", after, "scoped", scope.key],
    queryFn: ({ signal }) =>
      read<ConnectionPage>(
        scope.path(
          `/api/model-connections?after_id=${encodeURIComponent(after)}`,
        ),
        signal,
      ),
  });
  useEffect(() => {
    document.title = "Review Agent · Model connections";
  }, []);
  return (
    <>
      <HStack gap={3} wrap="wrap" vAlign="center" hAlign="between">
        <VStack gap={3}>
          <Heading level={1}>Model connections</Heading>
          <Text as="p">
            {scope.team
              ? `Provider accounts available to ${scope.team.name}.`
              : "Shared and team-owned provider accounts."}
          </Text>
        </VStack>
        {scope.current.role === "owner" ? (
          <Button
            label={String(adding ? "Close form" : "Add connection")}
            variant={adding ? "secondary" : "primary"}
            onClick={() => setAdding(!adding)}
            aria-expanded={adding}
          />
        ) : null}
      </HStack>
      {adding && scope.current.role === "owner" ? (
        <VStack gap={4} as="section">
          <Heading level={2}>Add a managed connection</Heading>
          <ConnectionEditor done={() => setAdding(false)} />
        </VStack>
      ) : null}
      <Freshness query={query} />
      {query.data?.items.length ? (
        <VStack
          gap={4}
          role="region"
          tabIndex={0}
          aria-label="Model connections"
        >
          <Table>
            <TableHeader>
              <TableRow>
                <TableHeaderCell>Connection</TableHeaderCell>
                <TableHeaderCell>Owner</TableHeaderCell>
                <TableHeaderCell>Status</TableHeaderCell>
                <TableHeaderCell>Recorded accounts</TableHeaderCell>
              </TableRow>
            </TableHeader>
            <TableBody>
              {query.data.items.map((connection) => (
                <TableRow key={connection.id}>
                  <TableHeaderCell scope="row">
                    <Link to={`/model-connections/${connection.id}`}>
                      {connection.name}
                    </Link>
                  </TableHeaderCell>
                  <TableCell>
                    {connection.team_name ?? "Platform · Shared"}
                  </TableCell>
                  <TableCell>
                    <Text>{stateNames[connection.state]}</Text>
                  </TableCell>
                  <TableCell>
                    {connection.accounts.some((account) => account.verified)
                      ? connection.accounts
                          .filter((account) => account.verified)
                          .map((account) => providerNames[account.provider])
                          .join(", ")
                      : "No identity recorded"}
                  </TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </VStack>
      ) : query.data ? (
        <Empty title="No model connections in this view">
          An administrator can assign a shared or dedicated connection to
          your team.
        </Empty>
      ) : null}
      {after !== "0" || query.data?.next_after_id ? (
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
          <Button
            label={"Next connections"}
            variant="secondary"
            type="submit"
            isDisabled={!query.data?.next_after_id}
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

function ConnectionLogin({
  connection,
  configured,
}: {
  connection: Connection;
  configured: boolean;
}) {
  const scope = useScope();
  const client = useQueryClient();
  const refresh = useConnectionRefresh();
  const [challenge, setChallenge] = useState<ModelLogin | null>(null);
  const operationId = challenge?.id ?? connection.active_login_id;
  const key = [
    "model-login",
    connection.id,
    operationId,
    "scoped",
    scope.key,
  ];
  const path = scope.path(`/api/model-connections/${connection.id}/login`);
  const session = useQuery({
    queryKey: key,
    queryFn: ({ signal }) =>
      read<ModelLogin>(
        scope.path(
          `/api/model-connections/${connection.id}/login/${operationId}`,
        ),
        signal,
      ),
    enabled: !!operationId,
    retry: false,
    refetchOnWindowFocus: false,
  });
  const current = session.data ?? challenge;
  const start = useMutation({
    mutationFn: () =>
      write<ModelLogin>(path, "POST", {
        expected_revision: connection.revision,
        reason: "Provider login started",
      } satisfies components["schemas"]["ConnectionChange"]),
    onSuccess: (value) => {
      setChallenge(value);
      client.setQueryData(
        ["model-login", connection.id, value.id, "scoped", scope.key],
        value,
      );
    },
    onSettled: () => refresh(),
  });
  const advance = useMutation({
    mutationFn: (action: "poll" | "cancel") =>
      write<ModelLogin>(
        scope.path(
          `/api/model-connections/${connection.id}/login/${operationId}/${action}`,
        ),
        "POST",
      ),
    onSuccess: (value) => {
      client.setQueryData(key, value);
    },
    onSettled: (value, error) =>
      error || value?.status !== "pending" ? refresh() : undefined,
  });
  const {
    mutate: advanceLogin,
    isPending: advancing,
    isError: advanceFailed,
  } = advance;
  const interval = current?.poll_interval ?? 5;
  const state = current?.status;
  useEffect(() => {
    if (state !== "pending" || advancing || advanceFailed || !operationId)
      return;
    const timer = window.setTimeout(
      () => advanceLogin("poll"),
      interval * 1000,
    );
    return () => window.clearTimeout(timer);
  }, [
    state,
    advancing,
    advanceFailed,
    operationId,
    interval,
    session.dataUpdatedAt,
    advanceLogin,
  ]);
  return (
    <VStack gap={4} as="section">
      <Heading level={2}>OpenAI Codex login</Heading>
      <Text as="p">
        Pause the connection and finish or cancel its queued reviews before
        changing the account.
      </Text>
      {operationId ? <Freshness query={session} quiet /> : null}
      {current?.status === "pending" ? (
        <VStack gap={3} role="status">
          {challenge?.user_code ? (
            <>
              <Text as="p">
                Open the verification page and enter this code:
              </Text>
              <Copy value={challenge.user_code} label="device code">
                <Code>{challenge.user_code}</Code>
              </Copy>
              <Text as="p">
                <AstryxLink
                  href={challenge.verification_url ?? undefined}
                  target="_blank"
                  rel="noreferrer"
                >
                  Open auth.openai.com
                  <VisuallyHidden> (opens in a new tab)</VisuallyHidden>
                </AstryxLink>
              </Text>
            </>
          ) : (
            <Text as="p">
              Continue in the provider verification tab, or cancel this
              login to request a new code.
            </Text>
          )}
          <Text as="p" color="secondary" display="block" type="supporting">
            Expires {time(current.expires_at)}. Checks every {interval}{" "}
            seconds while this page is open.
          </Text>
          <Button
            label={"Cancel login"}
            variant="secondary"
            type="button"
            isDisabled={advancing}
            onClick={() => advance.mutate("cancel")}
          />
        </VStack>
      ) : current ? (
        <Text as="p" role="status">
          {current.status === "approved"
            ? "Account recorded. Enable the connection when its model policy is ready."
            : current.status === "needs_attention"
              ? "The login result is uncertain. A platform owner must reconcile this connection."
              : `Login ${current.status.replaceAll("_", " ")}.`}
        </Text>
      ) : null}
      {start.isError || advance.isError ? (
        <Text as="p" role="alert">
          {(start.error ?? advance.error)?.message}
        </Text>
      ) : null}
      {connection.state === "disabled" && configured ? (
        <Form
          onSubmit={(event) => {
            event.preventDefault();
            start.mutate();
          }}
        >
          <HStack gap={3} wrap="wrap" align="center">
            <Button
              label={String(
                start.isPending ? "Starting login…" : "Connect OpenAI Codex",
              )}
              variant="primary"
              type="submit"
              isDisabled={
                start.isPending ||
                !!connection.queued_jobs ||
                !!connection.leased_jobs ||
                !!connection.active_executions
              }
            />
          </HStack>
        </Form>
      ) : null}
    </VStack>
  );
}

function PauseConnection({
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

function ConnectionContent({ connection }: { connection: Connection }) {
  const scope = useScope();
  const refresh = useConnectionRefresh();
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
                  {status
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
          defaultIsOpen={false}
          trigger={
            <HStack gap={3} wrap="wrap" vAlign="center">
              Edit name, capacity, and allowed models
            </HStack>
          }
        >
          <VStack gap={4}>
            <ConnectionEditor
              key={connection.team_id ?? "shared"}
              connection={connection}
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
