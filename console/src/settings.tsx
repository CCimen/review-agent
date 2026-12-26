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
import { useEffect, useRef, useState } from "react";
import { SettingsTabs } from "./layout/SettingsTabs";
import { APIError, isTemporaryFailure, read, write } from "./api";
import type { components } from "./api.generated";
import { DeploymentLink } from "./deployment";
import { EmailDelivery } from "./email";
import { ModelField, effortOptions, providerOptions } from "./modelField";
import { Providers } from "./providers";
import { Freshness, Prose, Saved, time } from "./ui";
import { useTableLayout } from "./useTableLayout";

import {
  advancedGroups, changes, disableDocumentation, numericFields,
  type NumericField, type Page, type Revision, type Settings, type SettingsDraft,
} from "./settingsFields";
import { SettingsChanges, SettingsHistory, useSettingsHistory } from "./settingsHistory";

type ModelPage = components["schemas"]["ProviderModelPage"];

export function SettingsPage() {
  const pages = useSettingsHistory();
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
      {pages.query.error instanceof APIError && pages.query.error.status === 403 ? (
        <Banner
          status="error"
          title="Settings access denied"
          description="Review settings are hidden. Check your access and try again."
          endContent={
            <Button
              label="Retry"
              ref={button => {
                if (button && document.activeElement === document.body) button.focus();
              }}
              onClick={() => void pages.query.refetch()}
            />
          }
        />
      ) : (
        <Freshness query={pages.query} interval={false} showingData={!!pages.latest} />
      )}
      {pages.latest && (
        <SettingsEditor data={pages.latest} pages={pages} />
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
  pages,
}: {
  data: Page;
  pages: ReturnType<typeof useSettingsHistory>;
}) {
  const client = useQueryClient();
  const { compact, ref } = useTableLayout(760);
  const [original, setOriginal] = useState(data);
  const current = original.revision > data.revision ? original : data;
  const policyStatus = (revision: number | null) =>
    (revision ?? 0) === current.revision ? "Current at startup" : "Older settings loaded";
  const [draft, setDraft] = useState<SettingsDraft>(data.settings);
  const [editingNumber, setEditingNumber] = useState(false);
  const [restored, setRestored] = useState<Revision | null>(null);
  const notice = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (restored) notice.current?.focus();
  }, [restored]);
  const models = useQuery({
    queryKey: ["provider-models"],
    queryFn: ({ signal }) => read<ModelPage>("/api/providers/models", signal),
    refetchInterval: false,
    staleTime: 300_000,
  });
  function apply(saved: Page) {
    setOriginal(saved);
    setDraft(saved.settings);
    setRestored(null);
  }
  const save = useMutation({
    // A disconnected browser must not queue a settings write for a later session.
    networkMode: "always",
    mutationFn: () =>
      write<Revision>("/api/settings", "PUT", {
        expected_revision: original.revision,
        expected_defaults_revision: original.defaults_revision,
        settings: draft,
        reason:
          !restored
            ? "Deployment settings updated"
            : changes(restored.settings, draft).length
              ? `Settings edited after loading revision ${restored.id}`
              : `Settings restored from revision ${restored.id}`,
      }),
    // A denial applies to the access revision used to submit this request.
    onMutate: () => pages.onDenied,
    onError: (error: Error, _, deny) => deny?.(error),
    onSuccess: async (revision) => {
      const saved = {
        settings: revision.settings,
        revision: revision.id,
        defaults_revision: original.defaults_revision,
      };
      apply(data.revision > revision.id ? data : { ...data, ...saved });
      // Invalidation alone would join an initial read started before this save.
      const queryKey = pages.ownerKey;
      await client.cancelQueries({ queryKey });
      // Refresh retained comparisons without marking a failed read as successful.
      for (const query of client.getQueryCache().findAll({ queryKey })) {
        const { error } = query.state;
        if (error && !isTemporaryFailure(error)) continue;
        const page = query.state.data as Page | undefined;
        if (page && page.revision < revision.id)
          query.setState({ data: { ...page, ...saved } });
      }
      void client.invalidateQueries({ queryKey });
    },
  });
  const refresh = useMutation({
    networkMode: "always",
    mutationFn: async () => {
      const result = await pages.query.refetch({ throwOnError: true });
      if (!result.data) throw new Error("Could not reload settings.");
      return result.data;
    },
    onSuccess: (saved) => {
      apply(saved);
      save.reset();
    },
  });
  const pending = save.isPending || refresh.isPending;
  const conflict = save.error instanceof APIError && save.error.status === 409;
  const dirty = changes(original.settings, draft).length > 0;
  const defaultsChanged = data.revision === original.revision &&
    (original.defaults_revision !== data.defaults_revision || changes(original.settings, data.settings).length > 0);
  useEffect(() => {
    // A partial number can equal the original value while the user is still typing.
    if (editingNumber || dirty || pending || (!defaultsChanged && data.revision <= original.revision)) return;
    apply(data);
    save.reset();
    refresh.reset();
  }, [data, original.revision, defaultsChanged, editingNumber, dirty, pending, save.reset, refresh.reset]);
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
    pages.ready && !!original.defaults_revision && !!data.defaults_revision &&
    !pending && !conflict && !defaultsChanged;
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
          {restored && (
            <VStack gap={2} ref={notice} tabIndex={-1}>
              <Text>Revision {restored.id} loaded into the editor. Review your changes before saving.</Text>
            </VStack>
          )}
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
              description={disableDocumentation}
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

          {defaultsChanged && dirty && (
            <Banner
              status="warning"
              title="Environment defaults changed"
              description="Your edits are still here. Discard and reload removes all unsaved edits and loads the current defaults."
            />
          )}
          {dirty && (
            <Collapsible defaultIsOpen={false} trigger="Review changes before saving">
              <SettingsChanges saved={original} next={draft} label="Your draft" />
            </Collapsible>
          )}
          {(save.error || refresh.error) && (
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
            {!save.error && !defaultsChanged ? (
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
      {pages.ready && serviceStarts()}
      {pages.ready && !data.defaults_revision && (
        <Banner status="warning" title="Saving and restoring are unavailable" description="Reload after the server update to save or restore settings." />
      )}
      {pages.ready && !!data.defaults_revision && (
        <SettingsHistory
          key={pages.access}
          pages={pages}
          data={current}
          draft={dirty ? draft : undefined}
          disabled={pending || save.isError}
          onLoad={(saved, target) => {
            refresh.reset();
            setOriginal(saved);
            setDraft(target.settings);
            setRestored({ ...target });
          }}
        />
      )}
    </>
  );

  function serviceStarts() {
    return (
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
    );
  }
}
