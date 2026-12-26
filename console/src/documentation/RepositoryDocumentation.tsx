import { Banner } from "@astryxdesign/core/Banner";
import { Button } from "@astryxdesign/core/Button";
import { Collapsible } from "@astryxdesign/core/Collapsible";
import { HStack, VStack } from "@astryxdesign/core/Layout";
import { MetadataList, MetadataListItem } from "@astryxdesign/core/MetadataList";
import { SegmentedControl, SegmentedControlItem } from "@astryxdesign/core/SegmentedControl";
import { Heading, Text } from "@astryxdesign/core/Text";
import { useMediaQuery } from "@astryxdesign/core/hooks";
import { useMutation, useQuery } from "@tanstack/react-query";
import { useState } from "react";
import documentationStarter from "../../../examples/repository-context/.review-agent/documentation.toml?raw";
import { APIError, read, write } from "../api";
import type { components } from "../api.generated";
import { ScopedLink as Link, useScope } from "../scope";
import { Copy, Form, Freshness, Saved, time } from "../ui";
import {
  type Mode,
  modeOptions,
  documentationModeLabel,
  EffectiveMode,
  ModeHelp,
  DeploymentPaused,
} from "./DocumentationMode";
import { usePolicyRefresh } from "./usePolicyRefresh";

type RepositoryPolicy = components["schemas"]["RepositoryDocumentationPolicy"];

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
