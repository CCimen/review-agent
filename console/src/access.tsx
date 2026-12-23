import { Banner } from "@astryxdesign/core/Banner";
import { Button } from "@astryxdesign/core/Button";
import { Collapsible } from "@astryxdesign/core/Collapsible";
import { HStack, VStack } from "@astryxdesign/core/Layout";
import { Link as AstryxLink } from "@astryxdesign/core/Link";
import { Selector } from "@astryxdesign/core/Selector";
import { StatusDot } from "@astryxdesign/core/StatusDot";
import {
  Table,
  pixel,
  proportional,
  type TableColumn,
} from "@astryxdesign/core/Table";
import { Tab, TabList } from "@astryxdesign/core/TabList";
import { Heading, Text } from "@astryxdesign/core/Text";
import { TextInput } from "@astryxdesign/core/TextInput";
import { VisuallyHidden } from "@astryxdesign/core/VisuallyHidden";
import {
  useMutation,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import type { ComponentProps, InputHTMLAttributes } from "react";
import { useEffect, useState } from "react";
import { Link as RouterLink, useLocation } from "react-router-dom";
import type { Account } from "./api";
import { isTemporaryFailure, read, write } from "./api";
import type { components } from "./api.generated";
import { ScopedAnchor, ScopedLink as Link, isAdmin } from "./scope";
import { ConfirmAction } from "./teams";
import { useTableLayout } from "./useTableLayout";
import { Empty, Form, Freshness, time } from "./ui";

/** Leave the team workspace: a newly enabled repository has no team yet, so a
 *  team-scoped list would hide it. */
function AllTeamsAnchor({ href = "/", ...props }: ComponentProps<"a">) {
  return <RouterLink {...props} to={href} />;
}

export function RepositoryTabs({ role }: { role: Account["role"] }) {
  const { pathname } = useLocation();
  return (
    <TabList
      aria-label="Repository views"
      value={pathname}
      onChange={() => {}}
      hasDivider
    >
      <Tab
        value="/repositories"
        href="/repositories"
        as={ScopedAnchor}
        label="Activity"
      />
      {isAdmin(role) && (
        <Tab
          value="/access"
          href="/access"
          as={ScopedAnchor}
          label="Access management"
        />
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

export function GitHubConnection({ level = 2 }: { level?: 2 | 3 } = {}) {
  const query = useQuery({
    queryKey: ["github-connection"],
    queryFn: ({ signal }) =>
      read<Connection>("/api/access/connection", signal),
    refetchInterval: 60_000,
  });
  const data = query.data;
  return (
    <VStack gap={4} as="section">
      <HStack gap={3} wrap="wrap" vAlign="center" hAlign="between">
        <Heading level={level}>GitHub App</Heading>
        {data && <Text>{connectionLabels[data.status]}</Text>}
      </HStack>
      <VStack gap={4}>
        <Freshness query={query} interval={60} />
        {data?.app && (
          <Text as="p">
            <strong>{data.app}</strong> · {data.owner}
          </Text>
        )}
        {data?.status === "connected" && (
          <Text as="p" color="secondary">
            GitHub API authentication and required App permissions verified.
            Installation access and webhook delivery are checked separately.
          </Text>
        )}
        {data?.status === "not_configured" && (
          <Text as="p">
            Configure the App ID and private key in the admin service’s
            deployment configuration to connect GitHub.
          </Text>
        )}
        {!!data?.issues?.length && (
          <VStack as="ul" gap={3}>
            {data.issues.map((issue) => (
              <li key={issue}>{issue}</li>
            ))}
          </VStack>
        )}
        <HStack gap={3} wrap="wrap" vAlign="center">
          <Button
            label={"Check connection now"}
            variant="secondary"
            type="button"
            isDisabled={query.isFetching}
            onClick={() => void query.refetch()}
          />
          {data?.edit_url && (
            <AstryxLink
              href={data.edit_url}
              target="_blank"
              rel="noreferrer"
            >
              Edit GitHub App
              <VisuallyHidden> (opens in a new tab)</VisuallyHidden>
            </AstryxLink>
          )}
          {data?.install_url && (
            <AstryxLink
              href={data.install_url}
              target="_blank"
              rel="noreferrer"
            >
              Install or manage access
              <VisuallyHidden> (opens in a new tab)</VisuallyHidden>
            </AstryxLink>
          )}
          {data?.app_url && (
            <AstryxLink
              href={data.app_url}
              target="_blank"
              rel="noreferrer"
            >
              App page<VisuallyHidden> (opens in a new tab)</VisuallyHidden>
            </AstryxLink>
          )}
        </HStack>
        {data?.edit_url && (
          <Text as="p" color="secondary">
            Editing the App requires access to its owning GitHub account.
            Permission changes may also need approval in each installation.
          </Text>
        )}
      </VStack>
    </VStack>
  );
}

function InstallationPanel({
  installation,
  configured,
}: {
  installation: Installation;
  configured: boolean;
}) {
  const client = useQueryClient();
  const [policy, setPolicy] = useState<"explicit" | "automatic">(
    installation.repository_activation,
  );
  const [checkEnabled, setCheckEnabled] = useState(false);
  const check = useQuery({
    queryKey: [
      "access",
      "installation-status",
      installation.installation_id,
    ],
    queryFn: ({ signal }) =>
      read<LiveInstallation>(
        `/api/access/installations/${installation.installation_id}/status`,
        signal,
      ),
    enabled: checkEnabled && configured,
    refetchInterval: false,
    refetchOnWindowFocus: false,
  });
  const approve = useMutation({
    mutationFn: () =>
      write<Installation>(
        `/api/access/installations/${installation.installation_id}/approve`,
        "POST",
        { policy, reason: "Installation activation policy updated" },
      ),
    onSuccess: async () => {
      await client.invalidateQueries({ queryKey: ["access"] });
    },
  });
  const sync = useMutation({
    mutationFn: () =>
      write(
        `/api/access/installations/${installation.installation_id}/sync`,
        "POST",
        { reason: "Repository inventory synchronized" },
      ),
    onSuccess: async () => {
      await client.invalidateQueries({ queryKey: ["access"] });
    },
  });
  const pending = approve.isPending || sync.isPending;
  const error = approve.error ?? sync.error;

  return (
    <VStack gap={4} as="article">
      <HStack gap={3} wrap="wrap" vAlign="center" hAlign="between">
        <VStack gap={3}>
          <Heading level={2}>{installation.account}</Heading>
          <Text>Installation {installation.installation_id}</Text>
        </VStack>
        <Text>{installation.status}</Text>
      </HStack>
      <VStack gap={4}>
        <VStack as="dl" gap={2}>
          <HStack gap={3} wrap="wrap" vAlign="center" hAlign="between">
            <dt>
              <Text color="secondary">GitHub grants access to</Text>
            </dt>
            <dd>
              {installation.repository_selection === "all"
                ? "All repositories"
                : "Selected repositories"}
            </dd>
          </HStack>
          <HStack gap={3} wrap="wrap" vAlign="center" hAlign="between">
            <dt>
              <Text color="secondary">Review Agent accepts</Text>
            </dt>
            <dd>
              {installation.repository_activation === "automatic"
                ? "All accessible repositories, except manually disabled ones"
                : "Only explicitly enabled repositories"}
            </dd>
          </HStack>
          <HStack gap={3} wrap="wrap" vAlign="center" hAlign="between">
            <dt>
              <Text color="secondary">Permissions</Text>
            </dt>
            <dd>
              contents {installation.contents_permission}, issues{" "}
              {installation.issues_permission}, pull requests{" "}
              {installation.pull_requests_permission}, checks{" "}
              {installation.checks_permission}
            </dd>
          </HStack>
          <HStack gap={3} wrap="wrap" vAlign="center" hAlign="between">
            <dt>
              <Text color="secondary">Stored state updated</Text>
            </dt>
            <dd>{time(installation.updated_at)}</dd>
          </HStack>
        </VStack>
        <VStack gap={3}>
          <Button
            label={String(
              check.isFetching
                ? "Checking GitHub…"
                : "Check live GitHub status",
            )}
            variant="secondary"
            type="button"
            isDisabled={!configured || check.isFetching}
            onClick={() => {
              if (checkEnabled) void check.refetch();
              else setCheckEnabled(true);
            }}
          />
          {checkEnabled && <Freshness query={check} quiet />}
          {check.data && (
            <>
              <Text as="p">
                GitHub reports <strong>{check.data.status}</strong> ·{" "}
                {check.data.repository_selection === "all"
                  ? "All repositories"
                  : "Selected repositories"}
                . Checked {time(check.data.checked_at)}.
              </Text>
              {!!check.data.issues.length && (
                <VStack gap={3}>
                  <strong>Installation permissions need an update</strong>
                  <VStack as="ul" gap={3}>
                    {check.data.issues.map((issue) => (
                      <li key={issue}>{issue}</li>
                    ))}
                  </VStack>
                </VStack>
              )}
              {check.data.settings_url && (
                <AstryxLink
                  href={check.data.settings_url}
                  target="_blank"
                  rel="noreferrer"
                >
                  Edit installation on GitHub
                  <VisuallyHidden> (opens in a new tab)</VisuallyHidden>
                </AstryxLink>
              )}
              {(check.data.status !== installation.status ||
                check.data.repository_selection !==
                  installation.repository_selection) && (
                <Text as="p" color="secondary">
                  Stored access differs from GitHub. Save the activation
                  policy below to refresh the installation state.
                </Text>
              )}
            </>
          )}
        </VStack>
        <Collapsible
          defaultIsOpen={false}
          trigger={
            <HStack gap={3} wrap="wrap" vAlign="center">
              Change Review Agent access
            </HStack>
          }
        >
          <VStack gap={4}>
            <Text as="p" color="secondary">
              Allow all accessible repositories to activate on their first
              review request, or require an administrator to enable each
              one. Switching to explicit enablement disables repositories
              activated automatically; manually enabled repositories remain
              enabled.
            </Text>
            <Form
              onSubmit={(event) => {
                event.preventDefault();
                approve.mutate();
              }}
            >
              <Selector
                label={"Repositories accepted by Review Agent"}
                options={[
                  {
                    value: "explicit",
                    label: "Only explicitly enabled repositories",
                  },
                  {
                    value: "automatic",
                    label: "All accessible repositories",
                  },
                ]}
                value={policy}
                onChange={(value) =>
                  setPolicy(
                    value === "automatic" ? "automatic" : "explicit",
                  )
                }
                isDisabled={pending || !configured}
              />

              {error && (
                <Text as="p" role="alert">
                  {error.message}
                </Text>
              )}
              <HStack gap={3} wrap="wrap" vAlign="center" hAlign="between">
                <Button
                  label={String(
                    approve.isPending
                      ? "Saving…"
                      : "Save activation policy",
                  )}
                  variant="primary"
                  isDisabled={pending || !configured}
                  type="submit"
                />
                <Button
                  label={String(
                    sync.isPending ? "Syncing…" : "Sync repositories",
                  )}
                  variant="secondary"
                  isDisabled={
                    pending ||
                    !configured ||
                    installation.repository_selection !== "selected"
                  }
                  type="button"
                  onClick={() => sync.mutate()}
                />
              </HStack>
              {installation.repository_selection === "all" && (
                <Text as="p" color="secondary">
                  All-repository installations discover repositories on the
                  first review request. Use Add repository below to enable a
                  specific repository now.
                </Text>
              )}
              {(approve.isSuccess || sync.isSuccess) && (
                <Text as="p" role="status">
                  {approve.isSuccess
                    ? "Activation policy saved."
                    : "Repository inventory refreshed."}
                </Text>
              )}
            </Form>
          </VStack>
        </Collapsible>
      </VStack>
    </VStack>
  );
}

function AddRepository({
  configured,
  defaultProfile,
  open,
}: {
  configured: boolean;
  defaultProfile: string;
  /** Opened from the Repositories page's Add repository action. */
  open: boolean;
}) {
  const client = useQueryClient();
  const [repository, setRepository] = useState("");
  const [profile, setProfile] = useState(defaultProfile);
  const add = useMutation({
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
  return (
    <Collapsible
      defaultIsOpen={open}
      trigger={
        <HStack gap={3} wrap="wrap" vAlign="center">
          Add repository
        </HStack>
      }
    >
      <VStack gap={4}>
        <VStack gap={4}>
          <Text as="p" color="secondary">
            Enables reviews for one repository the GitHub App can access, without
            assigning a team. To do both in one step, approve the team&rsquo;s
            request in <Link to="/repository-requests">Repository requests</Link>.
            With selected repositories, add it to the installation on GitHub
            first.
          </Text>
          {!configured && (
            <Text as="p">
              Connect the GitHub App credentials before adding repositories.
            </Text>
          )}
          <Form
            onSubmit={(event) => {
              event.preventDefault();
              add.mutate();
            }}
          >
            <fieldset disabled={!configured || add.isPending}>
              <VStack gap={4}>
                <TextInput
                  label={"Repository"}
                  hasAutoFocus={open}
                  isRequired={true}
                  width="min(100%, 420px)"
                  placeholder="owner/repository"
                  value={repository}
                  onChange={(value) => setRepository(value)}
                  {...({
                    required: true,
                    maxLength: 260,
                  } satisfies InputHTMLAttributes<HTMLInputElement>)}
                />

                <TextInput
                  label={"Review profile"}
                  isRequired={true}
                  width={280}
                  value={profile}
                  onChange={(value) => setProfile(value)}
                  {...({
                    required: true,
                    maxLength: 100,
                  } satisfies InputHTMLAttributes<HTMLInputElement>)}
                />
              </VStack>
            </fieldset>
            {add.error && (
              <Text as="p" role="alert">
                {add.error.message} Check that the GitHub installation
                includes this repository and has the required permissions.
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
                  add.isPending
                    ? "Verifying repository…"
                    : "Verify and enable reviews",
                )}
                variant="primary"
                type="submit"
                isDisabled={
                  !configured ||
                  add.isPending ||
                  !repository.trim() ||
                  !profile.trim()
                }
              />
            </HStack>
          </Form>
        </VStack>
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
  const [opened, setOpened] = useState<Pick<RepositoryAccess, "enabled" | "revision">>();
  if (!repository.enabled && repository.access !== "available") {
    return (
      <Text color="secondary">Restore GitHub access before enabling</Text>
    );
  }
  if (!repository.revision) {
    return (
      <Text>Access version unavailable. Refresh repositories or check the server version.</Text>
    );
  }
  // Keep the original action and input visible if another admin saves first.
  const enabled = opened?.enabled ?? repository.enabled;
  return (
    <ConfirmAction
      key={enabled ? "disable" : "enable"}
      label={enabled ? "Disable reviews" : "Enable reviews"}
      onOpenChange={(open) => {
        setOpened(open ? { enabled: repository.enabled, revision: repository.revision } : undefined);
        setProfile(open ? (repository.profile ?? defaultProfile) : "");
      }}
      canConfirm={canConfirm && !!opened}
      conflict={opened && opened.revision !== repository.revision ? "Repository access changed." : undefined}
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
      renderCell: (repository) => (
        <Text>{repository.access.replaceAll("_", " ")}</Text>
      ),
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
        signal,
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

  const capability =
    installations.data?.capability ?? repositories.data?.capability;
  const failed = installations.error ?? repositories.error;
  return (
    <>
      <HStack gap={3} wrap="wrap" vAlign="center" hAlign="between">
        <VStack gap={3}>
          <Heading level={1}>Repositories &amp; access</Heading>
          <Text as="p">
            Approve GitHub App installations and control review access for
            each repository.
          </Text>
        </VStack>
      </HStack>
      <RepositoryTabs role="admin" />
      <Banner
        status="info"
        title="How repository access works"
        description="GitHub controls which repositories the App can read. Review Agent controls which of those accept reviews."
      >
        <VStack gap={3}>
          <Text as="p">
            <strong>Selected repositories:</strong> a repository added to the
            installation on GitHub appears below as Not enabled.{" "}
            <strong>All repositories:</strong> Review Agent does not import the
            whole organization. Add a repository here, or, with automatic
            activation, the first authorized <code>/review</code> verifies and
            enables it.
          </Text>
          <Text as="p">
            <strong>Automatic activation:</strong> the first{" "}
            <code>/review</code> from someone with write or admin access enables
            the repository, unless reviews were disabled here.{" "}
            <strong>Explicit activation:</strong> an owner or admin enables each
            repository first.
          </Text>
          <Text as="p">
            Enabling a repository does not assign a team. Team maintainers
            request repositories from their team page; approving a request
            assigns the team and enables reviews in one step.
          </Text>
        </VStack>
      </Banner>
      {capability && (
        <AddRepository
          configured={capability.configured}
          defaultProfile={capability.default_profile}
          open={openAdd}
        />
      )}
      <GitHubConnection />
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
          <Text as="p">Could not load repository access.</Text>
          <Button
            label={"Retry"}
            variant="primary"
            type="submit"
            onClick={() => {
              void installations.refetch();
              void repositories.refetch();
            }}
          />
        </VStack>
      )}
      {installations.data && (
        <VStack gap={4} as="section">
          <HStack gap={3} wrap="wrap" vAlign="center" hAlign="between">
            <Heading level={2}>Installations</Heading>
            <Text>{installations.data.items.length} shown</Text>
          </HStack>
          {installations.data.items.length ? (
            <VStack gap={3}>
              {installations.data.items.map((installation) => (
                <InstallationPanel
                  key={installation.installation_id}
                  installation={installation}
                  configured={installations.data.capability.configured}
                />
              ))}
            </VStack>
          ) : (
            <Empty title="No installations">
              Install the Review Agent GitHub App on an organisation or
              account to see it here.
            </Empty>
          )}
          <HStack gap={3} wrap="wrap" vAlign="center" hAlign="between">
            <Button
              label={"Previous installations"}
              variant="secondary"
              type="button"
              isDisabled={installationCursors.length === 1}
              onClick={() =>
                setInstallationCursors((current) => current.slice(0, -1))
              }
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
        </VStack>
      )}
      {repositories.data && (
        <VStack gap={4} as="section">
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
                  canConfirm:
                    repositories.fetchStatus === "idle" && !repositories.isError,
                })}
                idKey="repository_id"
                density="balanced"
                dividers="rows"
                verticalAlign="top"
              />
            </VStack>
          ) : (
            <Empty title="No repositories">
              This installation grants no repository access yet. Grant it in
              GitHub, then sync.
            </Empty>
          )}
          <HStack gap={3} wrap="wrap" vAlign="center" hAlign="between">
            <Button
              label={"Previous repositories"}
              variant="secondary"
              type="button"
              isDisabled={repositoryCursors.length === 1}
              onClick={() =>
                setRepositoryCursors((current) => current.slice(0, -1))
              }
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
        </VStack>
      )}
    </>
  );
}
