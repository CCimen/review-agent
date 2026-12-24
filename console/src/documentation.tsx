import { Banner } from "@astryxdesign/core/Banner";
import { Button } from "@astryxdesign/core/Button";
import { Code } from "@astryxdesign/core/CodeBlock";
import { Collapsible } from "@astryxdesign/core/Collapsible";
import { useMediaQuery } from "@astryxdesign/core/hooks";
import { List, ListItem } from "@astryxdesign/core/List";
import { HStack, VStack } from "@astryxdesign/core/Layout";
import {
  MetadataList,
  MetadataListItem,
} from "@astryxdesign/core/MetadataList";
import {
  SegmentedControl,
  SegmentedControlItem,
} from "@astryxdesign/core/SegmentedControl";
import { StatusDot } from "@astryxdesign/core/StatusDot";
import {
  Table,
  pixel,
  proportional,
  type TableColumn,
} from "@astryxdesign/core/Table";
import { TextInput } from "@astryxdesign/core/TextInput";
import { Heading, Text } from "@astryxdesign/core/Text";
import { type QueryClient, useMutation, useMutationState, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { useLocation } from "react-router-dom";
import documentationStarter from "../../examples/repository-context/.review-agent/documentation.toml?raw";
import { APIError, isTemporaryFailure, read, write } from "./api";
import type { Account, RepositoryPage } from "./api";
import type { components } from "./api.generated";
import { isAdmin, ScopedLink as Link, teamIdFromPath, useScope } from "./scope";
import {
  Copy,
  Empty,
  ExternalLink,
  Form,
  Freshness,
  Loading,
  Saved,
  time,
  useFilters,
  useLiveSearch,
} from "./ui";

type Mode = components["schemas"]["DocumentationMode"];
type ResolvedMode = components["schemas"]["ResolvedDocumentationMode"];
type TeamPolicy = components["schemas"]["TeamDocumentationPolicy"];
type RepositoryPolicy = components["schemas"]["RepositoryDocumentationPolicy"];
type OwnershipPreview = components["schemas"]["OwnershipDocumentationPreview"];

const modeOptions = [
  { value: "off", label: "Off" },
  { value: "manual", label: "Manual" },
  { value: "automatic", label: "Automatic" },
];
function documentationModeLabel(mode: Mode) {
  return modeOptions.find((option) => option.value === mode)?.label ?? mode;
}

export function DocumentationReviewEvidence({
  result,
  repository,
}: {
  result: components["schemas"]["DocumentationReviewSummary"];
  repository: string;
}) {
  const isNarrow = useMediaQuery("(max-width: 768px)");
  const labels: Record<components["schemas"]["DocumentationOutcome"], string> =
    {
      not_needed: "No relevant documentation changes",
      no_mismatch_found: "No mismatch found in the selected scope",
      findings: "Documentation changes suggested",
      incomplete: "Documentation review incomplete",
      not_configured: "No merged documentation rules",
      invalid_configuration: "Documentation rules need correction",
      unavailable: "Documentation evidence unavailable",
    };
  const source = (revision: string, path: string) =>
    `https://github.com/${repository}/blob/${revision}/${path.split("/").map(encodeURIComponent).join("/")}`;
  const incomplete =
    result.outcome !== null &&
    ["incomplete", "invalid_configuration", "unavailable"].includes(
      result.outcome,
    );
  return (
    <VStack gap={4}>
      {incomplete ? (
        <Banner
          status="warning"
          title={labels[result.outcome!]}
          description="The selected documentation could not be fully assessed. Review the recorded gaps before relying on this result."
        />
      ) : (
        <Heading level={3}>
          {result.outcome
            ? labels[result.outcome]
            : "Documentation assessment in progress"}
        </Heading>
      )}
      <Text as="p" color="secondary">
        {result.outcome === "not_needed"
          ? "No documentation assessment was needed for the matched changes."
          : result.coverage_complete
            ? "Selected documentation coverage is complete."
            : "Selected documentation coverage is not complete."}{" "}
        This result applies to the recorded change and scope.{" "}
        {result.outcome === null
          ? "The assessment is not final."
          : result.semantic_inference_used
            ? "Model-assisted assessment was used."
            : "No model-assisted assessment was used."}
      </Text>
      {result.incomplete_reasons.length > 0 && (
        <VStack as="ul" gap={2}>
          {result.incomplete_reasons.map((reason) => (
            <li key={reason}>{reason.replaceAll("_", " ")}</li>
          ))}
        </VStack>
      )}
      <Collapsible
        defaultIsOpen={false}
        trigger="Documentation scope and evidence"
      >
        <VStack gap={4}>
          <MetadataList
            columns={isNarrow ? "single" : "multi"}
            label={{ position: isNarrow ? "start" : "top" }}
          >
            <MetadataListItem label="Policy at target base">
              <ExternalLink
                href={source(
                  result.base_sha,
                  ".review-agent/documentation.toml",
                )}
              >
                <Code>{result.base_sha.slice(0, 12)}</Code>
              </ExternalLink>
            </MetadataListItem>
            <MetadataListItem label="Comparison commit">
              {result.comparison_sha ? (
                <ExternalLink
                  href={`https://github.com/${repository}/commit/${result.comparison_sha}`}
                >
                  <Code>{result.comparison_sha.slice(0, 12)}</Code>
                </ExternalLink>
              ) : (
                "Unavailable"
              )}
            </MetadataListItem>
            <MetadataListItem label="Reviewed head">
              <ExternalLink
                href={`https://github.com/${repository}/commit/${result.head_sha}`}
              >
                <Code>{result.head_sha.slice(0, 12)}</Code>
              </ExternalLink>
            </MetadataListItem>
          </MetadataList>
          {result.scope ? (
            <>
              <Heading level={4}>
                Selected documents · {result.scope.documents.length}
              </Heading>
              {result.scope.documents.length ? (
                <VStack as="ul" gap={2}>
                  {result.scope.documents.map((path) => (
                    <li key={path}>
                      <ExternalLink href={source(result.head_sha, path)}>
                        {path}
                      </ExternalLink>
                    </li>
                  ))}
                </VStack>
              ) : (
                <Text color="secondary">No documents selected.</Text>
              )}
              {result.scope.areas.map((area) => (
                <VStack key={area.id} gap={1}>
                  <Text weight="semibold">{area.id}</Text>
                  <Text as="p">{area.intent}</Text>
                  <Text type="supporting">
                    Matched changes: {area.matched_paths.join(", ")}
                  </Text>
                </VStack>
              ))}
              {result.scope.exclusions.length > 0 && (
                <>
                  <Heading level={4}>Excluded paths</Heading>
                  <VStack as="ul" gap={2}>
                    {result.scope.exclusions.map((item, index) => (
                      <li key={`${item.path}:${index}`}>
                        {item.path} · {item.reason}
                      </li>
                    ))}
                  </VStack>
                </>
              )}
              {result.scope.unmapped_paths.length > 0 && (
                <>
                  <Heading level={4}>Unmapped changes</Heading>
                  <Text>{result.scope.unmapped_paths.join(", ")}</Text>
                </>
              )}
            </>
          ) : (
            <Text color="secondary">
              A documentation scope was not established.
            </Text>
          )}
          <Heading level={4}>
            Recorded source reads · {result.evidence.length}
          </Heading>
          <Text as="p" color="secondary">
            These are the exact revisions and line ranges returned during this
            request, including unavailable evidence. Policy and ADR reads may
            differ from the repository's current default branch.
          </Text>
          <VStack as="ul" gap={2}>
            {result.evidence.map((entry, index) => (
              <li key={index}>
                <ExternalLink
                  href={`${source(entry.revision, entry.path)}${entry.start_line === null ? "" : `#L${entry.start_line}${entry.end_line === entry.start_line ? "" : `-L${entry.end_line}`}`}`}
                >
                  {entry.path}
                </ExternalLink>{" "}
                · {entry.role} · {entry.revision.slice(0, 12)}
                {entry.unavailable_reason
                  ? ` · ${entry.unavailable_reason.replaceAll("_", " ")}`
                  : entry.total_lines === 0
                    ? " · Empty file"
                    : ` · Lines ${entry.start_line}–${entry.end_line} of ${entry.total_lines}`}
              </li>
            ))}
          </VStack>
        </VStack>
      </Collapsible>
    </VStack>
  );
}
function modeSource(mode: ResolvedMode) {
  return mode.source === "repository"
    ? "Repository override"
    : mode.source === "team"
      ? "Team default"
      : "Unassigned default";
}
function EffectiveMode({ mode }: { mode: ResolvedMode }) {
  return (
    <VStack gap={1}>
      <Text>{documentationModeLabel(mode.effective_mode)}</Text>
      <Text type="supporting" color="secondary">
        {modeSource(mode)}
        {!mode.deployment_enabled
          ? ` · ${documentationModeLabel(mode.configured_mode)} when enabled`
          : ""}
      </Text>
    </VStack>
  );
}
function ModeHelp() {
  return (
    <Text as="p" color="secondary">
      Manual runs when a developer posts /review docs. Automatic also checks
      eligible pull request changes. Off prevents documentation reviews.
      Repository rules determine which documents and changes are relevant.
    </Text>
  );
}
function DeploymentPaused({ enabled }: { enabled: boolean }) {
  const scope = useScope();
  return !enabled ? (
    <Banner
      status="info"
      title="Documentation reviews are disabled for this deployment"
      description="Your mode is saved, but reviews remain off until an owner enables documentation reviews in Settings."
      /* An owner can act on this here rather than hunting for the switch. */
      endContent={
        scope.current.role === "owner" ? (
          <Link to="/settings">Open Settings</Link>
        ) : undefined
      }
    />
  ) : null;
}
function refreshPolicyLists(client: QueryClient) {
  return Promise.all([
    "team-documentation",
    "repository-documentation",
    "team-repositories",
    "repositories",
    "teams",
    "team",
    "audit",
    "me",
  ].map((key) => client.invalidateQueries({ queryKey: [key] })));
}

function usePolicyRefresh() {
  const client = useQueryClient();
  return (completed?: OwnershipPreview) =>
    Promise.all([
      // A receipt closes its own preview. Other open previews still need
      // to reflect the new owner or policy.
      client.invalidateQueries({
        queryKey: ["ownership-documentation"],
        predicate: ({ queryKey: [, repo, team] }) =>
          !completed || repo !== completed.repository_id || team !== completed.destination_team_id,
      }),
      refreshPolicyLists(client),
    ]);
}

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

export function RepositoryDocumentationSection({
  repositoryId,
  close,
}: {
  repositoryId: number;
  close?: () => void;
}) {
  const scope = useScope();
  const query = useQuery({
    queryKey: ["repository-documentation", repositoryId, "scoped", scope.key],
    queryFn: ({ signal }) =>
      read<RepositoryPolicy>(
        scope.path(`/api/repositories/${repositoryId}/documentation`),
        signal,
      ),
    refetchOnWindowFocus: false,
  });
  return (
    <VStack as="section" gap={4}>
      <HStack gap={3} wrap="wrap" justify="between" align="center">
        <Heading level={2}>
          Documentation reviews{query.data ? ` · ${query.data.repository}` : ""}
        </Heading>
        {close && (
          <Button
            label="Close documentation settings"
            variant="ghost"
            onClick={close}
          />
        )}
      </HStack>
      <Freshness query={query} interval={false} />
      {query.data && (
        <RepositoryDocumentationEditor
          key={`${repositoryId}:${scope.key}`}
          initial={query.data}
        />
      )}
    </VStack>
  );
}

function RepositoryDocumentationEditor({
  initial,
}: {
  initial: RepositoryPolicy;
}) {
  const scope = useScope();
  const refresh = usePolicyRefresh();
  const isNarrow = useMediaQuery("(max-width: 768px)");
  const [policy, setPolicy] = useState(initial);
  const [mode, setMode] = useState<Mode | "inherit">(
    initial.repository_override ?? "inherit",
  );
  const [stale, setStale] = useState(false);
  const [saved, setSaved] = useState(false);
  const path = scope.path(
    `/api/repositories/${policy.repository_id}/documentation`,
  );
  const reload = useMutation({
    mutationFn: () =>
      read<RepositoryPolicy>(path, new AbortController().signal),
    onSuccess: (data) => {
      setPolicy(data);
      setStale(false);
      save.reset();
    },
  });
  const save = useMutation({
    mutationFn: () =>
      write<RepositoryPolicy>(path, "PUT", {
        mode: mode === "inherit" ? null : mode,
        expected_revision: policy.revision,
      } satisfies components["schemas"]["RepositoryDocumentationUpdate"]),
    onSuccess: async (data) => {
      setPolicy(data);
      setMode(data.repository_override ?? "inherit");
      setSaved(true);
      await refresh();
    },
    onError: (error) => {
      if (error instanceof APIError && error.status === 409) setStale(true);
    },
  });
  const refreshConfiguration = useMutation({
    mutationFn: () =>
      write<RepositoryPolicy>(
        scope.path(
          `/api/repositories/${policy.repository_id}/documentation/refresh`,
        ),
        "POST",
      ),
    onSuccess: async (data) => {
      setStale(data.revision !== policy.revision);
      setPolicy(data);
      await refresh();
    },
  });
  const busy =
    save.isPending || reload.isPending || refreshConfiguration.isPending;
  return (
    <VStack gap={4}>
      <MetadataList
        label={{ position: isNarrow ? "start" : "top" }}
        columns={isNarrow ? "single" : "multi"}
      >
        <MetadataListItem label="Effective mode">
          <EffectiveMode mode={policy.resolved} />
        </MetadataListItem>
        <MetadataListItem label="Owning team">
          {policy.team_id ? (
            <Link
              to={`/teams/${policy.team_id}?team_id=${policy.team_id}&tab=documentation`}
            >
              {policy.team_name}
            </Link>
          ) : (
            "Unassigned"
          )}
        </MetadataListItem>
        <MetadataListItem label="Checks permission">
          {
            {
              not_checked: "Not checked",
              ready: "Granted",
              missing_checks: "Checks permission approval needed",
              access_unavailable: "Repository access unavailable",
            }[policy.capability]
          }
        </MetadataListItem>
        <MetadataListItem label="Repository configuration">
          {
            {
              not_checked: "Not checked",
              valid: "Rules parsed",
              not_configured: "Waiting for merged documentation rules",
              invalid: "Rules need correction",
              unavailable: "Configuration unavailable",
            }[policy.configuration]
          }
        </MetadataListItem>
      </MetadataList>
      <DeploymentPaused enabled={policy.resolved.deployment_enabled} />
      <ModeHelp />
      <Form
        onSubmit={(event) => {
          event.preventDefault();
          if (!stale && policy.can_manage) save.mutate();
        }}
      >
        <VStack gap={4}>
          <VStack gap={2}>
            <Text>Repository mode</Text>
            <HStack hAlign="start">
              <SegmentedControl
                label="Repository documentation review mode"
                value={mode}
                isDisabled={busy || !policy.can_manage}
                disabledMessage={
                  policy.can_manage
                    ? undefined
                    : "A repository maintainer or platform administrator can change this mode."
                }
                onChange={(value) => {
                  setMode(value as Mode | "inherit");
                  setSaved(false);
                  save.reset();
                }}
              >
                <SegmentedControlItem value="inherit" label="Inherit" />
                {modeOptions.map((option) => (
                  <SegmentedControlItem
                    key={option.value}
                    value={option.value}
                    label={option.label}
                  />
                ))}
              </SegmentedControl>
            </HStack>
            {/* What "Inherit" resolves to belongs beside the choice, not
                inside a segment label that would crowd the other three. */}
            <Text type="supporting">
              Inherit follows the {policy.team_id ? "team" : "unassigned"}{" "}
              default, {documentationModeLabel(policy.team_default ?? "manual")}
              .
            </Text>
          </VStack>
          {policy.can_manage ? (
            <HStack gap={3} wrap="wrap">
              <Button
                label="Save repository mode"
                type="submit"
                variant="primary"
                isDisabled={
                  busy ||
                  stale ||
                  mode === (policy.repository_override ?? "inherit")
                }
                isLoading={save.isPending}
              />
              {stale && (
                <Button
                  label="Refresh policy and keep selection"
                  isDisabled={busy}
                  onClick={() => reload.mutate()}
                />
              )}
            </HStack>
          ) : (
            <Text type="supporting">
              A team maintainer or platform administrator can change this mode.
            </Text>
          )}
          {stale && (
            <Banner
              status="warning"
              title="The repository policy changed"
              description="Your selection is preserved. Refresh the policy, review the effective mode and ownership, then save again."
            />
          )}
          {save.isError && !stale && (
            <Banner
              status="error"
              title="Could not save the repository mode"
              description={save.error.message}
            />
          )}
          {reload.isError && (
            <Banner
              status="error"
              title="Could not refresh the repository policy"
              description={reload.error.message}
            />
          )}
          {saved && <Saved>Repository mode saved.</Saved>}
        </VStack>
      </Form>
      <VStack gap={2}>
        <Heading level={3}>Rules and review scope</Heading>
        <Text as="p" color="secondary">
          Documentation rules live with the code in .review-agent/. Changes to
          rules and ADRs are reviewed in GitHub. Saving a mode here does not
          verify the repository configuration or GitHub access.
        </Text>
        <HStack gap={3} wrap="wrap">
          {policy.can_manage && (
            <Button
              label="Refresh configuration"
              variant="secondary"
              isDisabled={busy}
              isLoading={refreshConfiguration.isPending}
              onClick={() => refreshConfiguration.mutate()}
            />
          )}
          <Link
            to={
              policy.configuration_detail?.source_url ??
              `https://github.com/${policy.repository}/blob/HEAD/.review-agent/documentation.toml`
            }
          >
            Open repository rules on GitHub
          </Link>
          <Copy value={documentationStarter} label="Copy starter configuration">
            Starter configuration
          </Copy>
          <Copy value="/review docs" label="Copy documentation review command">
            /review docs
          </Copy>
          <Link
            to={`/history?${new URLSearchParams({ repository: policy.repository, purpose: "documentation" })}`}
          >
            Documentation review history
          </Link>
        </HStack>
        <Text as="p" color="secondary">
          Refresh reads the default branch without using a model. It validates
          rules and relationships; the review checks selected documents at the
          pull request's exact revisions. Adapt the starter paths to this
          repository and merge the file as .review-agent/documentation.toml.
        </Text>
        {refreshConfiguration.isError && (
          <Banner
            status="error"
            title="Could not refresh the repository configuration"
            description={refreshConfiguration.error.message}
          />
        )}
        {policy.configuration_detail && (
          <>
            <Text type="supporting">
              Read {time(policy.configuration_detail.read_at)}
              {policy.configuration_detail.default_branch
                ? ` · ${policy.configuration_detail.default_branch}`
                : ""}
              {policy.configuration_detail.revision
                ? ` · ${policy.configuration_detail.revision.slice(0, 12)}`
                : ""}
            </Text>
            {policy.configuration_detail.problem && (
              <Text as="p" role="status">
                {policy.configuration_detail.problem}
              </Text>
            )}
            {policy.configuration_detail.policy && (
              <Collapsible
                defaultIsOpen={false}
                trigger="Mappings and exclusions"
              >
                <VStack gap={4}>
                  {policy.configuration_detail.policy.areas.map((area) => (
                    <VStack gap={2} key={area.id}>
                      <Heading level={4}>{area.id}</Heading>
                      <Text as="p">{area.intent}</Text>
                      <Text>Changed sources: {area.sources.join(", ")}</Text>
                      <Text>
                        Maintained documents: {area.documents.join(", ")}
                      </Text>
                    </VStack>
                  ))}
                  {policy.configuration_detail.policy.ignore_changes.length >
                    0 && (
                    <>
                      <Heading level={4}>Ignored changes</Heading>
                      {policy.configuration_detail.policy.ignore_changes.map(
                        (rule, index) => (
                          <Text as="p" key={index}>
                            {rule.paths.join(", ")} · {rule.reason}
                          </Text>
                        ),
                      )}
                    </>
                  )}
                  {policy.configuration_detail.policy.ignore_documents.length >
                    0 && (
                    <>
                      <Heading level={4}>Excluded documents</Heading>
                      {policy.configuration_detail.policy.ignore_documents.map(
                        (rule, index) => (
                          <Text as="p" key={index}>
                            {rule.paths.join(", ")} · {rule.reason}
                          </Text>
                        ),
                      )}
                    </>
                  )}
                </VStack>
              </Collapsible>
            )}
          </>
        )}
      </VStack>
    </VStack>
  );
}

type OwnershipAction = {
  repositoryId: number;
  destinationTeamId: number;
  expectedTeamId: number | null;
  missingFromSource?: boolean;
  label: string;
  done: (message: string) => void;
  trackMove?: (repositoryId: number, destinationTeamId: number) => {
    retrying: boolean;
    markUncertain: () => void;
    reject: () => void;
  };
};

// Replace lost focus without interrupting an operator who has moved on.
function focusIfLost(element: HTMLElement | null) {
  // The disabled submit can still hold focus until the next layout.
  const active = document.activeElement;
  if (active === document.body ||
      (active?.matches(":disabled") && element?.closest("form")?.contains(active))) {
    element?.focus();
  }
}

function ownershipMessage(confirmed: OwnershipPreview) {
  return `${confirmed.repository} now belongs to ${confirmed.destination_team_name}`;
}

function currentOwner(preview: OwnershipPreview) {
  return preview.previous_team_id === null
    ? `${preview.repository} is unassigned.`
    : `${preview.repository} is assigned to team #${preview.previous_team_id}.`;
}

function matchesAssignment(
  preview: OwnershipPreview | undefined,
  repositoryId: number,
  destinationTeamId: number,
): preview is OwnershipPreview {
  return preview?.repository_id === repositoryId &&
    preview.destination_team_id === destinationTeamId &&
    Boolean(preview.repository?.trim() && preview.destination_team_name?.trim() && preview.revision);
}

export function OwnershipReceipt({ title, dismiss }: { title: string; dismiss?: () => void }) {
  return (
    <Banner
      ref={focusIfLost}
      tabIndex={-1}
      status="success"
      title={title}
      description="Its retained review history is available to this team."
      collapsible={false}
      isDismissable={!!dismiss}
      onDismiss={dismiss}
    />
  );
}

function ownershipFailure(error: Error, retrying = false) {
  // Rejecting a retry says nothing about an earlier, possibly queued PUT.
  const temporary = isTemporaryFailure(error);
  const uncertain = temporary || retrying;
  return {
    uncertain,
    needsCheck: uncertain || (error instanceof APIError && error.status === 409),
    rejectedRetry: retrying && !temporary ? error.message : undefined,
  };
}

const ownershipKey = ["save-repository-owner"];

export function usePendingOwnershipIds() {
  const { current } = useScope();
  const pending = useMutationState({
    filters: { mutationKey: ownershipKey, status: "pending" },
    select: (mutation) => mutation.options.mutationKey,
  });
  const ids = new Set<number>();
  for (const key of pending) {
    if (key?.[1] === current.id && typeof key[2] === "number") ids.add(key[2]);
  }
  return ids;
}

function useOwnershipChange({
  repositoryId, destinationTeamId, expectedTeamId, label, done, trackMove,
}: OwnershipAction) {
  const refresh = usePolicyRefresh();
  const { current } = useScope();
  // Only the mounted selection may show a receipt or change the URL. If
  // it was replaced, refresh every preview, including a reselected team.
  const complete = useRef<typeof done | null>(null);
  useLayoutEffect(() => {
    complete.current = done;
    return () => { complete.current = null; };
  }, [done]);
  const save = useMutation({
    mutationKey: [...ownershipKey, current.id, repositoryId],
    onMutate: () => trackMove?.(repositoryId, destinationTeamId),
    networkMode: "always",
    retry: false,
    mutationFn: (confirmed: OwnershipPreview) =>
      write(`/api/repository-ownership/${repositoryId}`, "PUT", {
        team_id: destinationTeamId,
        expected_team_id: expectedTeamId,
        expected_documentation_revision: confirmed.revision,
        reason: label,
      } satisfies components["schemas"]["RepositoryAssignment"], AbortSignal.timeout(30_000)),
    onError: (error, _, move) => {
      const failure = ownershipFailure(error, move?.retrying);
      if (failure.uncertain) move?.markUncertain();
      if (!complete.current) {
        // The server may have committed after the new scope loaded its lists.
        void refresh();
        return;
      }
      if (!failure.needsCheck) move?.reject();
    },
    onSuccess: (_, confirmed) => {
      const current = complete.current;
      current?.(ownershipMessage(confirmed));
      void refresh(current ? confirmed : undefined);
    },
  });
  return { save, failure: save.isError ? ownershipFailure(save.error, save.context?.retrying) : undefined };
}

export function OwnershipDocumentationAction(props: OwnershipAction) {
  const { repositoryId, destinationTeamId, expectedTeamId, label } = props;
  const [open, setOpen] = useState(expectedTeamId === null);
  const toggle = useRef<HTMLButtonElement>(null);
  useEffect(() => {
    if (expectedTeamId === null) toggle.current?.focus();
  }, [expectedTeamId]);
  // Keep the write and its observer alive if the preview is collapsed.
  const { save, failure } = useOwnershipChange(props);
  if ([repositoryId, destinationTeamId, expectedTeamId].some(
    (id) => id !== null && (!Number.isSafeInteger(id) || id < 1),
  )) return <Text>Cannot verify the repository or team ID.</Text>;
  return (
    <VStack gap={3}>
      <HStack gap={3}>
        <Button
          ref={toggle}
          label={open ? "Hide preview" : expectedTeamId === null ? label : "Preview move"}
          aria-expanded={open}
          onClick={() => setOpen(!open)}
        />
      </HStack>
      {!open && save.isPending && <Text role="status">Saving assignment…</Text>}
      {!open && save.isError && (
        <Banner
          status="warning"
          title="Could not confirm the assignment"
          description={failure?.uncertain
            ? "The move may already have completed. Reopen the preview to check repository ownership."
            : "Reopen the preview to check repository ownership."}
          collapsible={false}
        >
          {failure?.rejectedRetry && <Text>Retry failed. {failure.rejectedRetry}</Text>}
        </Banner>
      )}
      {open && (
        <OwnershipDocumentationConfirmation
          {...props}
          save={save}
          failure={failure}
          close={() => setOpen(false)}
        />
      )}
    </VStack>
  );
}

function useOwnershipPreview(repositoryId: number, destinationTeamId: number, enabled = true) {
  const scope = useScope();
  return useQuery({
    enabled,
    // Keep the access boundary, but a failed team filter must not cancel
    // this global admin read. Discard its result on unmount.
    queryKey: ["ownership-documentation", repositoryId, destinationTeamId, scope.key],
    gcTime: 0,
    queryFn: ({ signal }) =>
      read<OwnershipPreview>(
        // This admin-only check must see unassigned repositories and ones
        // that have already left the selected team after a lost response.
        `/api/repository-ownership/${repositoryId}/preview?destination_team_id=${destinationTeamId}`,
        AbortSignal.any([signal, AbortSignal.timeout(15_000)]),
      ),
    networkMode: "always",
    retry: false,
    staleTime: 0,
    refetchInterval: false,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
  });
}

type TrackedMove = Pick<OwnershipAction, "repositoryId" | "destinationTeamId"> & {
  view: symbol;
  uncertain?: boolean;
  displaced?: boolean;
};

// The scope can remount on either an access revision or a late team role.
// Keep identifiers, never the old preview, across that boundary.
export function useInterruptedMoves(current: Account | null | undefined) {
  const { pathname, search, state } = useLocation();
  const source = teamIdFromPath(pathname);
  const assigning = pathname === "/teams";
  const params = new URLSearchParams(search);
  // Search, paging and tabs do not settle an in-flight write.
  const repository = assigning ? params.get("assign_repository") : null;
  const sessionFor = (repo: string | null) => JSON.stringify([
    pathname, params.get("team_id"), current?.id, current?.role, repo,
  ]);
  const session = sessionFor(repository);
  const [tracked, setTracked] = useState<{ session: string; moves: TrackedMove[] }>({
    session, moves: [],
  });
  if (tracked.moves.length && tracked.session !== session) {
    // Follow the successful URL cleanup once. Returning to the original
    // assignment later starts a new decision.
    const receipt = assigning && !repository && state?.assignedRepository;
    const retained = receipt && tracked.session === sessionFor(String(receipt));
    setTracked({ session, moves: retained ? tracked.moves : [] });
  }
  if ((!source && !assigning) || !current || !isAdmin(current.role)) return null;

  function replaceMove(move: TrackedMove, replacement?: TrackedMove) {
    setTracked((previous) => ({
      ...previous,
      moves: replacement
        ? previous.moves.map(item => item === move ? replacement : item)
        : previous.moves.filter(item => item !== move),
    }));
  }
  const moves = tracked.session === session ? tracked.moves : [];
  return (view: symbol) => ({
    trackMove(repositoryId: number, destinationTeamId: number) {
      // Rejecting a later attempt does not settle a previous ambiguous write.
      const prior = moves.find(item => item.repositoryId === repositoryId && item.uncertain);
      const move = { repositoryId, destinationTeamId, view };
      setTracked((previous) => ({
        session, moves: [...previous.moves.filter((item) => item.repositoryId !== repositoryId), move],
      }));
      return {
        retrying: prior?.destinationTeamId === destinationTeamId,
        markUncertain: () => replaceMove(move, { ...move, uncertain: true }),
        reject: () => replaceMove(move, prior),
      };
    },
    assignmentId: assigning ? moves[0]?.repositoryId : undefined,
    leaveDestination(repositoryId: number) {
      // Replacing the keyed form loses its error, not the queued request.
      const move = moves.find(item => item.repositoryId === repositoryId && item.view === view);
      if (move?.uncertain && !move.displaced) replaceMove(move, { ...move, displaced: true });
    },
    dismiss: (repositoryId: number) => {
      const match = moves.find((move) => move.repositoryId === repositoryId);
      if (match) replaceMove(match);
    },
    rechecks: moves.filter(move => move.view !== view || move.displaced)
      .map(move => ({ ...move, inForm: move.view === view, dismiss: () => replaceMove(move) })),
  });
}

export function RecheckMove({
  repositoryId, destinationTeamId, uncertain, dismiss, onConfirmed,
}: TrackedMove & { dismiss: () => void; onConfirmed?: () => void }) {
  const pending = usePendingOwnershipIds().has(repositoryId);
  const query = useOwnershipPreview(repositoryId, destinationTeamId, !pending);
  const preview = query.data;
  const verified = !pending && query.isSuccess && query.fetchStatus === "idle" &&
    matchesAssignment(preview, repositoryId, destinationTeamId);
  const confirmed = verified && preview.previous_team_id === destinationTeamId;
  const client = useQueryClient();
  // A lost write can commit after the lists loaded. Do not restart ownership checks.
  useEffect(() => {
    if (confirmed && uncertain) void refreshPolicyLists(client);
  }, [client, confirmed, uncertain]);
  useEffect(() => {
    if (confirmed) onConfirmed?.();
  }, [confirmed, onConfirmed]);
  if (pending) return <Text role="status">Saving assignment for repository #{repositoryId}…</Text>;
  if (query.isPending || query.isFetching) return <Text role="status">Checking repository ownership…</Text>;
  if (confirmed) return <OwnershipReceipt title={ownershipMessage(preview)} dismiss={dismiss} />;
  return (
    <Banner
      status="warning"
      title={`Could not confirm the assignment for repository #${repositoryId}`}
      description={verified ? currentOwner(preview) : "Check who owns the repository before trying again."}
      collapsible={false}
      isDismissable
      onDismiss={dismiss}
      endContent={<Button ref={focusIfLost} label="Refresh assignment preview" onClick={() => void query.refetch()} />}
    >
      {uncertain && verified && (
        <Text wordBreak="break-word">The earlier move to {preview.destination_team_name} may still complete.</Text>
      )}
    </Banner>
  );
}

function OwnershipDocumentationConfirmation({
  repositoryId,
  destinationTeamId,
  expectedTeamId,
  missingFromSource,
  label,
  done,
  close,
  save,
  failure,
}: OwnershipAction & { close: () => void } & ReturnType<typeof useOwnershipChange>) {
  const query = useOwnershipPreview(repositoryId, destinationTeamId);
  // A different target or a return to this page creates a new observer.
  const pending = usePendingOwnershipIds().has(repositoryId);
  const stale = failure?.needsCheck;
  const uncertain = failure?.uncertain;
  // A read can overtake a queued PUT. Permit an explicit retry for this
  // attempt only, without clearing the warning or the refresh action.
  const [checkedFailure, setCheckedFailure] = useState<Error | null>(null);
  const canRetry = uncertain && checkedFailure === save.error;
  // Keep the last confirmed preview mounted during a background refresh,
  // but never show another visit's cache or a failed read as current.
  const confirmedHere = !pending && query.isSuccess && query.isFetchedAfterMount;
  const settled = confirmedHere && query.fetchStatus === "idle";
  const preview = save.isPending ? save.variables : confirmedHere ? query.data : undefined;
  const verified = matchesAssignment(preview, repositoryId, destinationTeamId);
  const ownershipChanged = verified && preview.previous_team_id !== expectedTeamId;
  // A list poll can reveal a transfer before our access changes. Recheck
  // once, and only if a local removal hasn't already updated this preview.
  const [checkedMissing, setCheckedMissing] = useState(false);
  const checkMissing = missingFromSource && !checkedMissing && settled && verified && !ownershipChanged;
  useEffect(() => {
    // A different page or a failed list read does not prove the row returned.
    if (missingFromSource === false) setCheckedMissing(false);
    if (checkMissing) {
      setCheckedMissing(true);
      void query.refetch();
    }
  }, [missingFromSource, checkMissing, query.refetch]);
  const atDestination = ownershipChanged && preview.previous_team_id === destinationTeamId;
  const refresh = usePolicyRefresh();
  const recovered = atDestination && stale && settled;
  useEffect(() => {
    if (!recovered) return;
    save.reset();
    done(ownershipMessage(preview));
    void refresh(preview);
  }, [recovered, preview, save, done, refresh]);
  const canSave = verified && !ownershipChanged && !checkMissing && (!stale || canRetry) && settled && !save.isPending;
  return (
    <Form
      onSubmit={(event) => {
        event.preventDefault();
        if (canSave) save.mutate(preview);
      }}
    >
      <VStack gap={3}>
        <Freshness query={query} interval={false} />
        {pending && !save.isPending && <Text role="status">Saving an assignment for this repository…</Text>}
        {preview && !verified && (
          <Text role="alert">Cannot verify the repository or destination team. Reload before assigning.</Text>
        )}
        {atDestination && !stale && settled && (
          <OwnershipReceipt title={ownershipMessage(preview)} />
        )}
        {ownershipChanged && !atDestination && (
          <Banner
            status="warning"
            ref={focusIfLost}
            tabIndex={-1}
            title="Repository ownership changed"
            description={currentOwner(preview)}
            collapsible={false}
          >
            {preview.previous_team_id === null ? (
              <Text>
                In Repositories, choose{" "}
                <Link to={`/teams?assign_repository=${repositoryId}`}>Assign to a team</Link>.
              </Text>
            ) : (
              <Link to={`/teams/${preview.previous_team_id}?team_id=${preview.previous_team_id}`}>
                Open team #{preview.previous_team_id}
              </Link>
            )}
          </Banner>
        )}
        {verified && !ownershipChanged && (
          <>
            <Text as="p" wordBreak="break-word">
              Move {preview.repository} and its history to {preview.destination_team_name}.
              {expectedTeamId !== null && " The current team will lose access."}
            </Text>
            <Text as="p">
              In Usage, “Current team” groups past requests under the new owner.
              “At request time” keeps the team recorded for each request.
            </Text>
            <MetadataList columns="single" label={{ position: "top" }}>
              <MetadataListItem label="Documentation reviews now">
                <EffectiveMode mode={preview.before} />
              </MetadataListItem>
              <MetadataListItem label="After assignment">
                <EffectiveMode mode={preview.after} />
              </MetadataListItem>
            </MetadataList>
            <Text as="p">
              {preview.account_policy_changed
                ? "The destination team's model and account policy will apply to new requests."
                : "The model and account policy stays the same."}
            </Text>
          </>
        )}
        {save.isError && !ownershipChanged && (
          <Banner
            status={stale ? "warning" : "error"}
            title={
              uncertain
                ? "Could not confirm the assignment"
                : stale
                  ? "Ownership or policy changed"
                  : "Could not move the repository"
            }
            description={canRetry
              ? "Ownership was unchanged at the last check. The earlier request may still complete. Refresh again or confirm to retry."
              : uncertain
                ? "The move may already have completed. Refresh the preview to check who owns the repository before trying again."
                : save.error.message}
            collapsible={false}
          >
            {!canRetry && failure?.rejectedRetry && <Text>Retry failed. {failure.rejectedRetry}</Text>}
          </Banner>
        )}
        <HStack gap={3} wrap="wrap">
          {stale && !ownershipChanged && (
            <Button
              ref={focusIfLost}
              label="Refresh assignment preview"
              tooltip="Check current ownership without sending the assignment again."
              isDisabled={query.isFetching || save.isPending}
              onClick={async () => {
                setCheckedFailure(null);
                const result = await query.refetch();
                if (!result.isSuccess || result.isFetching ||
                    !matchesAssignment(result.data, repositoryId, destinationTeamId)) return;
                if (!uncertain && result.data.previous_team_id !== destinationTeamId) save.context?.reject();
                if (result.data.previous_team_id !== expectedTeamId) return;
                if (uncertain) setCheckedFailure(save.error);
                else save.reset();
              }}
            />
          )}
          <Button
            label={label}
            type="submit"
            variant="primary"
            isDisabled={!canSave}
            isLoading={save.isPending}
          />
          <Button label="Close" isDisabled={save.isPending} onClick={close} />
        </HStack>
      </VStack>
    </Form>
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

/** Where documentation reviews stand across the deployment.
 *
 *  The setting lives in three places by design: a deployment switch, a team
 *  default, and a repository override. This screen answers which repositories
 *  run documentation reviews, and why. It changes nothing on its own and hands
 *  each repository to the editor that owns it. */
export function DocumentationOverviewPage() {
  const scope = useScope();
  /* A table puts the mode in a second column, and on a phone a second column
     is off the screen: the page would show a list of repository names and
     hide the one thing it exists to say. Narrow screens get the same fields
     stacked. */
  const isNarrow = useMediaQuery("(max-width: 768px)");
  const { params, update } = useFilters();
  const search = params.get("search") ?? "";
  const offset = Math.max(0, Number(params.get("offset")) || 0);
  const { draft, setDraft, flush } = useLiveSearch(search, (value) =>
    update({ search: value }, { replace: true }),
  );
  useEffect(() => {
    document.title = "Review Agent · Documentation reviews";
  }, []);
  const queryParams = new URLSearchParams({
    search,
    offset: String(offset),
    limit: "50",
  });
  const query = useQuery({
    queryKey: ["repositories", queryParams.toString(), "scoped", scope.key],
    queryFn: ({ signal }) =>
      read<RepositoryPage>(
        scope.path(`/api/repositories?${queryParams}`),
        signal,
      ),
  });
  const data = query.data;
  const deploymentEnabled = data?.items[0]?.documentation.deployment_enabled;
  const columns: TableColumn<RepositoryPage["items"][number]>[] = [
    {
      key: "repository",
      header: "Repository",
      width: proportional(2, { minWidth: 240 }),
      renderCell: (repo) => (
        <VStack gap={1}>
          <Text weight="medium">{repo.repository}</Text>
          <Text type="supporting">
            {repo.team_id ? (
              <Link
                to={`/teams/${repo.team_id}?team_id=${repo.team_id}&tab=documentation`}
              >
                {repo.team_name}
              </Link>
            ) : (
              "No team"
            )}
          </Text>
        </VStack>
      ),
    },
    {
      key: "mode",
      header: "Documentation reviews",
      width: proportional(1, { minWidth: 220 }),
      renderCell: (repo) => <EffectiveMode mode={repo.documentation} />,
    },
    {
      key: "actions",
      header: "Settings",
      width: pixel(150),
      renderCell: (repo) => (
        <Link
          to={`/repositories?documentation_repository=${repo.repository_id}`}
        >
          Open settings
        </Link>
      ),
    },
  ];
  return (
    <>
      <VStack gap={3}>
        <Heading level={1}>Documentation reviews</Heading>
        <Text as="p" color="secondary">
          Which repositories check that documentation matches the change, and
          where each mode comes from.
        </Text>
        <ModeHelp />
      </VStack>
      {/* The deployment switch overrides every team and repository, so it is
          settled before the list that it governs. */}
      {deploymentEnabled === false ? (
        <DeploymentPaused enabled={false} />
      ) : deploymentEnabled === true ? (
        <HStack gap={3} wrap="wrap" vAlign="center">
          <HStack gap={2} vAlign="center">
            <StatusDot
              variant="success"
              label="Enabled for this deployment"
              aria-hidden="true"
            />
            <Text>Enabled for this deployment</Text>
          </HStack>
          {scope.current.role === "owner" ? (
            <Link to="/settings">Change in Settings</Link>
          ) : null}
        </HStack>
      ) : null}
      <HStack gap={4} wrap="wrap" vAlign="end">
        <TextInput
          label="Find a repository"
          id="documentation-search"
          startIcon="search"
          hasClear
          width={280}
          placeholder="owner/repository"
          value={draft}
          onChange={(value) => setDraft(value)}
          onEnter={flush}
        />
        <Link to="/teams">Team defaults</Link>
      </HStack>
      <Freshness query={query} />
      {query.isPending && <Loading rows={6} label="Loading repositories" />}
      {data &&
        (data.items.length ? (
          isNarrow ? (
            <List hasDividers>
              {data.items.map((repo) => (
                <ListItem
                  key={repo.repository_id}
                  label={repo.repository}
                  description={
                    <VStack gap={2}>
                      <EffectiveMode mode={repo.documentation} />
                      <HStack gap={4} wrap="wrap" vAlign="center">
                        {repo.team_id ? (
                          <Link
                            to={`/teams/${repo.team_id}?team_id=${repo.team_id}&tab=documentation`}
                          >
                            {repo.team_name}
                          </Link>
                        ) : (
                          <Text type="supporting">No team</Text>
                        )}
                        <Link
                          to={`/repositories?documentation_repository=${repo.repository_id}`}
                        >
                          Open settings
                        </Link>
                      </HStack>
                    </VStack>
                  }
                />
              ))}
            </List>
          ) : (
            <Table
              aria-label="Documentation review modes"
              data={data.items}
              columns={columns}
              idKey="repository_id"
              density="balanced"
              dividers="rows"
              hasHover
              verticalAlign="top"
            />
          )
        ) : (
          <Empty
            title={search ? "No matching repositories" : "No repositories yet"}
          >
            {search
              ? `No repository matches “${search}”.`
              : "Repositories appear here once Review Agent has registered them."}
          </Empty>
        ))}
      {data && (offset > 0 || data.has_more) && (
        <HStack gap={3} wrap="wrap" vAlign="center" hAlign="between">
          <Button
            label="Previous"
            variant="secondary"
            isDisabled={offset === 0}
            onClick={() => update({ offset: String(Math.max(0, offset - 50)) })}
          />
          <Text>Page {Math.floor(offset / 50) + 1}</Text>
          <Button
            label="Next"
            variant="secondary"
            isDisabled={!data.has_more || offset >= 10000}
            onClick={() => update({ offset: String(offset + 50) })}
          />
        </HStack>
      )}
    </>
  );
}
