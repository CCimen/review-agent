import { Button } from "@astryxdesign/core/Button";
import { Collapsible, CollapsibleGroup } from "@astryxdesign/core/Collapsible";
import { HStack, VStack } from "@astryxdesign/core/Layout";
import { Link as AstryxLink } from "@astryxdesign/core/Link";
import { MetadataList, MetadataListItem } from "@astryxdesign/core/MetadataList";
import { Selector } from "@astryxdesign/core/Selector";
import { StatusDot } from "@astryxdesign/core/StatusDot";
import { Table, pixel, proportional, type TableColumn } from "@astryxdesign/core/Table";
import { Tab, TabList } from "@astryxdesign/core/TabList";
import { Heading, Text } from "@astryxdesign/core/Text";
import { TextInput } from "@astryxdesign/core/TextInput";
import { VisuallyHidden } from "@astryxdesign/core/VisuallyHidden";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import type { ComponentProps, InputHTMLAttributes } from "react";
import { useEffect, useRef, useState } from "react";
import { Link as RouterLink, useLocation } from "react-router-dom";
import type { Account } from "./api";
import { isTemporaryFailure, read, write } from "./api";
import type { components } from "./api.generated";
import { ScopedAnchor, ScopedLink as Link, isAdmin } from "./scope";
import { useTeamRefresh } from "./teams/useTeamRefresh";
import { ConfirmAction } from "./shared/ConfirmAction";
import { useTableLayout } from "./useTableLayout";
import { Empty, ExternalLink, Form, Freshness, Saved, time } from "./ui";

/** Leave the team workspace: a newly enabled repository has no team yet, so a
 *  team-scoped list would hide it. */
function AllTeamsAnchor({ href = "/", ...props }: ComponentProps<"a">) {
  return <RouterLink {...props} to={href} />;
}

export function RepositoryTabs({ role }: { role: Account["role"] }) {
  const { pathname } = useLocation();
  return (
    <TabList aria-label="Repository views" value={pathname} onChange={() => {}} hasDivider>
      <Tab value="/repositories" href="/repositories" as={ScopedAnchor} label="Activity" />
      {isAdmin(role) && (
        <Tab value="/access" href="/access" as={ScopedAnchor} label="Access management" />
      )}
    </TabList>
  );
}

type InstallationPage = components["schemas"]["InstallationPage"];
type Installation = components["schemas"]["Installation"];
type RepositoryAccessPage = components["schemas"]["RepositoryAccessPage"];
type RepositoryAccess = components["schemas"]["RepositoryAccessItem"];

type Connection = components["schemas"]["AppConnection"];
type LiveInstallation = components["schemas"]["LiveInstallationStatus"];
const connectionLabels = {
  not_configured: "Not connected",
  connected: "Connected",
  needs_update: "Update required",
  unavailable: "Could not verify",
} as const;

export function GitHubConnection({
  level = 2,
  access,
}: {
  level?: 2 | 3;
  access?: { refresh: () => void; refreshing: boolean };
} = {}) {
  const query = useQuery({
    queryKey: ["github-connection"],
    queryFn: ({ signal }) => read<Connection>("/api/access/connection", signal),
    refetchInterval: 60_000,
  });
  const data = query.data;
  const [detailsOpen, setDetailsOpen] = useState(false);
  const connectionProblem = query.isError || (!!data && data.status !== "connected");
  useEffect(() => {
    if (connectionProblem) setDetailsOpen(true);
  }, [connectionProblem]);
  const details = (
    <VStack gap={3}>
      <Freshness query={query} interval={60} />
      {data?.app && (
        <Text as="p">
          <strong>{data.app}</strong> · {data.owner}
        </Text>
      )}
      {data?.status === "connected" && (
        <Text as="p" color="secondary">
          GitHub verified the App credentials and permissions. Installation access and
          webhook delivery are checked separately.
        </Text>
      )}
      {data?.status === "not_configured" && (
        <Text as="p">
          Configure the App ID and private key in the admin service’s deployment
          configuration to connect GitHub.
        </Text>
      )}
      {!!data?.issues?.length && (
        <VStack as="ul" gap={3}>
          {data.issues.map((issue) => (
            <li key={issue}>{issue}</li>
          ))}
        </VStack>
      )}
      <HStack gap={4} wrap="wrap" vAlign="center">
        <Button
          label="Check connection now"
          isLoading={query.isFetching}
          tooltip={query.isFetching ? "Checking connection…" : undefined}
          onClick={() => void query.refetch()}
        />
        {data?.edit_url && (
          <ExternalLink href={data.edit_url}>Edit GitHub App</ExternalLink>
        )}
        {!access && data?.install_url && (
          <ExternalLink href={data.install_url}>Install or manage access</ExternalLink>
        )}
        {data?.app_url && <ExternalLink href={data.app_url}>App page</ExternalLink>}
      </HStack>
      {data?.edit_url && (
        <Text as="p" color="secondary">
          Editing the App requires access to its owning GitHub account. Permission changes
          may also need approval in each installation.
        </Text>
      )}
    </VStack>
  );
  return (
    <VStack gap={3} as="section">
      <HStack gap={3} wrap="wrap" vAlign="center" hAlign="between">
        <Heading level={level}>
          {access ? "Organizations and accounts" : "GitHub App"}
        </Heading>
        {data && (
          <Text>
            {access && "GitHub App · "}
            {connectionLabels[data.status]}
          </Text>
        )}
      </HStack>
      {access && (
        <>
          {data?.install_url && (
            <Text as="p">
              Install the App on GitHub, choose which repositories it can read, then return
              here and refresh access.
            </Text>
          )}
          <HStack gap={3} wrap="wrap" vAlign="center">
            {data?.install_url && (
              <Button
                variant="primary"
                size="lg"
                href={data.install_url}
                target="_blank"
                rel="noreferrer"
                label="Connect organization on GitHub"
              >
                Connect organization on GitHub
                <VisuallyHidden> (opens in a new tab)</VisuallyHidden>
              </Button>
            )}
            <Button
              label="Refresh access"
              size="lg"
              isLoading={access.refreshing}
              tooltip={
                access.refreshing ? "Refreshing installations and repositories…" : undefined
              }
              onClick={access.refresh}
            />
          </HStack>
        </>
      )}
      {access ? (
        <Collapsible
          isOpen={detailsOpen}
          onOpenChange={setDetailsOpen}
          trigger={
            <HStack minHeight={44} vAlign="center">
              GitHub App details
            </HStack>
          }
        >
          {details}
        </Collapsible>
      ) : (
        details
      )}
    </VStack>
  );
}

function InstallationPanel({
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

function AddRepository({
  configured,
  canSubmit,
  defaultProfile,
  open,
}: {
  configured: boolean;
  canSubmit: boolean;
  defaultProfile: string;
  /** Opened from the Repositories page's Add repository action. */
  open: boolean;
}) {
  const client = useQueryClient();
  const [repository, setRepository] = useState("");
  const [profile, setProfile] = useState(defaultProfile);
  const input = useRef<HTMLInputElement>(null);
  const add = useMutation({
    networkMode: "always",
    mutationFn: () =>
      write<RepositoryAccess>("/api/access/repositories/onboard", "POST", {
        repository: repository.trim(),
        profile: profile.trim(),
        reason: "Repository enabled for reviews",
      }),
    onSuccess: async () => {
      setRepository("");
      await Promise.all([
        client.invalidateQueries({ queryKey: ["access"] }),
        client.invalidateQueries({ queryKey: ["repositories"] }),
      ]);
    },
  });
  const ready =
    configured && canSubmit && !add.isPending && !!repository.trim() && !!profile.trim();
  useEffect(() => {
    const active = document.activeElement;
    if (
      add.isSuccess &&
      (active === document.body || input.current?.form?.contains(active))
    ) {
      input.current?.focus();
    }
  }, [add.isSuccess]);
  return (
    <Collapsible
      defaultIsOpen={open}
      trigger={
        <HStack minHeight={44} vAlign="center">
          Add repository
        </HStack>
      }
    >
      <VStack gap={4}>
        <Text as="p" color="secondary">
          Enable reviews without assigning a team. To do both, approve the team’s request in{" "}
          <Link to="/repository-requests">Repository requests</Link>. With selected
          repositories, add it to the installation on GitHub first.
        </Text>
        {!configured && (
          <Text as="p">Connect the GitHub App credentials before adding repositories.</Text>
        )}
        <Form
          onSubmit={(event) => {
            event.preventDefault();
            if (ready) add.mutate();
          }}
        >
          <fieldset disabled={!configured || add.isPending}>
            <VStack gap={4}>
              <TextInput
                ref={input}
                label={"Repository"}
                hasAutoFocus={open}
                isRequired={true}
                width="min(100%, 420px)"
                placeholder="owner/repository"
                value={repository}
                onChange={(value) => {
                  setRepository(value);
                  add.reset();
                }}
                {...({
                  required: true,
                  maxLength: 260,
                } satisfies InputHTMLAttributes<HTMLInputElement>)}
              />

              <TextInput
                label={"Review profile"}
                isRequired={true}
                width="min(100%, 280px)"
                value={profile}
                onChange={(value) => {
                  setProfile(value);
                  add.reset();
                }}
                {...({
                  required: true,
                  maxLength: 100,
                } satisfies InputHTMLAttributes<HTMLInputElement>)}
              />
            </VStack>
          </fieldset>
          {add.error && (
            <Text as="p" role="alert">
              {add.error.message} Check that the GitHub installation includes this
              repository and has the required permissions.
            </Text>
          )}
          {add.isSuccess && (
            <Text as="p" role="status">
              Reviews enabled for {add.data.repository}.{" "}
              <AstryxLink
                as={AllTeamsAnchor}
                href={`/repositories?${new URLSearchParams({ search: add.data.repository })}`}
              >
                Assign it to a team from Activity
              </AstryxLink>
            </Text>
          )}
          <HStack gap={3} wrap="wrap" align="center">
            <Button
              label={String(
                add.isPending ? "Verifying repository…" : "Verify and enable reviews",
              )}
              variant="primary"
              size="lg"
              tooltip={add.isPending ? "Verifying repository…" : undefined}
              type="submit"
              isDisabled={!ready}
            />
          </HStack>
        </Form>
      </VStack>
    </Collapsible>
  );
}

type RepositoryControls = {
  defaultProfile: string;
  compact: boolean;
  canConfirm: boolean;
};

function RepositoryAction({
  repository,
  defaultProfile,
  compact,
  canConfirm,
}: RepositoryControls & { repository: RepositoryAccess }) {
  const client = useQueryClient();
  const [profile, setProfile] = useState("");
  const action = useRef<HTMLDivElement>(null);
  const restoreFocus = useRef(false);
  const refresh = useTeamRefresh();
  useEffect(() => {
    if (restoreFocus.current && canConfirm) {
      restoreFocus.current = false;
      if (document.activeElement === document.body)
        action.current?.querySelector("button")?.focus();
    }
  }, [canConfirm, repository.enabled]);
  const [opened, setOpened] = useState<Pick<RepositoryAccess, "enabled" | "revision">>();
  if (!repository.enabled && repository.access !== "available") {
    return <Text color="secondary">Restore GitHub access before enabling</Text>;
  }
  if (!repository.revision) {
    return (
      <Text>
        Access version unavailable. Refresh repositories or check the server version.
      </Text>
    );
  }
  // Keep the original action and input visible if another admin saves first.
  const enabled = opened?.enabled ?? repository.enabled;
  return (
    <VStack ref={action}>
      <ConfirmAction
        onConfirmed={() => {
          restoreFocus.current = true;
          return refresh();
        }}
        key={enabled ? "disable" : "enable"}
        label={enabled ? "Disable reviews" : "Enable reviews"}
        onOpenChange={(open) => {
          setOpened(
            open
              ? { enabled: repository.enabled, revision: repository.revision }
              : undefined,
          );
          setProfile(open ? (repository.profile ?? defaultProfile) : "");
        }}
        canConfirm={canConfirm && !!opened}
        conflict={
          opened && opened.revision !== repository.revision
            ? "Repository access changed."
            : undefined
        }
        onError={(error) => {
          // Disabling has no draft. When enabling, keep the draft to compare
          // with the profile another admin may have saved after a timeout.
          if (enabled && isTemporaryFailure(error)) setOpened(undefined);
          void client.invalidateQueries({ queryKey: ["access", "repositories"] });
        }}
        recovery="Use Refresh repositories to check the saved status and profile. Close to see available actions."
        path={`/api/access/repositories/${repository.repository_id}/${enabled ? "disable" : "enable"}`}
        body={{
          expected_revision: opened?.revision,
          ...(!enabled && { profile: profile.trim() }),
        }}
        description={
          enabled
            ? "Disabling stops new review requests and blocks automatic activation. Review history is retained. To revoke GitHub access too, remove the repository in the GitHub App installation settings."
            : "Enabling admits new review requests using the selected profile."
        }
        variant="ghost"
        size={compact ? "lg" : "sm"}
      >
        {!enabled && (
          <TextInput
            label="Profile draft"
            isRequired
            value={profile}
            onChange={setProfile}
            {...({
              required: true,
              maxLength: 100,
            } satisfies InputHTMLAttributes<HTMLInputElement>)}
          />
        )}
      </ConfirmAction>
    </VStack>
  );
}

function repositoryColumns(controls: RepositoryControls): TableColumn<RepositoryAccess>[] {
  const { compact } = controls;
  const identity = (repository: RepositoryAccess) => (
    <VStack gap={1}>
      <Text weight="bold" wordBreak="break-word">
        {repository.repository}
      </Text>
      <Text color="secondary" type="supporting">
        ID {repository.repository_id}
      </Text>
    </VStack>
  );
  const reviews = (repository: RepositoryAccess) => {
    // A repository never enabled can still activate on its first review.
    const state = repository.enabled
      ? "Enabled"
      : repository.automatic_activation_blocked
        ? "Disabled"
        : "Not enabled";
    return (
      <VStack gap={1}>
        <HStack gap={2} vAlign="center">
          <StatusDot
            aria-hidden="true"
            variant={repository.enabled ? "success" : "neutral"}
            label={state}
          />
          <Text>{compact ? `Reviews ${state.toLowerCase()}` : state}</Text>
        </HStack>
        {repository.automatic_activation_blocked && (
          <Text color="secondary" type="supporting">
            Automatic activation blocked
          </Text>
        )}
      </VStack>
    );
  };
  // Keep the action in the same keyed cell across panel and text size changes.
  const action: TableColumn<RepositoryAccess> = {
    key: "action",
    header: compact ? "Repository" : "Action",
    width: compact ? proportional(1) : proportional(2, { minWidth: 300 }),
    renderCell: (repository) => (
      <VStack gap={2}>
        {compact && (
          <>
            {identity(repository)}
            <Text type="supporting" wordBreak="break-word">
              GitHub access {repository.access.replaceAll("_", " ")} · Profile{" "}
              {repository.profile ?? "—"}
            </Text>
            {reviews(repository)}
          </>
        )}
        <RepositoryAction
          key={`${repository.repository_id}:${repository.access}:${!!repository.revision}`}
          repository={repository}
          {...controls}
        />
      </VStack>
    ),
  };
  if (compact) return [action];
  return [
    {
      key: "repository",
      header: "Repository",
      width: proportional(2, { minWidth: 240 }),
      renderCell: identity,
    },
    {
      key: "access",
      header: "Provider access",
      width: pixel(140),
      renderCell: (repository) => <Text>{repository.access.replaceAll("_", " ")}</Text>,
    },
    {
      key: "reviews",
      header: "Reviews",
      width: pixel(200),
      renderCell: reviews,
    },
    {
      key: "profile",
      header: "Profile",
      width: pixel(170),
      renderCell: (repository) => <Text>{repository.profile ?? "—"}</Text>,
    },
    action,
  ];
}

export function Access() {
  const { search } = useLocation();
  const { compact, ref } = useTableLayout(1050);
  const openAdd = new URLSearchParams(search).get("add") === "1";
  const [installationCursors, setInstallationCursors] = useState([0]);
  const [repositoryCursors, setRepositoryCursors] = useState([0]);
  const installationCursor = installationCursors.at(-1) ?? 0;
  const repositoryCursor = repositoryCursors.at(-1) ?? 0;
  const installations = useQuery({
    queryKey: ["access", "installations", installationCursor],
    refetchInterval: false,
    refetchOnWindowFocus: false,
    queryFn: ({ signal }) =>
      read<InstallationPage>(
        `/api/access/installations?limit=50&after_id=${installationCursor}`,
        AbortSignal.any([signal, AbortSignal.timeout(15_000)]),
      ),
  });
  const repositories = useQuery({
    queryKey: ["access", "repositories", repositoryCursor],
    refetchInterval: false,
    refetchOnWindowFocus: false,
    queryFn: ({ signal }) =>
      read<RepositoryAccessPage>(
        `/api/access/repositories?limit=50&after_id=${repositoryCursor}`,
        AbortSignal.any([signal, AbortSignal.timeout(15_000)]),
      ),
  });
  useEffect(() => {
    document.title = "Review Agent · Repositories & access";
  }, []);

  const capability = installations.data?.capability ?? repositories.data?.capability;
  const failed = installations.error ?? repositories.error;
  const refreshing = installations.isFetching || repositories.isFetching;
  // An unrelated list outage must not prevent stopping reviews.
  const installationsCurrent =
    installations.isSuccess && installations.fetchStatus === "idle";
  const repositoriesCurrent = repositories.isSuccess && repositories.fetchStatus === "idle";
  const current = installationsCurrent && repositoriesCurrent;
  const refresh = () => {
    void installations.refetch();
    void repositories.refetch();
  };
  return (
    <>
      <VStack gap={3}>
        <Heading level={1}>Repositories &amp; access</Heading>
        <Text as="p">
          GitHub controls which repositories the App can read. Review Agent controls which
          ones accept reviews.
        </Text>
      </VStack>
      <RepositoryTabs role="admin" />
      <GitHubConnection access={{ refresh, refreshing }} />
      {capability && (
        <AddRepository
          configured={capability.configured}
          canSubmit={current}
          defaultProfile={capability.default_profile}
          open={openAdd}
        />
      )}
      {capability && !capability.configured && (
        <Text as="p" role="status">
          {capability.detail}
        </Text>
      )}
      {(installations.isPending || repositories.isPending) && (
        <Text as="p" role="status">
          Loading repository access…
        </Text>
      )}
      {failed && (
        <VStack gap={3} role="alert">
          <Text as="p">
            {installations.isError && repositories.isError
              ? "Could not load installations or repositories."
              : installations.isError
                ? "Could not load installations."
                : "Could not load repositories."}{" "}
            Previously loaded data may be out of date. Refresh access to try again.
          </Text>
          <Button
            label="Retry"
            variant="primary"
            type="button"
            isLoading={refreshing}
            onClick={refresh}
          />
        </VStack>
      )}
      {installations.data && (
        <VStack gap={4} as="section">
          <HStack gap={3} wrap="wrap" vAlign="center" hAlign="between">
            <Heading level={2}>Installations</Heading>
            <HStack gap={4} wrap="wrap" vAlign="center">
              <Text>{installations.data.items.length} shown</Text>
              {installations.data.items.length > 1 && (
                <AstryxLink href="#repository-access" isStandalone>
                  Skip to repositories
                </AstryxLink>
              )}
            </HStack>
          </HStack>
          {installations.data.items.length ? (
            <VStack gap={6}>
              {installations.data.items.map((installation) => (
                <InstallationPanel
                  key={installation.installation_id}
                  installation={installation}
                  configured={installations.data.capability.configured}
                  canSavePolicy={installationsCurrent}
                  canSync={current}
                />
              ))}
            </VStack>
          ) : (
            <Empty title="No installations">
              No installation received yet. If you just installed the App, wait for GitHub
              to deliver the event and refresh access again.
            </Empty>
          )}
          {(installationCursors.length > 1 ||
            installations.data.next_after_id !== null) && (
            <HStack gap={3} wrap="wrap" vAlign="center" hAlign="between">
              <Button
                label={"Previous installations"}
                variant="secondary"
                type="button"
                isDisabled={installationCursors.length === 1}
                onClick={() => setInstallationCursors((current) => current.slice(0, -1))}
              />
              <Button
                label={"Next installations"}
                variant="secondary"
                type="button"
                isDisabled={installations.data.next_after_id === null}
                onClick={() => {
                  const next = installations.data?.next_after_id;
                  if (next !== null && next !== undefined)
                    setInstallationCursors((current) => [...current, next]);
                }}
              />
            </HStack>
          )}
        </VStack>
      )}
      {repositories.data && (
        <VStack gap={4} as="section" id="repository-access" tabIndex={-1}>
          <HStack gap={3} wrap="wrap" vAlign="center" hAlign="between">
            <Heading level={2}>Repositories</Heading>
            <HStack gap={3} wrap="wrap" vAlign="center">
              <Text>{repositories.data.items.length} shown</Text>
              <Button
                label="Refresh repositories"
                variant="secondary"
                size={compact ? "lg" : "md"}
                type="button"
                isDisabled={repositories.isFetching}
                onClick={() => void repositories.refetch()}
              />
            </HStack>
          </HStack>
          {repositories.data.items.length ? (
            <VStack gap={4} ref={ref}>
              <Table
                aria-label="Repository access"
                data={repositories.data.items}
                columns={repositoryColumns({
                  defaultProfile: repositories.data.capability.default_profile,
                  compact,
                  canConfirm: repositoriesCurrent,
                })}
                idKey="repository_id"
                density="balanced"
                dividers="rows"
                verticalAlign="top"
              />
            </VStack>
          ) : (
            <Empty title="No repositories">
              Add a repository by name, or sync an installation that uses selected
              repositories. Reviews must be enabled separately after sync.
            </Empty>
          )}
          {(repositoryCursors.length > 1 || repositories.data.next_after_id !== null) && (
            <HStack gap={3} wrap="wrap" vAlign="center" hAlign="between">
              <Button
                label={"Previous repositories"}
                variant="secondary"
                type="button"
                isDisabled={repositoryCursors.length === 1}
                onClick={() => setRepositoryCursors((current) => current.slice(0, -1))}
              />
              <Button
                label={"Next repositories"}
                variant="secondary"
                type="button"
                isDisabled={repositories.data.next_after_id === null}
                onClick={() => {
                  const next = repositories.data?.next_after_id;
                  if (next !== null && next !== undefined)
                    setRepositoryCursors((current) => [...current, next]);
                }}
              />
            </HStack>
          )}
        </VStack>
      )}
    </>
  );
}
