import { Code } from "@astryxdesign/core/CodeBlock";
import { Collapsible } from "@astryxdesign/core/Collapsible";
import {
  Table,
  TableBody,
  TableCell,
  TableHeader,
  TableHeaderCell,
  TableRow,
} from "@astryxdesign/core/Table";
import { IntegerInput } from "./integerInput";
import { Form } from "./ui";
import { UnsavedChanges } from "./unsavedChanges";
// Settings layout adapted from Astryx's Settings Form template.
// Copyright (c) Meta Platforms, Inc. and affiliates.
import { Banner } from "@astryxdesign/core/Banner";
import { Button } from "@astryxdesign/core/Button";
import { CheckboxInput } from "@astryxdesign/core/CheckboxInput";
import { Divider } from "@astryxdesign/core/Divider";
import { Grid } from "@astryxdesign/core/Grid";
import { HStack, VStack } from "@astryxdesign/core/Layout";
import { List, ListItem } from "@astryxdesign/core/List";
import { RadioList, RadioListItem } from "@astryxdesign/core/RadioList";
import { Selector } from "@astryxdesign/core/Selector";
import { Heading, Text } from "@astryxdesign/core/Text";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import type { FormEvent, ReactNode } from "react";
import { useEffect, useState } from "react";
import { SettingsTabs } from "./accounts";
import { APIError, read, write } from "./api";
import type { components } from "./api.generated";
import { DeploymentLink } from "./deployment";
import { EmailDelivery } from "./email";
import { ModelField, effortOptions, providerOptions } from "./modelField";
import { Providers } from "./providers";
import { Freshness, Prose, Saved, time } from "./ui";
import { useTableLayout } from "./useTableLayout";

type Settings = components["schemas"]["DeploymentSettings"];
type Page = components["schemas"]["DeploymentSettingsPage"];
type Revision = components["schemas"]["SettingsRevision"];
const numericFields = [
  [
    "active_job_limit",
    "Maximum active reviews",
    "Maximum queued and running reviews.",
  ],
  [
    "capacity_retry_seconds",
    "Queue recheck delay (seconds)",
    "Delay before checking a full queue again.",
  ],
  [
    "worker_concurrency",
    "Reviews per worker",
    "Simultaneous reviews per worker process.",
  ],
  [
    "job_max_attempts",
    "Maximum review attempts",
    "Attempt budget for newly admitted reviews.",
  ],
  [
    "job_lease_seconds",
    "Worker claim duration (seconds)",
    "Ownership duration renewed by the worker.",
  ],
  [
    "job_heartbeat_seconds",
    "Heartbeat interval (seconds)",
    "Must be less than half the lease duration.",
  ],
  [
    "hermes_timeout_seconds",
    "Review timeout (seconds)",
    "Maximum duration of one Hermes request.",
  ],
  [
    "publish_max_bytes",
    "Publication size limit (bytes)",
    "Between 1,000 and 65,000 bytes.",
  ],
  [
    "publication_max_attempts",
    "Maximum publication attempts",
    "Delivery attempt budget for new publications.",
  ],
] as const;

const advancedGroups = [
  {
    title: "Queue scheduling and recovery",
    fields: [
      [
        "job_priority",
        "Default review priority",
        "Higher priorities run first. Applies to new reviews.",
      ],
      [
        "job_priority_aging_seconds",
        "Priority aging interval (seconds)",
        "Helps older queued reviews progress alongside newer work.",
      ],
      [
        "job_retry_seconds",
        "Review retry delay (seconds)",
        "Wait after a retryable review failure.",
      ],
      [
        "job_poll_seconds",
        "Review queue poll interval (seconds)",
        "How often idle workers look for reviews.",
      ],
      [
        "job_recovery_seconds",
        "Recovery interval (seconds)",
        "How often workers check expired claims.",
      ],
      [
        "job_recovery_batch_size",
        "Recovery batch size",
        "Maximum expired claims handled in one recovery pass.",
      ],
      [
        "admission_max_age_seconds",
        "Maximum admission age (seconds)",
        "How long an incoming review request may wait for admission.",
      ],
    ],
  },
  {
    title: "Publication delivery",
    fields: [
      [
        "publication_lease_seconds",
        "Publication claim duration (seconds)",
        "Ownership duration renewed by the publisher.",
      ],
      [
        "publication_heartbeat_seconds",
        "Publication heartbeat interval (seconds)",
        "Must be less than half the publication claim duration.",
      ],
      [
        "publication_retry_seconds",
        "Publication retry delay (seconds)",
        "Wait before retrying a failed delivery.",
      ],
      [
        "publication_poll_seconds",
        "Publication queue poll interval (seconds)",
        "How often the publisher looks for work.",
      ],
    ],
  },
  {
    title: "Incoming requests and GitHub capacity",
    fields: [
      [
        "github_app_max_body_bytes",
        "Maximum webhook size (bytes)",
        "Reject larger incoming payloads. Maximum 2,097,152 bytes.",
      ],
      [
        "admission_max_concurrent_requests",
        "Concurrent webhook requests",
        "Maximum incoming requests handled at once.",
      ],
      [
        "admission_request_timeout_seconds",
        "Webhook request timeout (seconds)",
        "Maximum time allowed for an incoming request.",
      ],
      [
        "github_gateway_max_concurrent_requests",
        "Concurrent GitHub gateway requests",
        "Maximum requests handled by each gateway process.",
      ],
    ],
  },
] as const;
type NumericField =
  | (typeof numericFields)[number]
  | (typeof advancedGroups)[number]["fields"][number];
type SettingsDraft = Omit<Settings, NumericField[0]> &
  Record<NumericField[0], number | null>;
type ModelPage = components["schemas"]["ProviderModelPage"];

export function SettingsPage() {
  const query = useQuery({
    queryKey: ["deployment-settings"],
    networkMode: "always",
    refetchOnReconnect: true,
    refetchInterval: false,
    refetchOnWindowFocus: false,
    queryFn: ({ signal }) => read<Page>("/api/settings", signal),
  });
  return (
    <>
      <HStack gap={3} wrap="wrap" vAlign="center" hAlign="between">
        <VStack gap={3}>
          <Heading level={1}>Settings</Heading>
          <Text as="p">
            Manage provider connections, review behavior, and user access.
          </Text>
        </VStack>
      </HStack>
      <SettingsTabs />
      <Providers />
      <Collapsible trigger="Email delivery (SMTP)" defaultIsOpen={false}>
        <EmailDelivery />
      </Collapsible>
      <Freshness query={query} interval={false} />
      {query.data && (
        <SettingsEditor
          data={query.data}
          reload={async () => {
            const result = await query.refetch({ throwOnError: true });
            if (!result.data) throw new Error("Could not reload settings.");
            return result.data;
          }}
        />
      )}
    </>
  );
}

function SettingsGroup({
  title,
  description,
  disabled,
  children,
}: {
  title: string;
  description: string;
  disabled: boolean;
  children: ReactNode;
}) {
  return (
    <Grid columns={{ minWidth: 280, max: 2 }} gap={6}>
      <VStack gap={2}>
        <Heading level={3}>{title}</Heading>
        <Text type="supporting">{description}</Text>
      </VStack>
      <fieldset className="console-shrink" aria-label={title} disabled={disabled}>
        <VStack gap={5}>{children}</VStack>
      </fieldset>
    </Grid>
  );
}

function SettingsEditor({
  data,
  reload,
}: {
  data: Page;
  reload: () => Promise<Page>;
}) {
  const client = useQueryClient();
  const { compact, ref } = useTableLayout(760);
  const policyStatus = (revision: number | null) =>
    (revision ?? 0) === data.revision ? "Current at startup" : "Older settings loaded";
  const [original, setOriginal] = useState(data);
  const [draft, setDraft] = useState<SettingsDraft>(data.settings);
  const [editingNumber, setEditingNumber] = useState(false);
  const [restoredRevision, setRestoredRevision] = useState<number | null>(null);
  const [before, setBefore] = useState<number | null>(null);
  const models = useQuery({
    queryKey: ["provider-models"],
    queryFn: ({ signal }) => read<ModelPage>("/api/providers/models", signal),
    refetchInterval: false,
    staleTime: 300_000,
  });
  const older = useQuery({
    enabled: before !== null,
    networkMode: "always",
    refetchOnReconnect: true,
    refetchInterval: false,
    refetchOnWindowFocus: false,
    queryKey: ["deployment-settings", before],
    queryFn: ({ signal }) =>
      read<Page>(`/api/settings?before_id=${before}`, signal),
  });
  const history = before === null ? data : older.data;
  function apply(saved: Page) {
    setOriginal(saved);
    setDraft(saved.settings);
    setRestoredRevision(null);
  }
  const save = useMutation({
    // A disconnected browser must not queue a settings write for a later session.
    networkMode: "always",
    mutationFn: () =>
      write<Revision>("/api/settings", "PUT", {
        expected_revision: original.revision,
        settings: draft,
        reason:
          restoredRevision === null
            ? "Deployment settings updated"
            : `Settings restored from revision ${restoredRevision}`,
      }),
    onSuccess: (revision) => {
      apply({ ...data, settings: revision.settings, revision: revision.id });
      void client.invalidateQueries({ queryKey: ["deployment-settings"] });
    },
  });
  const refresh = useMutation({
    networkMode: "always",
    mutationFn: reload,
    onSuccess: (saved) => {
      apply(saved);
      save.reset();
    },
  });
  const pending = save.isPending || refresh.isPending;
  const conflict = save.error instanceof APIError && save.error.status === 409;
  const dirty = JSON.stringify(draft) !== JSON.stringify(original.settings);
  useEffect(() => {
    // A partial number can equal the original value while the user is still typing.
    if (editingNumber || dirty || pending || data.revision <= original.revision) return;
    apply(data);
    save.reset();
    refresh.reset();
  }, [data, original.revision, editingNumber, dirty, pending, save.reset, refresh.reset]);
  function numericInputs(fields: readonly NumericField[]) {
    return fields.map(([key, label, hint]) => (
      <VStack gap={2} key={key}>
        <IntegerInput
          label={label}
          min={
            key === "publish_max_bytes" ? 1000 : key === "job_priority" ? 0 : 1
          }
          max={
            key === "publish_max_bytes"
              ? 65000
              : key === "github_app_max_body_bytes"
                ? 2097152
                : key === "job_priority"
                  ? 2147483647
                  : undefined
          }
          onFocus={() => setEditingNumber(true)}
          onBlur={() => setEditingNumber(false)}
          value={draft[key]}
          onChange={(value) => setDraft({ ...draft, [key]: value })}
          description={hint}
        />
      </VStack>
    ));
  }
  const canSave =
    dirty && !!draft.model.trim() && !Object.values(draft).includes(null) &&
    !pending && !conflict;
  function submit(event: FormEvent) {
    event.preventDefault();
    if (!canSave) return;
    refresh.reset();
    save.mutate();
  }
  return (
    <>
      {dirty && (
        <UnsavedChanges title="Discard changes to review settings?" pending={save.isPending} />
      )}
      <Form onSubmit={submit}>
        <VStack gap={6}>
          <HStack justify="between" align="center" gap={3} wrap="wrap">
            <Heading level={2}>Review settings</Heading>
            <Text type="supporting">
              {original.revision
                ? `Revision ${original.revision}`
                : "Environment defaults"}
            </Text>
          </HStack>
          <Banner
            status="info"
            title="When changes take effect"
            description="Model changes apply to new requests. Queued reviews keep their selected model. Documentation settings take effect on save. The repository limit applies when a worker takes the next job. Other settings take effect after the relevant services restart."
          />
          <SettingsGroup
            title="Documentation reviews"
            description="Control availability across all teams and repositories. Team defaults and repository overrides select the operating mode."
            disabled={pending}
          >
            <CheckboxInput
              label="Enable documentation reviews"
              description="Saving with this option off immediately cancels queued and running documentation reviews across all teams. Team modes and repository rules are preserved."
              value={draft.documentation_review_enabled}
              isDisabled={pending}
              onChange={(value) => setDraft({ ...draft, documentation_review_enabled: value })}
            />
          </SettingsGroup>
          <SettingsGroup
            title="Review model"
            description="Choose the provider, model, and reasoning effort for new requests."
            disabled={pending}
          >
            <Selector
              label="Provider"
              value={draft.model_provider}
              isDisabled={pending}
              options={providerOptions}
              onChange={(value) =>
                setDraft({
                  ...draft,
                  model_provider: value as Settings["model_provider"],
                  model: value === draft.model_provider ? draft.model : "",
                })
              }
            />

            <ModelField
              label="Model"
              provider={draft.model_provider}
              value={draft.model}
              onChange={(model) => setDraft({ ...draft, model })}
              listed={models.data?.items}
              state={
                models.isPending
                  ? "loading"
                  : models.isError || models.data.capability.configured === false
                    ? "unavailable"
                    : "listed"
              }
              isDisabled={pending}
            />
            <Selector
              label="Reasoning effort"
              value={draft.reasoning_effort}
              isDisabled={pending}
              options={effortOptions}
              onChange={(value) =>
                setDraft({
                  ...draft,
                  reasoning_effort: value as Settings["reasoning_effort"],
                })
              }
            />
          </SettingsGroup>
          <Divider />
          <SettingsGroup
            title="Workload and delivery"
            description="Set review capacity, timeouts, and publication attempts for this deployment. One review can use several jobs."
            disabled={pending}
          >
            <RadioList
              label="Concurrent pull requests per repository"
              description="Code and documentation reviews run one at a time on each pull request. After a push, a new review waits for earlier model calls to stop."
              value={String(draft.repository_concurrency)}
              onChange={(value) =>
                setDraft({ ...draft, repository_concurrency: Number(value) })
              }
              isDisabled={pending}
            >
              <RadioListItem
                label="One at a time (default)"
                value="1"
                description="Lowering the limit lets running jobs finish."
              />
              <RadioListItem
                label="Up to two"
                value="2"
                description="Team and connection limits still apply. Two reviews on the same model connection need at least three slots. One stays available for other repositories."
              />
            </RadioList>
            {numericInputs(numericFields)}
          </SettingsGroup>
          <Divider />
          <SettingsGroup
            title="Feedback and repository context"
            description="Choose which feedback and repository context reviews can use."
            disabled={pending}
          >
            <CheckboxInput
              label="Include feedback instructions in reviews"
              value={draft.feedback_enabled}
              isDisabled={pending}
              onChange={(value) =>
                setDraft({ ...draft, feedback_enabled: value })
              }
            />
            <CheckboxInput
              label="Include repository code relationships"
              value={draft.code_graph_enabled}
              isDisabled={pending}
              onChange={(value) =>
                setDraft({ ...draft, code_graph_enabled: value })
              }
            />
            <Selector
              label="Code graph embeddings"
              value={draft.code_graph_embeddings}
              isDisabled={pending}
              description="Requires the code graph service; OpenAI embeddings also require its gateway API key."
              options={[
                { value: "none", label: "None" },
                { value: "openai", label: "OpenAI" },
              ]}
              onChange={(value) =>
                setDraft({
                  ...draft,
                  code_graph_embeddings:
                    value as Settings["code_graph_embeddings"],
                })
              }
            />
          </SettingsGroup>
          <Divider />
          <Collapsible
            defaultIsOpen={false}
            trigger={
              <HStack gap={3} wrap="wrap" vAlign="center">
                Advanced operational settings
              </HStack>
            }
          >
            <VStack gap={4}>
              <VStack gap={6}>
                <Text type="supporting">
                  These controls apply after the relevant services restart.
                  Environment values provide the initial defaults.
                </Text>
                {advancedGroups.map((group) => (
                  <SettingsGroup
                    key={group.title}
                    title={group.title}
                    description="Saved deployment defaults for this service."
                    disabled={pending}
                  >
                    {numericInputs(group.fields)}
                  </SettingsGroup>
                ))}
              </VStack>
            </VStack>
          </Collapsible>

          {save.error && (
            <Banner
              status="error"
              title={
                refresh.error
                  ? "Could not reload settings"
                  : "Could not save settings"
              }
              description={
                refresh.error
                  ? "Your edits are still here. Try again."
                  : save.error instanceof APIError
                    ? save.error.message
                    : "The server may have saved your changes. Try again or reload the saved settings."
              }
            />
          )}
          <HStack gap={3} wrap="wrap" align="center">
            <Button
              type="submit"
              variant="primary"
              label={save.isPending ? "Saving…" : "Save settings"}
              isDisabled={!canSave}
              isLoading={save.isPending}
            />
            {!save.error ? (
              <Button
                label="Discard edits"
                isDisabled={!dirty || pending}
                onClick={() => {
                  apply(original);
                  save.reset();
                  refresh.reset();
                }}
              />
            ) : (
              <Button
                label="Discard and reload"
                isDisabled={pending}
                isLoading={refresh.isPending}
                onClick={() => refresh.mutate()}
              />
            )}
            {!dirty && save.isSuccess ? (
              <Saved>Review settings saved.</Saved>
            ) : !dirty && refresh.isSuccess ? (
              <Saved>Saved settings loaded.</Saved>
            ) : (
              <Text type="supporting" role="status">
                {dirty ? "Unsaved changes" : "No unsaved changes"}
              </Text>
            )}
          </HStack>
        </VStack>
      </Form>
      <VStack gap={4} as="section" ref={ref}>
        <HStack gap={3} wrap="wrap" vAlign="center" hAlign="between">
          <Heading level={2}>Settings loaded by services</Heading>
        </HStack>
        <VStack gap={4}>
          <Prose>
            <Text as="p" color="secondary">
              Last 50 service starts. These records show which revision was
              loaded at startup; use Health to check current workers. Restart
              services through your deployment platform.
            </Text>
          </Prose>
          <DeploymentLink />
          {!data.startup_loads.length ? (
            <Text as="p" color="secondary">
              No startup observations yet.
            </Text>
          ) : compact ? (
            <List aria-label="Service starts" hasDividers>
              {data.startup_loads.map((row, index) => (
                <ListItem
                  key={index}
                  label={row.service}
                  description={
                    <VStack gap={1}>
                      <Text maxLines={6}>{row.hostname}</Text>
                      <Text>
                        {row.revision === null ? "Environment" : `Revision ${row.revision}`}
                        {" · "}
                        {policyStatus(row.revision)}
                      </Text>
                      <Text type="supporting">{time(row.loaded_at)}</Text>
                    </VStack>
                  }
                />
              ))}
            </List>
          ) : (
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHeaderCell>Service</TableHeaderCell>
                  <TableHeaderCell>Instance</TableHeaderCell>
                  <TableHeaderCell>Revision</TableHeaderCell>
                  <TableHeaderCell>Policy status</TableHeaderCell>
                  <TableHeaderCell>Loaded</TableHeaderCell>
                </TableRow>
              </TableHeader>
              <TableBody>
                {data.startup_loads.map((row, index) => (
                  <TableRow key={index}>
                    <TableCell>{row.service}</TableCell>
                    <TableCell>
                      <Code>{row.hostname}</Code>
                    </TableCell>
                    <TableCell>{row.revision ?? "Environment"}</TableCell>
                    <TableCell>{policyStatus(row.revision)}</TableCell>
                    <TableCell>{time(row.loaded_at)}</TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          )}
        </VStack>
      </VStack>
      <VStack gap={4} as="section">
        <HStack gap={3} wrap="wrap" vAlign="center" hAlign="between">
          <Heading level={2}>Settings history</Heading>
        </HStack>
        <VStack gap={4}>
          {before !== null && <Freshness query={older} interval={false} />}
          {history?.history.map((revision) => (
            <HStack gap={3} wrap="wrap" vAlign="center" key={revision.id}>
              <VStack gap={3}>
                <strong>Revision {revision.id}</strong>
                <Text as="p">{revision.reason}</Text>
                <Text color="secondary">
                  {time(revision.created_at)} · {revision.actor}
                </Text>
              </VStack>
              <Button
                label={"Restore to editor"}
                variant="secondary"
                type="button"
                isDisabled={revision.id === data.revision || pending || save.isError}
                onClick={() => {
                  // Restore against the latest known revision, even if the
                  // selected settings match the draft's previous baseline.
                  if (data.revision > original.revision) setOriginal(data);
                  setDraft(revision.settings);
                  setRestoredRevision(revision.id);
                  window.scrollTo({ top: 0, behavior: "instant" });
                }}
              />
            </HStack>
          ))}
          {history?.history.length === 0 && (
            <Text as="p" color="secondary">
              Saving a policy creates its first revision.
            </Text>
          )}
          <HStack gap={3} wrap="wrap" vAlign="center" hAlign="between">
            <Button
              label={"Newest"}
              variant="secondary"
              type="submit"
              isDisabled={before === null}
              onClick={() => setBefore(null)}
            />
            <Button
              label={"Older"}
              variant="secondary"
              type="submit"
              isDisabled={!history?.next_before_id}
              onClick={() => setBefore(history?.next_before_id ?? null)}
            />
          </HStack>
        </VStack>
      </VStack>
    </>
  );
}
