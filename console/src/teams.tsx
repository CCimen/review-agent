import { Banner } from "@astryxdesign/core/Banner";
import { Button } from "@astryxdesign/core/Button";
import { Collapsible } from "@astryxdesign/core/Collapsible";
import { Divider } from "@astryxdesign/core/Divider";
import { Grid } from "@astryxdesign/core/Grid";
import { HStack, VStack } from "@astryxdesign/core/Layout";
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
import { TextArea } from "@astryxdesign/core/TextArea";
import { TextInput } from "@astryxdesign/core/TextInput";
import {
  useMutation,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import type { InputHTMLAttributes, ReactNode } from "react";
import { useEffect, useMemo, useRef, useState } from "react";
import { useSearchParams } from "react-router-dom";
import type {
  RepositoryRequestPage,
  Team,
  TeamMemberPage,
  TeamPage,
  TeamRepositoryPage,
} from "./api";
import { APIError, isTemporaryFailure, read, write } from "./api";
import type { components } from "./api.generated";
import { AuditLog } from "./audit";
import {
  ApprovalDocumentationSummary,
  OwnershipDocumentationAction,
  OwnershipReceipt,
  RecheckMove,
  TeamDocumentationSection,
  usePendingOwnershipIds,
  type useInterruptedMoves,
} from "./documentation";
import {
  isAdmin,
  ScopedLink as Link,
  ScopedAnchor,
  teamTab,
  useScope,
} from "./scope";
import { TeamModels } from "./teamModels";
import { useTableLayout } from "./useTableLayout";
import { Empty, Form, Freshness, time, useLiveSearch } from "./ui";

type TeamRole = components["schemas"]["TeamRole"];

function useTeamRefresh(resetKey?: readonly unknown[]) {
  const client = useQueryClient();
  return () => {
    // Invalidation alone can reuse an initial read started before the write.
    if (resetKey) void client.resetQueries({ queryKey: resetKey });
    return Promise.all(
      [
        "access",
        "teams",
        "team",
        "team-members",
        "team-repositories",
        "repository-requests",
        "audit",
        "me",
        "repositories",
        "overview",
      ].map((name) => client.invalidateQueries({ queryKey: [name] })),
    );
  };
}

export function ConfirmAction({
  label,
  path,
  body,
  description,
  done,
  resetKey,
  method = "POST",
  danger = false,
  width,
  variant = "secondary",
  size,
  children,
  reasonLabel,
  onOpenChange,
  canConfirm = true,
  conflict,
  onError,
  recovery = "Check the current status before trying again.",
}: {
  label: string;
  path: string;
  body?: Record<string, unknown>;
  description: string;
  done?: () => void;
  resetKey?: readonly unknown[];
  method?: "POST" | "PUT";
  danger?: boolean;
  /** Set when the trigger shares a column with another button, so the two
   *  take the same width instead of each sizing to its own label. */
  width?: string;
  /** Quiet in a table row, where a filled button per row is louder than the
   *  rows it acts on; the confirmation step keeps its own weight. */
  variant?: "secondary" | "ghost";
  size?: "sm" | "md" | "lg";
  children?: ReactNode;
  /** Ask for a written explanation and record it as the reason, for a
   *  decision someone else reads, instead of the button label. */
  reasonLabel?: string;
  onOpenChange?: (open: boolean) => void;
  canConfirm?: boolean;
  conflict?: string;
  onError?: (error: Error) => void;
  recovery?: string;
}) {
  const refresh = useTeamRefresh(resetKey);
  const [open, setVisible] = useState(false);
  function setOpen(value: boolean) {
    setVisible(value);
    onOpenChange?.(value);
  }
  const [reason, setReason] = useState("");
  const action = useMutation({
    // Never replay a confirmation when a connection or session returns.
    networkMode: "always",
    retry: false,
    onError: (error) => {
      // A repository removal may have committed even if the reply was lost.
      if (resetKey && isTemporaryFailure(error)) void refresh();
      onError?.(error);
    },
    mutationFn: () =>
      write(
        path,
        method,
        { ...body, reason: reasonLabel ? reason.trim() : label },
        AbortSignal.timeout(30_000),
      ),
    onSuccess: async () => {
      setOpen(false);
      await refresh();
      done?.();
    },
  });
  const denied =
    action.error instanceof APIError &&
    [401, 403, 404].includes(action.error.status);
  const temporary = action.isError && isTemporaryFailure(action.error);
  const failure = action.error instanceof APIError ? action.error.writeFailure : undefined;
  const disabled =
    action.isPending ||
    !canConfirm ||
    !!conflict ||
    denied ||
    temporary ||
    (!!reasonLabel && !reason.trim());
  const actionSize = size === "lg" ? "lg" : "md";
  return (
    <VStack gap={3}>
      {/* Without a width the stack would stretch the trigger to the whole
          cell, so it is wrapped to size to its label instead. */}
      <HStack gap={3} wrap="wrap" align="center">
        <Button
          label={label}
          variant={variant}
          size={size}
          type="button"
          width={width}
          aria-expanded={open}
          isDisabled={action.isPending}
          onClick={() => {
            setOpen(!open);
            action.reset();
          }}
        />
      </HStack>
      {open ? (
        <Form
          onSubmit={(event) => {
            event.preventDefault();
            if (!disabled) action.mutate();
          }}
        >
          <Text as="p">{description}</Text>
          {!denied && children}
          {reasonLabel ? (
            <TextArea
              label={reasonLabel}
              isRequired={true}
              maxLength={500}
              rows={3}
              value={reason}
              onChange={(value) => setReason(value.slice(0, 500))}
            />
          ) : null}

          {temporary ? (
            <Banner
              status="warning"
              title={failure?.detail ?? "Could not confirm the action."}
              description={failure?.notStarted
                ? "This attempt did not start. An earlier attempt may still complete. Check the current status before retrying."
                : `It may still complete. ${recovery}`}
            />
          ) : conflict && !denied && !action.isPending ? (
            <Banner
              status="warning"
              title={conflict}
              description="Cancel this confirmation to see which actions are available now."
            />
          ) : action.isError ? (
            <Text as="p" role="alert">
              {action.error.message}
            </Text>
          ) : null}
          <HStack gap={3} wrap="wrap" vAlign="center">
            <Button
              size={actionSize}
              label={action.isPending ? "Saving…" : label}
              variant={danger ? "destructive" : "primary"}
              type="submit"
              isDisabled={disabled}
            />
            <Button
              size={actionSize}
              label={temporary ? "Close" : "Cancel"}
              variant="secondary"
              type="button"
              isDisabled={action.isPending}
              onClick={() => setOpen(false)}
            />
          </HStack>
        </Form>
      ) : null}
    </VStack>
  );
}

function TeamEditor({ team, done }: { team?: Team; done?: () => void }) {
  const refresh = useTeamRefresh();
  const [name, setName] = useState(team?.name ?? "");
  const [description, setDescription] = useState(team?.description ?? "");
  const save = useMutation({
    mutationFn: () =>
      team
        ? write<Team>(`/api/teams/${team.id}`, "PATCH", {
            name,
            description,
            reason: "Team updated",
            expected_revision: team.revision,
          } satisfies components["schemas"]["TeamUpdate"])
        : write<Team>("/api/teams", "POST", {
            name,
            description,
            reason: "Team created",
          } satisfies components["schemas"]["NewTeam"]),
    onSuccess: async () => {
      await refresh();
      done?.();
    },
  });
  return (
    <Form
      onSubmit={(event) => {
        event.preventDefault();
        save.mutate();
      }}
    >
      <Grid gap={4} columns={{ minWidth: 240, max: 4, repeat: "fit" }}>
        <TextInput
          label={"Team name"}
          hasAutoFocus={true}
          isRequired={true}
          value={name}
          onChange={(value) => setName(value)}
          {...({
            required: true,
            maxLength: 80,
          } satisfies InputHTMLAttributes<HTMLInputElement>)}
        />

        <TextInput
          label={"Description"}
          value={description}
          onChange={(value) => setDescription(value)}
          {...({
            maxLength: 500,
          } satisfies InputHTMLAttributes<HTMLInputElement>)}
        />
      </Grid>

      {save.isError ? (
        <Text as="p" role="alert">
          {save.error.message}
        </Text>
      ) : null}
      {save.isSuccess ? (
        <Text as="p" role="status">
          Team saved.
        </Text>
      ) : null}
      <HStack gap={3} wrap="wrap" align="center">
        <Button
          label={String(
            save.isPending ? "Saving…" : team ? "Save team" : "Create team",
          )}
          variant="primary"
          type="submit"
          isDisabled={save.isPending}
        />
      </HStack>
    </Form>
  );
}

type MoveTracker = ReturnType<typeof useInterruptedMoves>;

function usePageMoves(tracker: MoveTracker, tab?: string) {
  // A role can load and disappear again, restoring the original scope key
  // without restoring the form that submitted the transfer.
  // Changing tabs also unmounts the form. Recheck on return to the same team.
  const view = useMemo(() => Symbol(tab), [tab]);
  return tracker?.(view);
}

export function TeamsPage({ interruptedMoves: tracker }: { interruptedMoves: MoveTracker }) {
  const interruptedMoves = usePageMoves(tracker);
  const recheck = interruptedMoves?.rechecks[0];
  const scope = useScope();
  const [params, setParams] = useSearchParams();
  const search = params.get("search") ?? "";
  const [adding, setAdding] = useState(false);
  const after = params.get("after_id") ?? "0";
  const requestedRepository = params.get("assign_repository") ?? "";
  const assignRepository =
    isAdmin(scope.current.role) &&
    /^[1-9]\d{0,18}$/.test(requestedRepository) &&
    Number.isSafeInteger(Number(requestedRepository))
      ? Number(requestedRepository)
      : null;
  const [assigned, setAssigned] = useState<{ message: string; repositoryId: number } | null>(null);
  const [selection, setSelection] = useState<{ repo: number; team: number } | null>(null);
  const targetTeam = selection?.repo === assignRepository ? selection.team : null;
  const pending = usePendingOwnershipIds();
  const assigning = assignRepository !== null && pending.has(assignRepository);
  function clearAssignment(confirmed = false) {
    setSelection(null);
    const next = new URLSearchParams(params);
    next.delete("assign_repository");
    next.delete("repository_name");
    setParams(next, {
      replace: confirmed,
      state: confirmed ? { assignedRepository: assignRepository } : null,
    });
  }
  const { compact, ref } = useTableLayout(assignRepository ? 928 : 712);
  function access(team: Team) {
    if (isAdmin(scope.current.role)) return "Platform admin";
    return team.role === "maintainer" ? "Maintainer" : "Viewer";
  }
  const teamColumns: TableColumn<TeamPage["items"][number]>[] = [
    {
      key: "name",
      header: "Team",
      width: proportional(2, { minWidth: 220 }),
      renderCell: (team) => (
        <HStack gap={3} wrap="wrap" hAlign="between" vAlign="start">
          <VStack gap={1}>
            <Link to={`/teams/${team.id}?team_id=${team.id}`}>
              <Text wordBreak="break-word">{team.name}</Text>
            </Link>
            {compact && (
              <>
                <Text type="supporting">
                  {access(team)} · {team.repository_count}{" "}
                  {team.repository_count === 1 ? "repository" : "repositories"} ·{" "}
                  {team.member_count}{" "}
                  {team.member_count === 1 ? "member" : "members"}
                </Text>
                {team.pending_requests > 0 && (
                  <Link to={`/teams/${team.id}?team_id=${team.id}&tab=requests`}>
                    Pending requests ({team.pending_requests})
                  </Link>
                )}
              </>
            )}
            {team.description ? (
              <Text color="secondary" type="supporting">
                {team.description}
              </Text>
            ) : null}
          </VStack>
          {assignRepository && !recheck && (targetTeam === team.id ? (
            <Text type="supporting">Selected for assignment</Text>
          ) : (
            <Button
              label="Assign to this team"
              isDisabled={assigning}
              aria-expanded={false}
              onClick={() => {
                interruptedMoves?.leaveDestination(assignRepository);
                setSelection({ repo: assignRepository, team: team.id });
              }}
            />
          ))}
        </HStack>
      ),
    },
    {
      key: "role",
      header: "Your access",
      width: pixel(128),
      renderCell: access,
    },
    {
      key: "repository_count",
      header: "Repositories",
      align: "end",
      width: pixel(112),
    },
    {
      key: "member_count",
      header: "Members",
      align: "end",
      width: pixel(92),
    },
    {
      key: "pending_requests",
      header: "Pending requests",
      align: "end",
      width: pixel(140),
      renderCell: (team) =>
        team.pending_requests ? (
          <Link to={`/teams/${team.id}?team_id=${team.id}&tab=requests`}>
            {team.pending_requests}
          </Link>
        ) : (
          "0"
        ),
    },
  ];
  const { draft, setDraft, flush } = useLiveSearch(search, (value) => {
    const next = new URLSearchParams(params);
    if (value) next.set("search", value);
    else next.delete("search");
    next.delete("after_id");
    setParams(next, { replace: true, preventScrollReset: true });
  });
  const query = useQuery({
    queryKey: ["teams", "list", search, after, "scoped", scope.key],
    queryFn: ({ signal }) =>
      read<TeamPage>(
        `/api/teams?${new URLSearchParams({ search, after_id: after })}`,
        signal,
      ),
  });
  useEffect(() => {
    document.title = "Review Agent · Teams";
  }, []);
  return (
    <>
      <HStack gap={3} wrap="wrap" vAlign="center" hAlign="between">
        <VStack gap={3}>
          <Heading level={1}>Teams</Heading>
          <Text as="p">
            {isAdmin(scope.current.role)
              ? "Platform administration · Manage team membership and repository ownership."
              : "Your teams, repositories, and access."}
          </Text>
        </VStack>
        {isAdmin(scope.current.role) ? (
          <Button
            label={String(adding ? "Close form" : "Create team")}
            variant={adding ? "secondary" : "primary"}
            onClick={() => setAdding(!adding)}
            aria-expanded={adding}
          />
        ) : null}
      </HStack>
      <TabList
        aria-label="Team administration"
        value="/teams"
        onChange={() => {}}
        hasDivider
      >
        <Tab value="/teams" href="/teams" as={ScopedAnchor} label="Teams" />
        <Tab
          value="/repository-requests"
          href="/repository-requests"
          as={ScopedAnchor}
          label="Repository requests"
        />
      </TabList>
      {recheck ? (
        <RecheckMove {...recheck} onConfirmed={assignRepository ? () => clearAssignment(true) : undefined} />
      ) : assigned && !assignRepository && assigned.repositoryId === interruptedMoves?.assignmentId ? (
        <OwnershipReceipt title={assigned.message} dismiss={() => {
          interruptedMoves?.dismiss(assigned.repositoryId);
          setAssigned(null);
        }} />
      ) : null}
      {assignRepository && !recheck ? (
        <Banner
          status="info"
          title={`Assigning repository #${assignRepository}`}
          description="Pick its owning team below. This moves the retained review history; GitHub grants and review activation stay as they are."
          collapsible={false}
        >
          {/* On a phone the header keeps an end-aligned action on its own row
              and squeezes the title into three lines beside it. */}
          <HStack gap={3} wrap="wrap" align="center">
            <Button
              label="Close assignment"
              variant="secondary"
              size="sm"
              isDisabled={assigning}
              onClick={() => clearAssignment()}
            />
          </HStack>
        </Banner>
      ) : null}
      {/* The selected team can leave the table during search or a rename. */}
      {assignRepository && !recheck && targetTeam && (
        <OwnershipDocumentationAction
          key={`${scope.current.id}:${assignRepository}:${targetTeam}`}
          label="Assign to this team"
          repositoryId={assignRepository}
          destinationTeamId={targetTeam}
          expectedTeamId={null}
          trackMove={interruptedMoves?.trackMove}
          done={(message) => {
            setAssigned({ message, repositoryId: assignRepository });
            clearAssignment(true);
          }}
        />
      )}
      {adding ? (
        <VStack gap={4} as="section">
          <Heading level={2}>Create a team</Heading>
          <TeamEditor done={() => setAdding(false)} />
        </VStack>
      ) : null}
      <TextInput
        label={"Find a team"}
        value={draft}
        onChange={(value) => setDraft(value)}
        onEnter={flush}
        startIcon="search"
        hasClear
        width={280}
        {...({
          maxLength: 80,
          list: "team-name-options",
        } satisfies InputHTMLAttributes<HTMLInputElement>)}
      />
      {/* Team names are not guessable, so the field offers the ones the search
          has already found rather than asking the reader to spell one. */}
      <datalist id="team-name-options">
        {query.data?.items.map((team) => (
          <option key={team.id} value={team.name} />
        ))}
      </datalist>
      <Freshness query={query} />
      {/* A team that owns nothing filters activity, repositories and
          statistics to nothing, and the console reported that as a column of
          zeroes without ever naming the cause. Ownership is assigned from the
          repositories page, which is the one place this says so. */}
      {isAdmin(scope.current.role) &&
      query.data?.items.length &&
      query.data.items.every((team) => team.repository_count === 0) ? (
        <Banner
          status="info"
          title={
            query.data.items.length === 1
              ? "This team owns no repositories"
              : "No team owns a repository yet"
          }
          description="Until a repository belongs to a team, choosing that team shows no activity and no statistics, and the usage report has nothing to compare."
          collapsible={false}
        >
          <HStack gap={3} wrap="wrap" align="center">
            <Button
              label="Assign repositories"
              variant="secondary"
              size="sm"
              href="/repositories"
              as={ScopedAnchor}
            />
          </HStack>
        </Banner>
      ) : null}
      {query.data?.items.length ? (
        <VStack gap={4} ref={ref}>
          <Table
            aria-label="Teams"
            data={query.data.items}
            columns={compact ? teamColumns.slice(0, 1) : teamColumns}
            idKey="id"
            density="balanced"
            dividers="rows"
            hasHover
            verticalAlign="top"
          />
        </VStack>
      ) : query.data ? (
        <Empty title={search ? "No matching teams" : "No teams yet"}>
          {search
            ? "Try another team name."
            : isAdmin(scope.current.role)
              ? "Create a team, add its maintainers, then approve their repository requests."
              : "Ask an administrator or team maintainer to add your account to a team."}
        </Empty>
      ) : null}
      {query.data && (after !== "0" || query.data.next_after_id) ? (
        <HStack gap={3} wrap="wrap" vAlign="center" hAlign="between">
          <Button
            label={"First page"}
            variant="secondary"
            type="submit"
            isDisabled={after === "0"}
            onClick={() => {
              const next = new URLSearchParams(params);
              next.delete("after_id");
              setParams(next);
            }}
          />
          <Text>{query.data.total} teams</Text>
          <Button
            label={"Next teams"}
            variant="secondary"
            type="submit"
            isDisabled={!query.data.next_after_id}
            onClick={() => {
              const next = new URLSearchParams(params);
              next.set("after_id", String(query.data?.next_after_id));
              setParams(next);
            }}
          />
        </HStack>
      ) : null}
    </>
  );
}

function Members({ team, maintain }: { team: Team; maintain: boolean }) {
  const scope = useScope();
  const refresh = useTeamRefresh();
  const [offset, setOffset] = useState(0);
  const [email, setEmail] = useState("");
  const emailField = useRef<HTMLInputElement>(null);
  const [role, setRole] = useState<TeamRole>("viewer");
  /** Null until someone touches the disclosure, so it can open itself for a
   *  team with nobody in it and close once the list has something to show. */
  const [addOpen, setAddOpen] = useState<boolean | null>(null);
  const query = useQuery({
    queryKey: ["team-members", team.id, offset, "scoped", scope.key],
    queryFn: ({ signal }) =>
      read<TeamMemberPage>(
        `/api/teams/${team.id}/members?offset=${offset}`,
        signal,
      ),
  });
  type Member = TeamMemberPage["items"][number];
  const { compact, ref } = useTableLayout(maintain ? 720 : 560);
  function memberRole(member: Member) {
    const label = member.role === "maintainer" ? "Maintainer" : "Viewer";
    if (!maintain) return label;
    return (
      <Button
        label={label}
        isDisabled={save.isPending}
        variant="ghost"
        tooltip={`Change ${member.email}'s role`}
        onClick={() => {
          save.reset();
          setEmail(member.email);
          setRole(member.role);
          setAddOpen(true);
          requestAnimationFrame(() => emailField.current?.focus());
        }}
      />
    );
  }
  function removeMember(member: Member) {
    if (!maintain) return null;
    return (
      <ConfirmAction
        label="Remove member"
        path={`/api/teams/${team.id}/members/${member.user_id}/remove`}
        description={`Remove ${member.email} from ${team.name}. Their access through other teams is retained.`}
        danger
      />
    );
  }
  const access = (member: Member) =>
    member.active ? "Active" : "Account disabled";
  const memberColumns: TableColumn<Member>[] = [
    {
      key: "email",
      header: "Account",
      width: proportional(2, { minWidth: 240 }),
      renderCell: (member) => (
        <HStack gap={3} wrap="wrap" hAlign="between" vAlign="start">
          <VStack gap={1}>
            <Text wordBreak="break-word">{member.email}</Text>
            {member.user_id === scope.current.id && (
              <Text color="secondary" type="supporting">
                You
              </Text>
            )}
            {compact && (
              <HStack gap={2} wrap="wrap" align="center">
                {memberRole(member)}
                <Text type="supporting">{access(member)}</Text>
              </HStack>
            )}
          </VStack>
          {removeMember(member)}
        </HStack>
      ),
    },
    { key: "role", header: "Role", width: pixel(150), renderCell: memberRole },
    { key: "active", header: "Access", width: pixel(150), renderCell: access },
  ];
  const save = useMutation({
    mutationFn: () =>
      write(`/api/teams/${team.id}/members`, "PUT", {
        email,
        role,
        reason: "Team membership updated",
      } satisfies components["schemas"]["TeamMemberUpdate"]),
    onSuccess: async () => {
      setEmail("");
      setRole("viewer");
      await refresh();
    },
  });
  return (
    <>
      <Heading level={2}>Members</Heading>
      <Text as="p">
        Viewers can read this team's review activity. Maintainers can also
        manage members, request repositories, and act on reviews.
      </Text>
      {maintain ? (
        <Collapsible
          isOpen={addOpen ?? query.data?.items.length === 0}
          onOpenChange={setAddOpen}
          trigger={
            <HStack gap={3} wrap="wrap" vAlign="center">
              Add or change a member
            </HStack>
          }
        >
          <VStack gap={4}>
            <Form
              onSubmit={(event) => {
                event.preventDefault();
                save.mutate();
              }}
            >
              <Grid gap={4} columns={{ minWidth: 240, max: 4, repeat: "fit" }}>
                <VStack gap={2}>
                  <TextInput
                    ref={emailField}
                    isDisabled={save.isPending}
                    label={"Account email"}
                    type="email"
                    isRequired={true}
                    value={email}
                    onChange={(value) => {
                      save.reset();
                      setEmail(value);
                    }}
                    {...({
                      required: true,
                      maxLength: 320,
                    } satisfies InputHTMLAttributes<HTMLInputElement>)}
                  />
                  <Text color="secondary">
                    The account must already exist and be active.{" "}
                    {isAdmin(scope.current.role) ? (
                      <>
                        Create one under <Link to="/users">Users</Link>, then
                        add it here. Entering an existing member's address
                        changes their role.
                      </>
                    ) : (
                      <>
                        An administrator creates accounts. Entering an existing
                        member's address changes their role.
                      </>
                    )}
                  </Text>
                </VStack>
                <Selector
                  label="Team role"
                  isDisabled={save.isPending}
                  presentation="adaptive"
                  options={[
                    { value: "viewer", label: "Viewer" },
                    { value: "maintainer", label: "Maintainer" },
                  ]}
                  value={role}
                  onChange={(value) => {
                    save.reset();
                    setRole(value as TeamRole);
                  }}
                />
              </Grid>

              {save.isError ? (
                <Text as="p" role="alert">
                  {save.error.message}
                </Text>
              ) : null}
              <HStack gap={3} wrap="wrap" align="center">
                <Button
                  label={String(save.isPending ? "Saving…" : "Save membership")}
                  variant="primary"
                  type="submit"
                  isDisabled={save.isPending}
                />
              </HStack>
            </Form>
          </VStack>
        </Collapsible>
      ) : null}
      {save.isSuccess && (
        <Text as="p" role="status">
          Membership saved.
        </Text>
      )}
      <Freshness query={query} />
      {query.data?.items.length ? (
        <VStack gap={4} ref={ref}>
          <Table
            aria-label="Team members"
            data={query.data.items}
            columns={compact ? memberColumns.slice(0, 1) : memberColumns}
            idKey="user_id"
            density="balanced"
            dividers="rows"
            hasHover
            verticalAlign="top"
          />
        </VStack>
      ) : query.data ? (
        <Empty title="No members yet">
          {maintain
            ? "Add an existing account by email. A maintainer can then manage this team."
            : "A maintainer can add accounts to this team."}
        </Empty>
      ) : null}
      {offset || query.data?.next_offset ? (
        <HStack gap={3} wrap="wrap" vAlign="center" hAlign="between">
          <Button
            label={"Previous"}
            variant="secondary"
            type="submit"
            isDisabled={!offset}
            onClick={() => setOffset(Math.max(0, offset - 50))}
          />
          <Button
            label={"Next"}
            variant="secondary"
            type="submit"
            isDisabled={!query.data?.next_offset}
            onClick={() => setOffset(query.data?.next_offset ?? 0)}
          />
        </HStack>
      ) : null}
    </>
  );
}

function TeamRepositories({
  interruptedMoves,
  team,
  maintain,
}: {
  interruptedMoves: ReturnType<typeof usePageMoves>;
  team: Team;
  maintain: boolean;
}) {
  const scope = useScope();
  const refresh = useTeamRefresh();
  const [params] = useSearchParams();
  const requested = params.get("request") === "1";
  const [after, setAfter] = useState(0);
  const [repository, setRepository] = useState("");
  const [destination, selectDestination] = useState("");
  /** The repository a move started from, so the panel names its subject and
   *  the confirmation applies to it rather than to whichever row is found. */
  const [moving, setMoving] = useState<(TeamRepository & { after: number }) | null>(null);
  function setDestination(value: string) {
    if (moving && value !== destination) interruptedMoves?.leaveDestination(moving.repository_id);
    selectDestination(value);
  }
  const pending = usePendingOwnershipIds();
  const transferring = moving !== null && pending.has(moving.repository_id);
  const checking = interruptedMoves?.rechecks.some(move => move.repositoryId === moving?.repository_id);
  const [teamSearch, setTeamSearch] = useState("");
  const [moved, setMoved] = useState<{ message: string; repositoryId: number } | null>(null);
  const destinationSearch = useRef<HTMLInputElement>(null);
  useEffect(() => {
    if (moving) destinationSearch.current?.focus();
  }, [moving]);
  const admin = isAdmin(scope.current.role);
  const query = useQuery({
    queryKey: ["team-repositories", team.id, after, "scoped", scope.key],
    queryFn: ({ signal }) =>
      read<TeamRepositoryPage>(
        `/api/teams/${team.id}/repositories?after_id=${after}`,
        signal,
      ),
  });
  const destinations = useQuery({
    queryKey: ["teams", "destination", teamSearch, "scoped", scope.key],
    queryFn: ({ signal }) =>
      read<TeamPage>(
        `/api/teams?limit=20&search=${encodeURIComponent(teamSearch)}`,
        signal,
      ),
    enabled: admin && teamSearch.length >= 2,
  });
  const submit = useMutation({
    mutationFn: () =>
      write(`/api/teams/${team.id}/repository-requests`, "POST", {
        repository,
        reason: "Repository access requested",
      } satisfies components["schemas"]["RepositorySubmission"]),
    onSuccess: async () => {
      setRepository("");
      await refresh();
    },
  });
  type TeamRepository = TeamRepositoryPage["items"][number];
  const repositoryColumns: TableColumn<TeamRepository>[] = [
    {
      key: "repository",
      header: "Repository",
      width: proportional(2, { minWidth: 260 }),
      renderCell: (repo) => (
        <VStack gap={1}>
          <Link
            to={`/history?repository=${encodeURIComponent(repo.repository)}&team_id=${team.id}`}
          >
            {repo.repository}
          </Link>
          <Text color="secondary" type="supporting">
            Assigned {time(repo.assigned_at)}
          </Text>
          <Link to={`/repositories?documentation_repository=${repo.repository_id}&team_id=${team.id}`}>Documentation settings</Link>
          <Link to={`/repositories?review_requesters_repository=${repo.repository_id}&team_id=${team.id}`}>Who can request reviews</Link>
        </VStack>
      ),
    },
    {
      key: "enabled",
      header: "Review Agent",
      width: pixel(120),
      renderCell: (repo) => (repo.enabled ? "Enabled" : "Disabled"),
    },
    {
      key: "access",
      header: "GitHub access",
      width: pixel(140),
      renderCell: (repo) => repo.access?.replaceAll("_", " ") ?? "Not granted",
    },
    {
      key: "profile",
      header: "Profile",
      width: pixel(110),
      renderCell: (repo) => repo.profile ?? "—",
    },
    ...(admin
      ? [
          {
            key: "actions",
            header: "Actions",
            width: pixel(200),
            renderCell: (repo: TeamRepository) => (
              <VStack gap={1} hAlign="start">
                {moving?.repository_id === repo.repository_id ? (
                  <Text type="supporting">{checking ? "Check the earlier move above" :
                    destination ? "Confirm the move above" : "Choose a destination above"}</Text>
                ) : (
                  <Button
                    label="Move to another team"
                    isDisabled={transferring || pending.has(repo.repository_id)}
                    variant="ghost"
                    size="sm"
                    onClick={() => {
                      setDestination("");
                      setTeamSearch("");
                      if (moved) interruptedMoves?.dismiss(moved.repositoryId);
                      setMoved(null);
                      setMoving({ ...repo, after });
                    }}
                  />
                )}
                <ConfirmAction
                  label="Remove repository"
                  canConfirm={!pending.has(repo.repository_id)}
                  path={`/api/teams/${team.id}/repositories/${repo.repository_id}/remove`}
                  resetKey={["ownership-documentation", repo.repository_id]}
                  description={`Disable reviews for ${repo.repository} and remove its team ownership. Stored review history is retained for platform administrators.`}
                  danger
                  variant="ghost"
                  size="sm"
                />
              </VStack>
            ),
          } satisfies TableColumn<TeamRepository>,
        ]
      : []),
  ];
  return (
    <>
      <Heading level={2}>Repositories</Heading>
      <Text as="p">Each repository belongs to one team.</Text>
      {maintain ? (
        <Collapsible
          key={query.data ? (query.data.items.length ? "listed" : "empty") : "loading"}
          defaultIsOpen={requested || query.data?.items.length === 0}
          trigger={
            <HStack gap={3} wrap="wrap" vAlign="center">
              Request a repository
            </HStack>
          }
        >
          <VStack gap={4}>
            <Form
              onSubmit={(event) => {
                event.preventDefault();
                submit.mutate();
              }}
            >
              <TextInput
                label={"GitHub repository"}
                hasAutoFocus={requested}
                isRequired={true}
                width="min(100%, 420px)"
                placeholder="owner/repository or https://github.com/owner/repository"
                value={repository}
                onChange={(value) => setRepository(value)}
                {...({
                  required: true,
                  maxLength: 260,
                } satisfies InputHTMLAttributes<HTMLInputElement>)}
              />

              <Text as="p" color="secondary">
                An owner or admin checks the GitHub App&rsquo;s access, then
                assigns the repository to this team and enables reviews. Submit
                even if you are unsure the App has access; the administrator
                arranges it. Follow the decision in the Requests tab.
              </Text>
              {submit.isError ? (
                <Text as="p" role="alert">
                  {submit.error instanceof APIError && submit.error.status === 422
                    ? "Enter the repository as owner/repository or its GitHub address, for example example-org/service."
                    : submit.error.message}
                </Text>
              ) : null}
              {submit.isSuccess ? (
                <Text as="p" role="status">
                  Request submitted. Follow its status in{" "}
                  <Link
                    to={`/teams/${team.id}?tab=requests&team_id=${team.id}`}
                  >
                    Repository requests
                  </Link>
                  .
                </Text>
              ) : null}
              <HStack gap={3} wrap="wrap" align="center">
                <Button
                  label={String(
                    submit.isPending ? "Submitting…" : "Submit request",
                  )}
                  variant="primary"
                  type="submit"
                  isDisabled={submit.isPending}
                />
              </HStack>
            </Form>
          </VStack>
        </Collapsible>
      ) : (
        <Text as="p" color="secondary">
          Team maintainers request repositories for this team. Ask a
          maintainer if a repository is missing.
        </Text>
      )}
      {admin ? (
        <Collapsible
          isOpen={moving !== null}
          isDisabled={transferring}
          onOpenChange={(open) => {
            if (!open) {
              setMoving(null);
              setDestination("");
            }
          }}
          trigger={
            <HStack gap={3} wrap="wrap" vAlign="center">
              {moving
                ? `Moving ${moving.repository} to another team`
                : "Move a repository to another team"}
            </HStack>
          }
        >
          <VStack gap={4}>
            <Text as="p" color="secondary">
              {moving
                ? `Choose the team that should own ${moving.repository}. Its review history follows the repository.`
                : "Choose Move on a repository below, then pick the team that should own it. Review history follows the repository."}
            </Text>

            <TextInput
              ref={destinationSearch}
              label="Find destination team"
              isDisabled={transferring}
              placeholder="Type at least two characters"
              value={teamSearch}
              onChange={(value) => {
                setTeamSearch(value);
                setDestination("");
              }}
              {...({
                maxLength: 80,
              } satisfies InputHTMLAttributes<HTMLInputElement>)}
            />

            {teamSearch.length >= 2 ? (
              <>
                <Freshness query={destinations} />
                <Selector
                  label={"Destination"}
                  isDisabled={transferring}
                  options={[
                    { value: "", label: "Choose a team" },
                    destinations.data?.items
                      .filter((item) => item.id !== team.id)
                      .map((item) => ({
                        value: String(item.id),
                        label: item.name,
                      })),
                  ]
                    .flat()
                    .filter((option) => option != null)}
                  value={destination}
                  onChange={(value) => setDestination(value)}
                />
                {destinations.data?.next_after_id ? (
                  <Text as="p" color="secondary">
                    Refine the name to find more teams.
                  </Text>
                ) : null}
              </>
            ) : null}
            {moving && destination && !checking ? (
              <OwnershipDocumentationAction
                key={`${scope.current.id}:${team.id}:${moving.repository_id}:${destination}`}
                label="Confirm move"
                repositoryId={moving.repository_id}
                destinationTeamId={Number(destination)}
                expectedTeamId={team.id}
                missingFromSource={moving.after === after && query.isSuccess
                  ? !query.data.items.some(row => row.repository_id === moving.repository_id)
                  : undefined}
                trackMove={interruptedMoves?.trackMove}
                done={(message) => {
                  setMoved({ message, repositoryId: moving.repository_id });
                  setMoving(null);
                  selectDestination("");
                }}
              />
            ) : null}
          </VStack>
        </Collapsible>
      ) : null}
      {interruptedMoves?.rechecks.map(move => move.inForm && <RecheckMove key={move.repositoryId} {...move} />)}
      {admin && moved && (
        <OwnershipReceipt title={moved.message} dismiss={() => {
          interruptedMoves?.dismiss(moved.repositoryId);
          setMoved(null);
        }} />
      )}
      <Freshness query={query} />
      {query.data?.items.length ? (
        <VStack
          gap={4}
          tabIndex={0}
          role="region"
          aria-label="Team repositories"
        >
          <Table
            aria-label="Team repositories"
            data={query.data.items}
            columns={repositoryColumns}
            idKey="repository_id"
            density="balanced"
            dividers="rows"
            hasHover
            verticalAlign="top"
          />
        </VStack>
      ) : query.data ? (
        <Empty title="No repositories assigned">
          <VStack gap={3} hAlign="center">
            <Text color="secondary">
              {isAdmin(scope.current.role)
                ? "Reviews for this team appear once it owns a repository."
                : maintain
                  ? "Request a repository above. An administrator then verifies its GitHub access and approves it."
                  : "A team maintainer can request repository access."}
            </Text>
            {isAdmin(scope.current.role) ? (
              <Button
                label="Assign a repository"
                variant="secondary"
                href="/repositories"
                as={ScopedAnchor}
              />
            ) : null}
          </VStack>
        </Empty>
      ) : null}
      {after || query.data?.next_after_id ? (
        <HStack gap={3} wrap="wrap" vAlign="center" hAlign="between">
          <Button
            label={"First page"}
            variant="secondary"
            type="submit"
            isDisabled={!after}
            onClick={() => setAfter(0)}
          />
          <Button
            label={"Next"}
            variant="secondary"
            type="submit"
            isDisabled={!query.data?.next_after_id}
            onClick={() => setAfter(query.data?.next_after_id ?? 0)}
          />
        </HStack>
      ) : null}
    </>
  );
}

const requestStatus: Record<
  components["schemas"]["RequestStatus"],
  { label: string; tone: "success" | "warning" | "error" | "neutral" }
> = {
  pending: { label: "Pending", tone: "warning" },
  approved: { label: "Approved", tone: "success" },
  rejected: { label: "Rejected", tone: "error" },
  withdrawn: { label: "Withdrawn", tone: "neutral" },
};

export function RepositoryRequests({
  team,
  maintain = false,
}: {
  team?: Team;
  maintain?: boolean;
}) {
  const scope = useScope();
  // A team follows its requests to their outcome; the platform queue starts
  // with what still needs a decision.
  const [status, setStatus] = useState(team ? "" : "pending");
  const [before, setBefore] = useState<number | null>(null);
  const params = new URLSearchParams();
  if (status) params.set("status", status);
  if (before) params.set("before_id", String(before));
  if (team) params.set("team_id", String(team.id));
  const query = useQuery({
    queryKey: [
      "repository-requests",
      team?.id,
      status,
      before,
      "scoped",
      scope.key,
    ],
    queryFn: ({ signal }) =>
      read<RepositoryRequestPage>(
        `/api/repository-requests?${params}`,
        signal,
      ),
  });
  const admin = isAdmin(scope.current.role);
  useEffect(() => {
    if (!team) document.title = "Review Agent · Repository requests";
  }, [team]);
  return (
    <>
      {!team ? (
        <>
          <HStack gap={3} wrap="wrap" vAlign="center" hAlign="between">
            <VStack gap={3}>
              <Heading level={1}>Repository requests</Heading>
              <Text as="p">
                {admin
                  ? "Platform administration · Verify GitHub access and assign repositories to teams."
                  : "Track repository requests for your teams."}
              </Text>
            </VStack>
            <Link to="/teams">Teams</Link>
          </HStack>
        </>
      ) : (
        <Heading level={2}>Repository requests</Heading>
      )}
      <HStack gap={3} wrap="wrap" align="end">
        <Selector
          label={"Status"}
          options={[
            { value: "pending", label: "Pending" },
            { value: "approved", label: "Approved" },
            { value: "rejected", label: "Rejected" },
            { value: "withdrawn", label: "Withdrawn" },
            { value: "", label: "All requests" },
          ]}
          value={status}
          onChange={(value) => {
            setStatus(value);
            setBefore(null);
          }}
        />
        <Text>{query.data ? `${query.data.pending} pending` : ""}</Text>
      </HStack>
      <Freshness query={query} />
      {query.data?.items.length ? (
        <VStack gap={4}>
          {query.data.items.map((request, index) => (
            <VStack as="article" gap={3} key={request.id}>
              {index > 0 ? <Divider /> : null}
              <HStack gap={3} wrap="wrap" vAlign="center" hAlign="between">
                <VStack gap={3}>
                  <Heading level={3}>{request.repository_name}</Heading>
                  <Text color="secondary" display="block" type="supporting">
                    <Link
                      to={`/teams/${request.team_id}?team_id=${request.team_id}`}
                    >
                      {request.team_name}
                    </Link>{" "}
                    · Requested {time(request.submitted_at)}
                  </Text>
                </VStack>
                <HStack gap={2} vAlign="center">
                  <StatusDot
                    aria-hidden="true"
                    variant={requestStatus[request.status].tone}
                    label={requestStatus[request.status].label}
                  />
                  <Text>{requestStatus[request.status].label}</Text>
                </HStack>
              </HStack>
              {request.reason !== "Repository access requested" ? (
                <Text as="p">{request.reason}</Text>
              ) : null}
              {request.decision_reason ? (
                <Text as="p">
                  Decision: {request.decision_reason} ·{" "}
                  {time(request.decided_at)}
                </Text>
              ) : null}
              {request.status === "pending" ? (
                <HStack gap={3} wrap="wrap" vAlign="start">
                  {admin ? (
                    <>
                      <ConfirmAction
                        label="Approve repository"
                        path={`/api/repository-requests/${request.id}/approve`}
                        description={`Verify the current GitHub App grant, assign ${request.repository_name} to ${request.team_name}, and enable reviews with the deployment's default profile.`}
                      >
                        <Text as="p" color="secondary">
                          If GitHub cannot verify access, the request stays
                          pending. Check the name and{" "}
                          <Link to="/access">Access management</Link>; if the App
                          lacks access, ask someone who manages GitHub to add
                          the repository to the installation, then approve
                          again.
                        </Text>
                        <ApprovalDocumentationSummary teamId={request.team_id} />
                      </ConfirmAction>
                      <ConfirmAction
                        label="Reject request"
                        path={`/api/repository-requests/${request.id}/reject`}
                        description={`${request.team_name} sees this explanation on the request.`}
                        reasonLabel="Why can this repository not be approved?"
                      />
                    </>
                  ) : null}
                  {maintain || admin ? (
                    <ConfirmAction
                      label="Withdraw request"
                      path={`/api/repository-requests/${request.id}/withdraw`}
                      description="Close this pending request. A new request can be submitted later."
                    />
                  ) : null}
                </HStack>
              ) : null}
            </VStack>
          ))}
        </VStack>
      ) : query.data ? (
        <Empty
          title={
            status === "pending"
              ? "No requests waiting"
              : status
                ? "No requests with this status"
                : "No requests yet"
          }
        >
          {status === "pending"
            ? "Nothing is waiting for approval."
            : status
              ? "Choose another status to see earlier requests."
              : "A team maintainer requests a repository from their team page."}
        </Empty>
      ) : null}
      {before || query.data?.next_before_id ? (
        <HStack gap={3} wrap="wrap" vAlign="center" hAlign="between">
          <Button
            label={"Latest requests"}
            variant="secondary"
            type="submit"
            isDisabled={!before}
            onClick={() => setBefore(null)}
          />
          <Button
            label={"Older requests"}
            variant="secondary"
            type="submit"
            isDisabled={!query.data?.next_before_id}
            onClick={() => setBefore(query.data?.next_before_id ?? null)}
          />
        </HStack>
      ) : null}
    </>
  );
}

export function TeamDetail({ interruptedMoves: tracker }: { interruptedMoves: MoveTracker }) {
  const scope = useScope();
  const [params, setParams] = useSearchParams();
  const tab = teamTab(params);
  const interruptedMoves = usePageMoves(tracker, tab);
  const [editing, setEditing] = useState(false);
  const query = scope.teamQuery;
  useEffect(() => {
    if (query.data) document.title = `Review Agent · ${query.data.name}`;
  }, [query.data]);
  const team = query.data;
  const maintain =
    isAdmin(scope.current.role) || team?.role === "maintainer";
  return (
    <>
      {tab === "repositories" && (!query.error || isTemporaryFailure(query.error)) &&
        interruptedMoves?.rechecks.map(move => !move.inForm && <RecheckMove key={move.repositoryId} {...move} />)}
      {team ? (
        <>
          <VStack gap={3}>
            <Heading level={1}>{team.name}</Heading>
            <Text as="p" color="secondary">
              {team.description ||
                "Team repositories, membership, and access history."}
            </Text>
            {/* This page owns the team's setup; its reviews and its numbers
                are elsewhere. As one text link at the far edge of a wide
                header they were easy to miss and did not say that statistics
                were among them. */}
            <HStack gap={3} wrap="wrap" align="center">
              <Button
                label="Review activity"
                variant="secondary"
                href={`/?team_id=${team.id}`}
                as={ScopedAnchor}
              />
              <Button
                label="Statistics"
                variant="secondary"
                href={`/overview?team_id=${team.id}`}
                as={ScopedAnchor}
              />
              {isAdmin(scope.current.role) ? (
                <Button
                  label={editing ? "Close details" : "Edit details"}
                  variant={editing ? "secondary" : "ghost"}
                  aria-expanded={editing}
                  onClick={() => setEditing(!editing)}
                />
              ) : null}
            </HStack>
            {editing && isAdmin(scope.current.role) ? (
              <TeamEditor
                key={team.revision}
                team={team}
                done={() => setEditing(false)}
              />
            ) : null}
          </VStack>
          <TabList
            aria-label="Team views"
            value={tab}
            onChange={(value) => {
              const next = new URLSearchParams(params);
              next.set("tab", value);
              next.set("team_id", String(team.id));
              setParams(next);
            }}
            hasDivider
          >
            <Tab value="repositories" label="Repositories" />
            <Tab value="members" label="Members" />
            <Tab value="models" label="Model and account" />
            <Tab value="documentation" label="Documentation" />
            <Tab
              value="requests"
              label={`Requests${team.pending_requests ? ` (${team.pending_requests})` : ""}`}
            />
            {isAdmin(scope.current.role) ? (
              <Tab value="audit" label="Audit log" />
            ) : null}
          </TabList>
          {tab === "members" ? (
            <Members team={team} maintain={maintain} />
          ) : tab === "models" ? (
            <TeamModels key={`${team.id}:${scope.key}`} team={team} maintain={maintain} />
          ) : tab === "documentation" ? (
            <TeamDocumentationSection key={`${team.id}:${scope.key}`} teamId={team.id} />
          ) : tab === "requests" ? (
            <RepositoryRequests team={team} maintain={maintain} />
          ) : tab === "audit" && isAdmin(scope.current.role) ? (
            <AuditLog teamId={team.id} />
          ) : (
            <TeamRepositories
              key={team.id}
              team={team}
              maintain={maintain}
              interruptedMoves={interruptedMoves}
            />
          )}
        </>
      ) : (
        <Freshness query={query} />
      )}
    </>
  );
}
