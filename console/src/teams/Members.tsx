import { Banner } from "@astryxdesign/core/Banner";
import { Button } from "@astryxdesign/core/Button";
import { Collapsible } from "@astryxdesign/core/Collapsible";
import { Grid } from "@astryxdesign/core/Grid";
import { HStack, VStack } from "@astryxdesign/core/Layout";
import { Selector } from "@astryxdesign/core/Selector";
import { Table, pixel, proportional, type TableColumn } from "@astryxdesign/core/Table";
import { Heading, Text } from "@astryxdesign/core/Text";
import { TextInput } from "@astryxdesign/core/TextInput";
import { useIsMutating, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { type InputHTMLAttributes, useLayoutEffect, useRef, useState } from "react";
import { type Account, type Team, type TeamMemberPage, isTemporaryFailure, read, write } from "../api";
import type { components } from "../api.generated";
import { isAdmin, ScopedLink as Link, useScope } from "../scope";
import { ConfirmAction } from "../shared/ConfirmAction";
import { Empty, Form, Freshness } from "../ui";
import { useTableLayout } from "../useTableLayout";
import { teamAccessDenied } from "./TeamEditor";
import { useTeamRefresh } from "./useTeamRefresh";

type TeamRole = components["schemas"]["TeamRole"];

// Entering an address can also update someone on another page.
const emptyMembership = { email: "", role: "" } as const;

export function Members({ team, maintain }: { team: Team; maintain: boolean }) {
  const scope = useScope();
  const refresh = useTeamRefresh("membership");
  const client = useQueryClient();
  const [offset, setOffset] = useState(0);
  const membersKey = ["team-members", team.id, "scoped", scope.key];
  const pageKey = [...membersKey, offset];
  // A rejected save can replace the rows that own removal confirmations.
  const mutationKey = ["membership-write", scope.current.id, team.id];
  const writing = useIsMutating({ mutationKey }) > 0;
  const [removalError, setRemovalError] = useState<Error | null>(null);
  // Match the lifetime of the account and team. A refreshed team role
  // cannot confirm the platform account, even after a long visit elsewhere.
  const accessCheck = useQuery({
    queryKey: ["membership-access", ...scope.teamKey],
    gcTime: Infinity,
    enabled: false,
    retry: false,
    networkMode: "always",
    queryFn: async () => {
      // A missing account also returns 404. Keep unrelated drafts mounted.
      const keys = [["me"], scope.teamKey];
      await Promise.all([
        ...keys.map(queryKey => client.invalidateQueries({ queryKey, exact: true })),
        client.resetQueries({ queryKey: membersKey }),
      ]);
      return keys.every(key => client.getQueryState(key)?.isInvalidated === false) &&
        client.getQueryState(pageKey)?.status === "success";
    },
  });
  const checkAccess = () => accessCheck.refetch({ cancelRefetch: false });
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
    queryKey: pageKey,
    queryFn: ({ signal }) =>
      read<TeamMemberPage>(
        `/api/teams/${team.id}/members?offset=${offset}`,
        AbortSignal.any([signal, AbortSignal.timeout(15_000)]),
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
        mutationKey={mutationKey}
        canConfirm={!writing}
        path={`/api/teams/${team.id}/members/${member.user_id}/remove`}
        description={`Remove ${member.email} from ${team.name}. Their access through other teams is retained.`}
        onOpenChange={() => setRemovalError(null)}
        onError={error => {
          if (!teamAccessDenied(error)) return;
          // The access check unmounts the confirmation along with its row.
          setRemovalError(error);
          return checkAccess();
        }}
        onConfirmed={() => {
          setDraft(latest =>
            latest.selected?.user_id === member.user_id ? emptyMembership : latest
          );
          return refresh();
        }}
        danger
      />
    );
  }
  const access = (member: Member) =>
    member.active ? "Active" : "Account disabled";
  function account(member: Member) {
    return (
      <VStack gap={1}>
        <Text wordBreak="break-word">{member.email}</Text>
        {member.user_id === scope.current.id && (
          <Text color="secondary" type="supporting">You</Text>
        )}
      </VStack>
    );
  }
  // Keep the action cell mounted across resizes. ConfirmAction owns the
  // open confirmation, its focus target and any pending write.
  const membership: TableColumn<Member> = {
    key: "role",
    header: compact ? "Member" : maintain ? "Role and actions" : "Role",
    width: compact ? proportional(1, { minWidth: 200 }) : pixel(maintain ? 300 : 150),
    renderCell: (member) => (
      <VStack gap={2}>
        {compact && account(member)}
        {compact && <Text type="supporting">{access(member)}</Text>}
        <HStack gap={3} wrap="wrap" hAlign="between" vAlign="start">
          {memberRole(member)}
          {removeMember(member)}
        </HStack>
      </VStack>
    ),
  };
  const memberColumns: TableColumn<Member>[] = compact ? [membership] : [
    { key: "email", header: "Account", width: proportional(2, { minWidth: 240 }), renderCell: account },
    { key: "active", header: "Access", width: pixel(150), renderCell: access },
    membership,
  ];
  const save = useMutation({
    mutationKey,
    networkMode: "always",
    retry: false,
    mutationFn: (member: { email: string; role: TeamRole }) =>
      write(`/api/teams/${team.id}/members`, "PUT", {
        ...member,
        reason: "Team membership updated",
      } satisfies components["schemas"]["TeamMemberUpdate"], AbortSignal.timeout(30_000)),
    onError: error => {
      if (teamAccessDenied(error)) return checkAccess();
    },
    onSuccess: async () => {
      setRemovalError(null);
      setDraft(emptyMembership);
      await refresh();
    },
  });
  // The access query can finish before the parent renders the refreshed roles.
  // Never restore editing from that previous render, even for one frame.
  const current = client.getQueryData<Account | null>(["me"]);
  const refreshed = client.getQueryData<Team | null>(scope.teamKey);
  const awaitingScope = maintain && accessCheck.data === true && (
    current?.id !== scope.current.id || current.role !== scope.current.role ||
    current.access_revision !== scope.current.access_revision || refreshed?.role !== team.role
  );
  if (accessCheck.isFetching || awaitingScope)
    return <Text role="status">Checking team access…</Text>;
  if (accessCheck.isError || accessCheck.data === false) {
    return (
      <Banner
        status="error"
        title="Membership change not saved"
        description="Check your team access before managing members again."
        collapsible={false}
      >
        <Button label="Retry access check" variant="secondary" size="lg" onClick={checkAccess} />
      </Banner>
    );
  }
  const canSave = !!email.trim() && role !== "" && !unchanged && !writing;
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

              {save.isError && isTemporaryFailure(save.error) ? (
                <Banner
                  status="warning"
                  title="Could not confirm the membership change"
                  description="It may still complete. Check the member’s role before trying again."
                />
              ) : save.isError ? (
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
      {removalError && <Text as="p" role="alert">{removalError.message}</Text>}
      <Freshness query={query} />
      {query.data?.items.length ? (
        <VStack gap={4} ref={ref}>
          {maintain && <Text>Select a member's role to edit it.</Text>}
          <Table
            aria-label="Team members"
            data={query.data.items}
            columns={memberColumns}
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
            isDisabled={writing || !offset}
            onClick={() => setOffset(Math.max(0, offset - 50))}
          />
          <Button
            label={"Next"}
            variant="secondary"
            type="submit"
            isDisabled={writing || !query.data?.next_offset}
            onClick={() => setOffset(query.data?.next_offset ?? 0)}
          />
        </HStack>
      ) : null}
    </>
  );
}
