import { Button } from "@astryxdesign/core/Button";
import { Collapsible } from "@astryxdesign/core/Collapsible";
import { HStack, VStack } from "@astryxdesign/core/Layout";
import { Link as AstryxLink } from "@astryxdesign/core/Link";
import { StatusDot } from "@astryxdesign/core/StatusDot";
import { Table, pixel, proportional, type TableColumn } from "@astryxdesign/core/Table";
import { Heading, Text } from "@astryxdesign/core/Text";
import { TextInput } from "@astryxdesign/core/TextInput";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import type { ComponentProps, InputHTMLAttributes } from "react";
import { useEffect, useRef, useState } from "react";
import { Link as RouterLink, useLocation } from "react-router-dom";
import { isTemporaryFailure, read, write } from "../api";
import type { components } from "../api.generated";
import { ScopedLink as Link } from "../scope";
import { ConfirmAction } from "../shared/ConfirmAction";
import { useTeamRefresh } from "../teams/useTeamRefresh";
import { Empty, Form } from "../ui";
import { useTableLayout } from "../useTableLayout";
import { GitHubConnection } from "./GitHubConnection";
import { InstallationPanel } from "./InstallationPanel";
import { RepositoryTabs } from "./RepositoryTabs";

type InstallationPage = components["schemas"]["InstallationPage"];
type RepositoryInventory = components["schemas"]["RepositoryAccessPage"];
type RepositoryAccess = components["schemas"]["RepositoryAccessItem"];

/** Leave the team workspace: a newly enabled repository has no team yet, so a
 *  team-scoped list would hide it. */
function AllTeamsAnchor({ href = "/", ...props }: ComponentProps<"a">) {
  return <RouterLink {...props} to={href} />;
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

export function RepositoryAccessPage() {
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
      read<RepositoryInventory>(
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
