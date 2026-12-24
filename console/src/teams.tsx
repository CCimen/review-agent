import { Banner } from "@astryxdesign/core/Banner";
import { Button } from "@astryxdesign/core/Button";
import { Collapsible } from "@astryxdesign/core/Collapsible";
import { Divider } from "@astryxdesign/core/Divider";
import { Grid } from "@astryxdesign/core/Grid";
import { useMediaQuery } from "@astryxdesign/core/hooks";
import { HStack, VStack } from "@astryxdesign/core/Layout";
import { MetadataList, MetadataListItem } from "@astryxdesign/core/MetadataList";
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
  useMutationState,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import type { InputHTMLAttributes, ReactNode, RefObject } from "react";
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { useLocation, useSearchParams } from "react-router-dom";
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
import { type DraftStatus, UnsavedChanges, useDraftStatus } from "./unsavedChanges";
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
  const trigger = useRef<HTMLButtonElement>(null);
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
    onSuccess: () => {
      setOpen(false);
      const refreshing = refresh();
      done?.();
      return refreshing;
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
          ref={trigger}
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
              onClick={() => {
                setOpen(false);
                trigger.current?.focus();
              }}
            />
          </HStack>
        </Form>
      ) : null}
    </VStack>
  );
}

// TeamUpdate strips Unicode White_Space, which differs from JS trim().
function teamValue(value: string) {
  return value.replace(/^\p{White_Space}+|\p{White_Space}+$/gu, "");
}

function teamChange(original: string, saved: string) {
  const label = (value: string) => value ? `“${value}”` : "Empty";
  return original !== saved ? `Original: ${label(original)} · Saved: ${label(saved)}` : undefined;
}

function teamUpdateKey(accountId: string, teamId: string | null) {
  return ["save-team-details", accountId, teamId];
}

function teamAccessDenied(error: unknown) {
  return error instanceof APIError && [401, 403, 404].includes(error.status);
}

function TeamEditor({
  team,
  tab,
  done,
  nameInput,
  reportDraft,
}: {
  team?: Team;
  tab?: string;
  done: (status: "saved") => void;
  nameInput?: RefObject<HTMLInputElement | null>;
  reportDraft?: (status: DraftStatus) => void;
}) {
  const refresh = useTeamRefresh();
  const { current, teamQuery, applyTeamUpdate } = useScope();
  const size = useMediaQuery("(pointer: coarse)") ? "lg" : "md";
  const [edit, setEdit] = useState<{
    tab?: string;
    base?: Team;
    name: string;
    description: string;
  } | null>(null);
  const base = edit?.base ?? team;
  const { name, description } = edit ?? team ?? { name: "", description: "" };
  const nameChanged = !base || teamValue(name) !== teamValue(base.name);
  const descriptionChanged = !base || teamValue(description) !== teamValue(base.description);
  const dirty = nameChanged || descriptionChanged;
  const conflict = team && base && team.revision !== base.revision;
  const save = useMutation({
    mutationKey: team ? teamUpdateKey(current.id, String(team.id)) : undefined,
    networkMode: team ? "always" : "online",
    retry: false,
    mutationFn: ({ base, name, description }: NonNullable<typeof edit>) =>
      base
        ? write<Team>(`/api/teams/${base.id}`, "PATCH", {
            name,
            description,
            reason: "Team updated",
            expected_revision: base.revision,
          } satisfies components["schemas"]["TeamUpdate"], AbortSignal.timeout(30_000))
        : write<Team>("/api/teams", "POST", {
            name,
            description,
            reason: "Team created",
          } satisfies components["schemas"]["NewTeam"]),
    onSuccess: (saved) => {
      if (!team) return refresh();
      applyTeamUpdate(saved);
      void refresh();
    },
    onError: (error) => {
      if (team && teamAccessDenied(error)) void refresh();
    },
  });
  useLayoutEffect(() => {
    if (!edit || edit.tab === tab) return;
    setEdit(null);
    // Discard the draft's rejection, but keep pending or unconfirmed saves visible.
    if (save.error && !isTemporaryFailure(save.error)) save.reset();
  }, [edit, tab, save.error, save.reset]);
  useDraftStatus(reportDraft, save.isPending ? "saving" : dirty ? "editing" : null);
  const canSave = dirty && !conflict && !save.isPending;
  const rejection =
    save.variables !== edit && save.error instanceof APIError && [409, 422].includes(save.error.status)
      ? "The previous team details were rejected."
      : save.error?.message;
  function reconcile(next: typeof edit) {
    setEdit(next);
    save.reset();
    nameInput?.current?.focus();
  }
  return (
    <Form
      onBlur={(event) => {
        // Do not accept a new revision between keystrokes while a field
        // briefly matches its original value.
        if (!dirty && !event.currentTarget.contains(event.relatedTarget)) setEdit(null);
      }}
      onSubmit={(event) => {
        event.preventDefault();
        if (!canSave || !edit) return;
        save.mutate(edit, {
          onSuccess: () => done("saved"),
          onError: (error) => {
            if (!team) return;
            if (isTemporaryFailure(error) || (error instanceof APIError && error.status === 409)) {
              void teamQuery.refetch();
            }
          },
        });
      }}
    >
      <Grid gap={4} columns={{ minWidth: 240, max: 4, repeat: "fit" }}>
        <TextInput
          label="Team name"
          size={size}
          description={
            conflict ? teamChange(base.name, team.name) : undefined
          }
          ref={nameInput}
          hasAutoFocus={!team}
          isRequired={true}
          isReadOnly={save.isPending}
          value={name}
          onChange={(value) => setEdit({ tab, base, name: value, description })}
          {...({
            required: true,
            maxLength: 80,
          } satisfies InputHTMLAttributes<HTMLInputElement>)}
        />

        <TextInput
          label="Description"
          size={size}
          description={
            conflict ? teamChange(base.description, team.description) : undefined
          }
          isReadOnly={save.isPending}
          value={description}
          onChange={(value) => setEdit({ tab, base, name, description: value })}
          {...({
            maxLength: 500,
          } satisfies InputHTMLAttributes<HTMLInputElement>)}
        />
      </Grid>

      {conflict && !save.isPending ? (
        <>
          <Banner
            status="warning"
            title="This team was updated"
            description="Keep the fields you edited or use the saved details. Review your choice before saving."
          />
          <HStack gap={3} wrap="wrap">
            <Button
              type="button"
              label="Keep my team edits"
              size={size}
              variant="secondary"
              isDisabled={!dirty}
              onClick={() =>
                reconcile({
                  tab,
                  base: team,
                  name: nameChanged ? name : team.name,
                  description: descriptionChanged ? description : team.description,
                })
              }
            />
            <Button
              type="button"
              label="Use saved details"
              size={size}
              variant="secondary"
              onClick={() => reconcile(null)}
            />
          </HStack>
        </>
      ) : team && save.error instanceof APIError && save.error.status === 409 ? (
        <Banner
          status="warning"
          title="Team details not saved"
          description={rejection}
        />
      ) : team && save.isError && isTemporaryFailure(save.error) ? (
        <Banner
          status="warning"
          title="Could not confirm the team update"
          description="It may still complete. Check the saved details before trying again."
        />
      ) : save.isError ? (
        <Text as="p" role="alert">
          {rejection}
        </Text>
      ) : null}
      <HStack gap={3} wrap="wrap" align="center">
        <Button
          label={save.isPending ? "Saving…" : team ? "Save team" : "Create team"}
          size={size}
          variant="primary"
          type="submit"
          isDisabled={!canSave}
        />
      </HStack>
    </Form>
  );
}

type MoveTracker = ReturnType<typeof useInterruptedMoves>;

function usePageMoves(tracker: MoveTracker, key: string) {
  // A tab or team role can change and then return to the same value.
  // An old confirmation cannot be reused, even if the list stayed mounted.
  const view = useMemo(() => Symbol(key), [key]);
  return { view, interruptedMoves: tracker?.(view) };
}

export function TeamsPage({ interruptedMoves: tracker }: { interruptedMoves: MoveTracker }) {
  const scope = useScope();
  const { view, interruptedMoves } = usePageMoves(tracker, `${scope.directoryKey}:${scope.team?.role ?? ""}`);
  const recheck = interruptedMoves?.rechecks[0];
  const location = useLocation();
  const restored = useRef<typeof location | null>(null);
  const heading = useRef<HTMLHeadingElement>(null);
  const directoryTable = useRef<HTMLTableElement>(null);
  const visit = scope.directoryFocus;
  useLayoutEffect(() => () => {
    // Keep a deliberate focus move across a replacement of this account's list.
    const active = document.activeElement;
    if (!active || active === document.body) return;
    if (active === heading.current) visit.current = "heading";
    else visit.current = active.id.startsWith("team-link-") ? { link: active.id } : "other";
  }, [visit]);
  // A later poll can remove the focused row long after Back has settled.
  const trackRow = useCallback((row: HTMLDivElement | null) => {
    if (!row) return;
    return () => {
      if (row.contains(document.activeElement)) heading.current?.focus();
    };
  }, []);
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
  const [selection, setSelection] = useState<{ repo: number; team: number; view: symbol } | null>(null);
  const targetTeam = selection?.view === view && selection.repo === assignRepository ? selection.team : null;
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
    return scope.directoryRole(team) === "maintainer" ? "Maintainer" : "Viewer";
  }
  function teamLink(team: Team, target: "name" | "requests") {
    const requests = target === "requests";
    return (
      <Link
        id={requests ? undefined : `team-link-${team.id}`}
        to={`/teams/${team.id}?team_id=${team.id}${requests ? "&tab=requests" : ""}`}
        onClick={(event) => {
          if (event.defaultPrevented || event.button !== 0 ||
              event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
          scope.rememberTeam(String(team.id));
        }}
      >
        <HStack as="span" vAlign="center" minHeight={compact ? 44 : undefined}>
          {requests ? (
            compact ? `Pending requests (${team.pending_requests})` : team.pending_requests
          ) : (
            <Text wordBreak="break-word" weight={compact ? "semibold" : undefined}>{team.name}</Text>
          )}
        </HStack>
      </Link>
    );
  }
  const teamColumns: TableColumn<TeamPage["items"][number]>[] = [
    {
      key: "name",
      header: "Team",
      width: proportional(2, { minWidth: 220 }),
      renderCell: (team) => (
        <HStack gap={3} wrap="wrap" hAlign="between" vAlign="start">
          <VStack gap={1} ref={trackRow}>
            {teamLink(team, "name")}
            {compact && (
              <>
                <HStack gap={2} vAlign="center" wrap="wrap">
                  <Text type="supporting">Your access</Text>
                  <Text type="supporting" color="primary" weight="semibold">{access(team)}</Text>
                </HStack>
                <Text type="supporting">
                  {team.repository_count}{" "}
                  {team.repository_count === 1 ? "repository" : "repositories"} ·{" "}
                  {team.member_count}{" "}
                  {team.member_count === 1 ? "member" : "members"}
                </Text>
                {team.pending_requests > 0 && teamLink(team, "requests")}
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
                setSelection({ repo: assignRepository, team: team.id, view });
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
        team.pending_requests ? teamLink(team, "requests") : "0",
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
    queryKey: ["teams", "list", search, after, "scoped", scope.directoryKey],
    queryFn: ({ signal }) => {
      const request = AbortSignal.any([signal, AbortSignal.timeout(15_000)]);
      const params = new URLSearchParams({ search, after_id: after });
      return read<TeamPage>(`/api/teams?${params}`, request).catch(error => {
        if (request.reason?.name === "TimeoutError")
          throw new Error("The team list took too long to load.");
        if (error instanceof APIError && error.status >= 500)
          throw new APIError(error.status, "The team list is temporarily unavailable.");
        throw error;
      });
    },
  });
  useEffect(() => {
    document.title = "Review Agent · Teams";
  }, []);
  useLayoutEffect(() => {
    if (restored.current === location || query.isPending) return;
    const teamId = scope.returnTeamId();
    if (!teamId) return;
    if (visit.current === "other") return;
    const target = visit.current === "heading"
      ? heading.current
      : document.getElementById(visit.current?.link ?? `team-link-${teamId}`);
    // Once a row is available, a refresh must not replay this visit's focus.
    if (target || (query.isSuccess && !query.isFetching)) restored.current = location;
    // Let a user who started searching during a slow return keep the keyboard.
    if (document.activeElement !== document.body && document.activeElement !== heading.current) return;
    // The request link may have disappeared after approval. Prefer the team name.
    (target ?? heading.current)?.focus();
  }, [location, visit, query.isPending, query.isSuccess, query.isFetching, scope.returnTeamId]);
  // The compact layout can move the focused row after the list first renders.
  useLayoutEffect(() => {
    const active = document.activeElement;
    if (active && directoryTable.current?.contains(active))
      active.scrollIntoView({ block: "nearest", inline: "nearest" });
  }, [compact]);
  return (
    <>
      <HStack gap={3} wrap="wrap" vAlign="center" hAlign="between">
        <VStack gap={3}>
          <Heading level={1} tabIndex={-1} ref={heading}>Teams</Heading>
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
              href="/repositories?team_id="
              as={ScopedAnchor}
            />
          </HStack>
        </Banner>
      ) : null}
      {query.data?.items.length ? (
        <VStack gap={4} ref={ref}>
          <Table
            ref={directoryTable}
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

// Entering an address can also update someone on another page.
const emptyMembership = { email: "", role: "" } as const;

function Members({ team, maintain }: { team: Team; maintain: boolean }) {
  const scope = useScope();
  const refresh = useTeamRefresh();
  const [offset, setOffset] = useState(0);
  const emailField = useRef<HTMLInputElement>(null);
  type Member = TeamMemberPage["items"][number];
  const [draft, setDraft] = useState<{
    email: string;
    role: TeamRole | "";
    selected?: Member & { offset: number };
  }>(emptyMembership);
  const { email, role, selected } = draft;
  const unchanged = selected?.role === role;
  /** Null until someone touches the disclosure, so it can open itself for a
   *  team with nobody in it and close once the list has something to show. */
  const [addOpen, setAddOpen] = useState<boolean | null>(null);
  const focusEmailOnOpen = useRef(false);
  useLayoutEffect(() => {
    if (addOpen && focusEmailOnOpen.current) {
      focusEmailOnOpen.current = false;
      emailField.current?.focus();
    }
  }, [addOpen]);
  const query = useQuery({
    queryKey: ["team-members", team.id, offset, "scoped", scope.key],
    queryFn: ({ signal }) =>
      read<TeamMemberPage>(
        `/api/teams/${team.id}/members?offset=${offset}`,
        signal,
      ),
  });
  const { compact, ref } = useTableLayout(maintain ? 720 : 560);
  function prefill(member: Member, draftRole: TeamRole | "" = member.role) {
    setDraft({ email: member.email, role: draftRole, selected: { ...member, offset } });
  }
  if (selected && query.isSuccess && !query.isFetching) {
    const current = query.data.items.find(row => row.user_id === selected.user_id);
    // Refresh the role and its baseline together. A poll must never enable Save.
    if (current && current.role !== selected.role) prefill(current);
    // Follow this account across pages and address changes without losing the draft role.
    else if (current && (offset !== selected.offset || current.email !== email)) prefill(current, role);
    // A missing row on another page says nothing about the selected member.
    const wholeTeam = offset === 0 && query.data.next_offset === null;
    if (!current && (offset === selected.offset || wholeTeam))
      setDraft(emptyMembership);
  }
  function memberRole(member: Member) {
    const label = member.role === "maintainer" ? "Maintainer" : "Viewer";
    if (!maintain) return label;
    return (
      <Button
        label={label}
        isDisabled={save.isPending}
        tooltip={`Change ${member.email}'s role`}
        onClick={() => {
          save.reset();
          prefill(member);
          // A later frame can steal focus back after Tab reaches the role picker.
          if (addOpen) emailField.current?.focus();
          else {
            focusEmailOnOpen.current = true;
            setAddOpen(true);
          }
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
        done={() => setDraft(latest =>
          latest.selected?.user_id === member.user_id ? emptyMembership : latest
        )}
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
    mutationFn: (member: { email: string; role: TeamRole }) =>
      write(`/api/teams/${team.id}/members`, "PUT", {
        ...member,
        reason: "Team membership updated",
      } satisfies components["schemas"]["TeamMemberUpdate"]),
    onSuccess: async () => {
      setDraft(emptyMembership);
      await refresh();
    },
  });
  const canSave = !!email.trim() && role !== "" && !unchanged && !save.isPending;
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
                if (canSave) save.mutate({ email, role });
              }}
            >
              <Grid gap={4} columns={{ minWidth: 240, max: 4, repeat: "fit" }}>
                <VStack gap={2}>
                  <TextInput
                    ref={emailField}
                    isDisabled={save.isPending}
                    label={selected ? "Account email (read-only)" : "Account email"}
                    type="email"
                    isReadOnly={!!selected}
                    isRequired={!selected}
                    value={email}
                    onChange={(value) => {
                      save.reset();
                      setDraft({ ...emptyMembership, email: value });
                    }}
                    {...({
                      required: !selected,
                      maxLength: 320,
                    } satisfies InputHTMLAttributes<HTMLInputElement>)}
                  />
                  {!selected && <Text color="secondary">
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
                  </Text>}
                </VStack>
                <Selector
                  label="Team role"
                  placeholder="Choose a role"
                  isRequired
                  isDisabled={!email.trim() || save.isPending}
                  presentation="adaptive"
                  options={[
                    { value: "viewer", label: "Viewer" },
                    { value: "maintainer", label: "Maintainer" },
                  ]}
                  value={role}
                  onChange={(value) => {
                    save.reset();
                    setDraft({ ...draft, role: value as TeamRole });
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
                  isDisabled={!canSave}
                />
                {selected && (
                  <Button
                    label="Choose another account"
                    type="button"
                    variant="secondary"
                    isDisabled={save.isPending}
                    onClick={() => {
                      save.reset();
                      setDraft(emptyMembership);
                      emailField.current?.focus();
                    }}
                  />
                )}
                {unchanged && <Text color="secondary">Choose a different role to save.</Text>}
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
          {maintain && <Text>Select a member's role to edit it.</Text>}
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
        <Empty title={offset ? "No members on this page" : "No members yet"}>
          {offset
            ? "Choose Previous to return to the member list."
            : maintain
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
  interruptedMoves: ReturnType<typeof usePageMoves>["interruptedMoves"];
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
  const { compact, ref, textScale } = useTableLayout(admin ? 900 : 700);
  const table = useRef<HTMLTableElement>(null);
  useLayoutEffect(() => {
    const active = document.activeElement;
    if (active instanceof HTMLElement && table.current?.contains(active) && active.matches(":focus-visible")) {
      active.scrollIntoView({ block: "nearest", inline: "nearest" });
    }
  }, [compact]);
  const reviewState = (repo: TeamRepository) => repo.enabled ? "Enabled" : "Disabled";
  const githubAccess = (repo: TeamRepository) => repo.access?.replaceAll("_", " ") ?? "Not granted";
  function identity(repo: TeamRepository) {
    return (
      <VStack gap={2}>
        <Link to={`/history?repository=${encodeURIComponent(repo.repository)}&team_id=${team.id}`}>
          <Text weight="medium" wordBreak="break-word">{repo.repository}</Text>
        </Link>
        <Text color="secondary" type="supporting">Assigned {time(repo.assigned_at)}</Text>
        {compact && (
          <MetadataList label={{ position: textScale > 1.25 ? "top" : "start" }}>
            <MetadataListItem label="Review Agent">{reviewState(repo)}</MetadataListItem>
            <MetadataListItem label="GitHub access">{githubAccess(repo)}</MetadataListItem>
            <MetadataListItem label="Profile">
              <Text wordBreak="break-word">{repo.profile ?? "—"}</Text>
            </MetadataListItem>
          </MetadataList>
        )}
        <Link to={`/repositories?documentation_repository=${repo.repository_id}&team_id=${team.id}`}>Documentation settings</Link>
        <Link to={`/repositories?review_requesters_repository=${repo.repository_id}&team_id=${team.id}`}>Who can request reviews</Link>
      </VStack>
    );
  }
  function actions(repo: TeamRepository) {
    return (
      <VStack gap={1} hAlign="start">
        {moving?.repository_id === repo.repository_id ? (
          <Text type="supporting">{checking ? "Check the earlier move above" :
            destination ? "Confirm the move above" : "Choose a destination above"}</Text>
        ) : (
          <Button
            label="Move to team"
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
    );
  }
  // Keep links and confirmations in the same cell when the panel changes width.
  const repositoryColumn: TableColumn<TeamRepository> = {
    key: "repository",
    header: "Repository",
    width: compact ? proportional(1) : proportional(2, { minWidth: admin ? 460 : 260 }),
    renderCell: (repo) => (
      <Grid columns={admin && !compact ? 2 : 1} gap={3} align="start">
        {identity(repo)}
        {admin && actions(repo)}
      </Grid>
    ),
  };
  const scaledWidth = (width: number) => pixel(Math.ceil(width * textScale));
  const repositoryColumns: TableColumn<TeamRepository>[] = compact ? [repositoryColumn] : [
    repositoryColumn,
    { key: "enabled", header: "Review Agent", width: scaledWidth(120), renderCell: reviewState },
    { key: "access", header: "GitHub access", width: scaledWidth(140), renderCell: githubAccess },
    { key: "profile", header: "Profile", width: scaledWidth(144), renderCell: (repo) => repo.profile ?? "—" },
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
          ref={ref}
          role="region"
          aria-label="Team repositories"
        >
          <Table
            ref={table}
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
                href="/repositories?team_id="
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
  const tab = teamTab(params, scope.current.role);
  const { interruptedMoves } = usePageMoves(tracker, tab);
  const [editor, setEditor] = useState<"open" | "saved" | "checking" | "denied" | null>(null);
  const client = useQueryClient();
  const cache = client.getQueryCache();
  // A visit to another team or an access revision change remounts this page.
  const update = useMutationState({
    filters: { mutationKey: teamUpdateKey(scope.current.id, scope.teamId), exact: true },
    select: ({ state, mutationId }) => ({
      pending: state.status === "pending",
      denial: teamAccessDenied(state.error) ? mutationId : null,
    }),
  }).at(-1);
  const checking = editor === "checking";
  function retryAccess() {
    void client.invalidateQueries({ queryKey: ["me"], exact: true }, { cancelRefetch: true });
    void client.invalidateQueries({ queryKey: scope.teamKey, exact: true }, { cancelRefetch: true });
  }
  useLayoutEffect(() => {
    if (!checking && update?.denial == null) return;
    // Invalidation survives paused or failed reads. Resetting either query
    // would discard a sibling policy draft even if access is unchanged.
    const account = cache.find({ queryKey: ["me"] });
    const team = cache.find({ queryKey: scope.teamKey });
    const verified = () => account?.state.isInvalidated === false && team?.state.isInvalidated === false;
    if (verified()) {
      // A completed check from an earlier visit should not reopen its notice.
      setEditor((previous) => previous === "open" || previous === "checking" ? "denied" : previous);
      return;
    }
    if (!checking) {
      setEditor("checking");
      return;
    }
    return cache.subscribe(() => {
      if (verified()) setEditor("denied");
    });
  }, [checking, update?.denial, cache, scope.teamKey]);
  const editing = editor === "open";
  const [details, setDetails] = useState<DraftStatus>(null);
  const [policy, setPolicy] = useState<DraftStatus>(null);
  const editButton = useRef<HTMLButtonElement>(null);
  const nameInput = useRef<HTMLInputElement>(null);
  useLayoutEffect(() => {
    if (editing) nameInput.current?.focus();
    else if (editor && document.activeElement === document.body)
      editButton.current?.focus();
  }, [editor, editing]);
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
          {(details || policy) && (
            <UnsavedChanges
              title={
                details && policy
                  ? "Discard changes to team details and model policy?"
                  : details
                    ? "Discard your edits to this team?"
                    : "Discard model policy changes?"
              }
              pending={details === "saving" || policy === "saving"}
            />
          )}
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
              {isAdmin(scope.current.role) && !checking ? (
                <Button
                  ref={editButton}
                  label={
                    !editing ? "Edit details" : details ? "Discard team edits" : "Close details"
                  }
                  variant={editing ? "secondary" : "ghost"}
                  isDisabled={editor === null ? update?.pending : editing && details === "saving"}
                  aria-expanded={editing}
                  onClick={() => setEditor(editing ? null : "open")}
                />
              ) : null}
            </HStack>
            {(editor === "denied" || checking) && (
              <Banner
                status="error"
                title="Team details not saved"
                description={checking
                  ? "Your team edits were discarded. Editing stays locked until your account and team access are confirmed."
                  : "Access was denied. Your team edits were discarded."}
                collapsible={false}
                endContent={checking &&
                  <Button label="Retry access check" variant="secondary" onClick={retryAccess} />
                }
              />
            )}
            {editing && isAdmin(scope.current.role) ? (
              <TeamEditor
                tab={tab}
                team={team}
                nameInput={nameInput}
                reportDraft={setDetails}
                done={setEditor}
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
            <TeamModels
              key={`${team.id}:${scope.key}`}
              team={team}
              maintain={maintain}
              reportDraft={setPolicy}
            />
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
