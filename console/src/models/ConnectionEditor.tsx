import { Banner } from "@astryxdesign/core/Banner";
import { Button } from "@astryxdesign/core/Button";
import { CheckboxInput } from "@astryxdesign/core/CheckboxInput";
import { Code } from "@astryxdesign/core/CodeBlock";
import { Grid } from "@astryxdesign/core/Grid";
import { HStack, VStack } from "@astryxdesign/core/Layout";
import { Link as AstryxLink } from "@astryxdesign/core/Link";
import { Selector } from "@astryxdesign/core/Selector";
import { Heading, Text } from "@astryxdesign/core/Text";
import { TextInput } from "@astryxdesign/core/TextInput";
import { useMediaQuery } from "@astryxdesign/core/hooks";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { type InputHTMLAttributes, useLayoutEffect, useRef, useState } from "react";
import { useNavigate, useParams } from "react-router-dom";
import { type TeamPage, APIError, read, write } from "../api";
import type { components } from "../api.generated";
import { IntegerInput, maxJobs } from "../integerInput";
import {
  ModelField,
  defaultProvider,
  effortOptions,
  providerOptions,
  providerNames,
} from "../modelField";
import { useScope } from "../scope";
import { Form, Freshness } from "../ui";
import { UnsavedChanges } from "../unsavedChanges";
import { type Connection, useConnectionRefresh, connectionKey } from "./connectionQueries";

type ModelChoice = components["schemas"]["ModelChoiceInput"];

type ProviderModel = components["schemas"]["ProviderModel"];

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

export function ConnectionEditor({
  connection,
  modelLookup = "unavailable",
  done,
}: {
  connection?: Connection;
  modelLookup?: "loading" | "ready" | "unavailable";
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
    enabled: modelLookup === "ready" && connection !== undefined && choices.length > 0,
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
                  listed={modelLookup === "ready" ? listed.data : undefined}
                  state={
                    modelLookup !== "ready" ? modelLookup
                      : listed.isPending ? "loading"
                        : listed.isError ? "unavailable" : "listed"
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
