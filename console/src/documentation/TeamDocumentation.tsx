import { Banner } from "@astryxdesign/core/Banner";
import { Button } from "@astryxdesign/core/Button";
import { HStack, VStack } from "@astryxdesign/core/Layout";
import { SegmentedControl, SegmentedControlItem } from "@astryxdesign/core/SegmentedControl";
import { Table, proportional, type TableColumn } from "@astryxdesign/core/Table";
import { Heading, Text } from "@astryxdesign/core/Text";
import { useMutation, useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { APIError, read, write } from "../api";
import type { components } from "../api.generated";
import { ScopedLink as Link, useScope } from "../scope";
import { Form, Freshness, Saved } from "../ui";
import {
  type Mode,
  modeOptions,
  documentationModeLabel,
  EffectiveMode,
  ModeHelp,
  DeploymentPaused,
} from "./DocumentationMode";
import { usePolicyRefresh } from "./usePolicyRefresh";

type TeamPolicy = components["schemas"]["TeamDocumentationPolicy"];

export function TeamDocumentationSection({ teamId }: { teamId: number }) {
  const scope = useScope();
  const query = useQuery({
    queryKey: ["team-documentation", teamId, "scoped", scope.key],
    queryFn: ({ signal }) =>
      read<TeamPolicy>(
        scope.path(`/api/teams/${teamId}/documentation`),
        signal,
      ),
    refetchOnWindowFocus: false,
  });
  return (
    <VStack gap={4} as="section">
      <Heading level={2}>Documentation reviews</Heading>
      <ModeHelp />
      <Freshness query={query} interval={false} />
      {query.data && <TeamDocumentationEditor initial={query.data} />}
    </VStack>
  );
}

function TeamDocumentationEditor({ initial }: { initial: TeamPolicy }) {
  const scope = useScope();
  const refresh = usePolicyRefresh();
  const [mode, setMode] = useState<Mode>(initial.default_mode);
  const [preview, setPreview] = useState(initial);
  const [after, setAfter] = useState(0);
  const [stale, setStale] = useState(false);
  const [saved, setSaved] = useState(false);
  const load = useMutation({
    mutationFn: (after: number) =>
      read<TeamPolicy>(
        scope.path(
          `/api/teams/${initial.team_id}/documentation?proposed_mode=${mode}&after_id=${after}`,
        ),
        new AbortController().signal,
      ),
    onSuccess: (data, after) => {
      if (after && data.revision !== preview.revision) {
        setStale(true);
        return;
      }
      setPreview(data);
      setAfter(after);
      setStale(false);
      setSaved(false);
    },
  });
  const save = useMutation({
    mutationFn: () =>
      write<TeamPolicy>(
        scope.path(`/api/teams/${initial.team_id}/documentation`),
        "PUT",
        {
          mode,
          expected_revision: preview.revision,
        } satisfies components["schemas"]["TeamDocumentationUpdate"],
      ),
    onSuccess: async (data) => {
      setPreview(data);
      setAfter(0);
      setMode(data.default_mode);
      setSaved(true);
      await refresh();
    },
    onError: (error) => {
      if (error instanceof APIError && error.status === 409) setStale(true);
    },
  });
  const busy = load.isPending || save.isPending;
  const dirty = mode !== preview.default_mode;
  const reviewed = !stale && preview.proposed_mode === mode;
  const columns: TableColumn<TeamPolicy["repositories"][number]>[] = [
    {
      key: "repository",
      header: "Repository",
      width: proportional(2, { minWidth: 220 }),
      renderCell: (row) => (
        <Link
          to={`/repositories?documentation_repository=${row.repository_id}`}
        >
          {row.repository}
        </Link>
      ),
    },
    {
      key: "repository_override",
      header: "Policy",
      width: proportional(1, { minWidth: 160 }),
      renderCell: (row) =>
        row.repository_override === null
          ? "Inherits team default"
          : `Exception · ${documentationModeLabel(row.repository_override)}`,
    },
    {
      key: "before",
      header: "Current effective mode",
      width: proportional(1, { minWidth: 150 }),
      renderCell: (row) => <EffectiveMode mode={row.before} />,
    },
    {
      key: "after",
      header: "After saving",
      width: proportional(1, { minWidth: 150 }),
      renderCell: (row) => <EffectiveMode mode={row.after} />,
    },
  ];
  return (
    <VStack gap={4}>
      <DeploymentPaused enabled={preview.deployment_enabled} />
      <Form
        onSubmit={(event) => {
          event.preventDefault();
          if (reviewed && dirty && preview.can_manage) save.mutate();
        }}
      >
        <VStack gap={4}>
          {/* Three mutually exclusive modes, all visible: the choice is what
              this section is for, so it should not be hidden behind a menu. */}
          <VStack gap={2}>
            <Text>Team default</Text>
            <HStack hAlign="start">
              <SegmentedControl
                label="Team documentation review default"
                value={mode}
                isDisabled={busy || !preview.can_manage}
                disabledMessage={
                  preview.can_manage
                    ? undefined
                    : "A team maintainer or platform administrator can change this default."
                }
                onChange={(value) => {
                  setMode(value as Mode);
                  setSaved(false);
                  save.reset();
                }}
              >
                {modeOptions.map((option) => (
                  <SegmentedControlItem
                    key={option.value}
                    value={option.value}
                    label={option.label}
                  />
                ))}
              </SegmentedControl>
            </HStack>
          </VStack>
          <Text color="secondary">
            Applies to {preview.inherited_count} inherited{" "}
            {preview.inherited_count === 1 ? "repository" : "repositories"}.{" "}
            {preview.exception_count}{" "}
            {preview.exception_count === 1
              ? "repository has"
              : "repositories have"}{" "}
            an explicit override and will keep it.
          </Text>
          {preview.can_manage && (
            <HStack gap={3} wrap="wrap">
              <Button
                label={stale ? "Refresh impact preview" : "Preview impact"}
                isDisabled={busy}
                isLoading={load.isPending}
                onClick={() => {
                  save.reset();
                  load.mutate(0);
                }}
              />
              <Button
                label="Save team default"
                type="submit"
                variant="primary"
                isDisabled={busy || !dirty || !reviewed}
                isLoading={save.isPending}
              />
            </HStack>
          )}
          {!preview.can_manage && (
            <Text type="supporting">
              A team maintainer or platform administrator can change this
              default.
            </Text>
          )}
          {stale && (
            <Banner
              status="warning"
              title="The policy changed while you were editing"
              description="Your selection is preserved. Refresh the impact preview, review the changes, and save again."
            />
          )}
          {load.isError && (
            <Banner
              status="error"
              title="Could not load the impact preview"
              description={load.error.message}
            />
          )}
          {save.isError && !stale && (
            <Banner
              status="error"
              title="Could not save the team default"
              description={save.error.message}
            />
          )}
          {saved && <Saved>Team default saved.</Saved>}
        </VStack>
      </Form>
      {reviewed ? (
        <>
          <Heading level={3}>Repository impact</Heading>
          {preview.repositories.length ? (
            <Table
              data={preview.repositories}
              columns={columns}
              idKey="repository_id"
              verticalAlign="top"
            />
          ) : (
            <Text color="secondary">
              No repositories are assigned to this team.
            </Text>
          )}
          {(after > 0 || preview.next_after_id !== null) && (
            <HStack gap={3}>
              <Button
                label="First repositories"
                isDisabled={busy || after === 0}
                onClick={() => load.mutate(0)}
              />
              <Button
                label="More repositories"
                isDisabled={busy || preview.next_after_id === null}
                onClick={() => {
                  if (preview.next_after_id !== null)
                    load.mutate(preview.next_after_id);
                }}
              />
            </HStack>
          )}
        </>
      ) : (
        <Text color="secondary">
          Preview the selected mode to see its effect on repositories before
          saving.
        </Text>
      )}
    </VStack>
  );
}

export function ApprovalDocumentationSummary({ teamId }: { teamId: number }) {
  const scope = useScope();
  const query = useQuery({
    queryKey: ["team-documentation", teamId, "scoped", scope.key],
    queryFn: ({ signal }) =>
      read<TeamPolicy>(
        scope.path(`/api/teams/${teamId}/documentation?limit=1`),
        signal,
      ),
  });
  return (
    <VStack gap={2}>
      <Freshness query={query} interval={false} />
      {query.data && (
        <Text as="p">
          Destination team documentation default:{" "}
          {documentationModeLabel(query.data.default_mode)}
          {query.data.deployment_enabled
            ? "."
            : ". Documentation reviews are currently disabled for the deployment."}{" "}
          Existing repository overrides are preserved.
        </Text>
      )}
    </VStack>
  );
}
