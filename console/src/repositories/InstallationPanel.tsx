import { Button } from "@astryxdesign/core/Button";
import { Collapsible, CollapsibleGroup } from "@astryxdesign/core/Collapsible";
import { HStack, VStack } from "@astryxdesign/core/Layout";
import { MetadataList, MetadataListItem } from "@astryxdesign/core/MetadataList";
import { Selector } from "@astryxdesign/core/Selector";
import { Heading, Text } from "@astryxdesign/core/Text";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { read, write } from "../api";
import type { components } from "../api.generated";
import { ExternalLink, Form, Freshness, Saved, time } from "../ui";

type InstallationPage = components["schemas"]["InstallationPage"];
type Installation = components["schemas"]["Installation"];
type LiveInstallation = components["schemas"]["LiveInstallationStatus"];

export function InstallationPanel({
  installation,
  configured,
  canSavePolicy,
  canSync,
}: {
  installation: Installation;
  configured: boolean;
  canSavePolicy: boolean;
  canSync: boolean;
}) {
  const client = useQueryClient();
  type Policy = Installation["repository_activation"];
  const [draft, setDraft] = useState<{ saved: Policy; value: Policy }>();
  const policy = draft?.value ?? installation.repository_activation;
  const changed = draft && draft.saved !== installation.repository_activation;
  const [checkEnabled, setCheckEnabled] = useState(false);
  const check = useQuery({
    queryKey: ["access", "installation-status", installation.installation_id],
    queryFn: ({ signal }) =>
      read<LiveInstallation>(
        `/api/access/installations/${installation.installation_id}/status`,
        signal,
      ),
    // Refresh access reads local inventory. Only this button contacts GitHub.
    enabled: false,
  });
  const change = useMutation({
    networkMode: "always",
    mutationFn: async (action: "approve" | "sync") => {
      const path = `/api/access/installations/${installation.installation_id}`;
      if (action === "sync") {
        const sync = await write<components["schemas"]["Reconciliation"]>(
          `${path}/sync`,
          "POST",
          { reason: "Repository inventory synchronized" },
        );
        return { installation: sync.installation, sync };
      }
      const saved = await write<Installation>(`${path}/approve`, "POST", {
        policy,
        reason: "Installation activation policy updated",
      });
      return { installation: saved, sync: null };
    },
    onSuccess: async ({ installation: saved, sync }) => {
      // Render the confirmed write before either inventory refresh can fail or lag.
      if (!sync) setDraft(undefined);
      client.setQueriesData<InstallationPage>(
        { queryKey: ["access", "installations"] },
        (page) => {
          const previous = page?.items.find(
            (item) => item.installation_id === saved.installation_id,
          );
          if (
            !page ||
            !previous ||
            Date.parse(previous.updated_at) > Date.parse(saved.updated_at)
          )
            return undefined;
          return {
            ...page,
            items: page.items.map((item) => (item === previous ? saved : item)),
          };
        },
      );
      await Promise.all([
        client.invalidateQueries({ queryKey: ["access"] }),
        client.invalidateQueries({ queryKey: ["repositories"] }),
      ]);
    },
  });
  const pending = change.isPending;
  const sync = change.data?.sync;
  const readOnly = pending || !configured || installation.status === "deleted";
  const policyDisabled = readOnly || !canSavePolicy;
  const live =
    checkEnabled &&
    check.isSuccess &&
    !check.isFetching &&
    Date.parse(check.data.checked_at) >= Date.parse(installation.updated_at)
      ? check.data
      : undefined;
  const selection = live?.repository_selection ?? installation.repository_selection;
  return (
    <VStack gap={3} as="article">
      <HStack gap={2} wrap="wrap" vAlign="center" hAlign="between">
        <Heading level={3}>{installation.account}</Heading>
        <Text>
          Installation {installation.installation_id} · {installation.status}
        </Text>
      </HStack>
      <MetadataList orientation="horizontal" label={{ position: "top" }}>
        <MetadataListItem
          label={live ? "GitHub access (live check)" : "Last recorded GitHub access"}
        >
          {selection === "all" ? "All repositories" : "Selected repositories"}
        </MetadataListItem>
        <MetadataListItem label="Saved review policy">
          {installation.repository_activation === "automatic"
            ? "Automatic on first authorized request"
            : "Only explicitly enabled repositories"}
        </MetadataListItem>
      </MetadataList>
      <CollapsibleGroup type="multiple" density="balanced" hasDividers>
        <Collapsible value="status" trigger="Installation details and live status">
          <VStack gap={3}>
            <Text as="p">
              Recorded {time(installation.updated_at)} · Contents{" "}
              {installation.contents_permission}, issues {installation.issues_permission},
              pull requests {installation.pull_requests_permission}, checks{" "}
              {installation.checks_permission}.
            </Text>
            <Button
              label={String(
                check.isFetching ? "Checking GitHub…" : "Check live GitHub status",
              )}
              variant="secondary"
              type="button"
              isDisabled={!configured}
              isLoading={check.isFetching}
              tooltip={check.isFetching ? "Checking GitHub…" : undefined}
              onClick={() => {
                setCheckEnabled(true);
                void check.refetch();
              }}
            />
            {checkEnabled && <Freshness query={check} quiet />}
            {checkEnabled && check.isSuccess && !check.isFetching && !live && (
              <Text as="p">
                The installation changed since the last check. Check GitHub again.
              </Text>
            )}
            {live && (
              <>
                <Text as="p">
                  GitHub reports <strong>{live.status}</strong> ·{" "}
                  {live.repository_selection === "all"
                    ? "All repositories"
                    : "Selected repositories"}
                  . Checked {time(live.checked_at)}.
                </Text>
                {!!live.issues.length && (
                  <VStack gap={3}>
                    <strong>Installation permissions need an update</strong>
                    <VStack as="ul" gap={3}>
                      {live.issues.map((issue) => (
                        <li key={issue}>{issue}</li>
                      ))}
                    </VStack>
                  </VStack>
                )}
                {live.settings_url && (
                  <ExternalLink href={live.settings_url}>
                    Edit installation on GitHub
                  </ExternalLink>
                )}
                {(live.status !== installation.status ||
                  live.repository_selection !== installation.repository_selection) && (
                  <Text as="p" color="secondary">
                    The recorded installation differs from GitHub. Review the policy before
                    saving it to update the recorded state.
                  </Text>
                )}
              </>
            )}
          </VStack>
        </Collapsible>
        <Collapsible value="policy" trigger="Change activation policy">
          <Form
            onSubmit={(event) => {
              event.preventDefault();
              if (!policyDisabled) change.mutate("approve");
            }}
          >
            <Text as="p" color="secondary">
              Automatic activation starts with the first authorized /review. Manually
              disabled repositories stay blocked. Switching to explicit activation turns off
              reviews for automatically enabled repositories.
            </Text>
            <Selector
              label="Repositories accepted by Review Agent"
              options={[
                { value: "explicit", label: "Only explicitly enabled repositories" },
                { value: "automatic", label: "All accessible repositories" },
              ]}
              value={policy}
              onChange={(value) => {
                setDraft({
                  saved: installation.repository_activation,
                  value: value === "automatic" ? "automatic" : "explicit",
                });
                change.reset();
              }}
              isDisabled={readOnly}
            />
            {changed && (
              <Text as="p" role="status">
                The saved policy changed while you were editing. Check the saved policy
                above before applying your selection.
              </Text>
            )}
            <HStack>
              <Button
                label="Save activation policy"
                variant="primary"
                size="lg"
                isLoading={pending && change.variables === "approve"}
                isDisabled={policyDisabled}
                tooltip={pending ? "Updating access…" : undefined}
                type="submit"
              />
            </HStack>
            {change.variables === "approve" &&
              change.data?.installation.repository_activation ===
                installation.repository_activation && (
                <Saved>Activation policy saved.</Saved>
              )}
            {change.variables === "approve" && change.error && (
              <Text as="p" role="alert">
                {change.error.message}
              </Text>
            )}
          </Form>
        </Collapsible>
      </CollapsibleGroup>
      {installation.status === "deleted" ? (
        <Text as="p">This installation was removed. Install the App again on GitHub.</Text>
      ) : selection === "selected" ? (
        <VStack gap={2}>
          <Text as="p" color="secondary">
            Sync updates the list without enabling reviews. Repositories no longer selected
            on GitHub lose access.
          </Text>
          <HStack>
            <Button
              label="Sync repositories"
              size="lg"
              isLoading={pending && change.variables === "sync"}
              isDisabled={readOnly || !canSync || check.isFetching}
              tooltip={pending ? "Updating access…" : undefined}
              onClick={() => change.mutate("sync")}
            />
          </HStack>
          {sync && (
            <Saved>{`Synced ${sync.repositories_seen} · ${sync.repositories_enabled} enabled · ${sync.repositories_removed} removed`}</Saved>
          )}
          {change.variables === "sync" && change.error && (
            <Text as="p" role="alert">
              {change.error.message}
            </Text>
          )}
        </VStack>
      ) : (
        <Text as="p" color="secondary">
          The App does not import the whole account. Use Add repository to enable one by
          name.{" "}
          {installation.repository_activation === "automatic" &&
            "An authorized /review also enables it unless manually disabled."}
        </Text>
      )}
    </VStack>
  );
}
