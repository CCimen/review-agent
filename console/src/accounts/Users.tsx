import { Button } from "@astryxdesign/core/Button";
import { Collapsible } from "@astryxdesign/core/Collapsible";
import { Grid } from "@astryxdesign/core/Grid";
import { HStack, VStack } from "@astryxdesign/core/Layout";
import { Section } from "@astryxdesign/core/Section";
import { Selector } from "@astryxdesign/core/Selector";
import { StatusDot } from "@astryxdesign/core/StatusDot";
import { Heading, Text } from "@astryxdesign/core/Text";
import { TextInput } from "@astryxdesign/core/TextInput";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { type InputHTMLAttributes, useEffect, useRef, useState } from "react";
import {
  type Account,
  type AccountPage,
  type AccountUpdate,
  type NewAccount,
  read,
  write,
} from "../api";
import { SettingsTabs } from "../layout/SettingsTabs";
import { RegistrationAccess } from "../registration";
import { isAdmin, roleLabels, ScopedLink as Link } from "../scope";
import { Form, Loading, Empty, Stat } from "../ui";

function roleOptions(current: Account["role"], existing?: Account["role"]) {
  return Object.entries(roleLabels)
    .filter(([value]) =>
      current === "owner" || value === "member" || value === "viewer" || value === existing
    )
    .map(([value, label]) => ({ value, label }));
}

export function Users({ current }: { current: Account }) {
  const client = useQueryClient();
  const [offset, setOffset] = useState(0);
  const [adding, setAdding] = useState(false);
  const addButton = useRef<HTMLButtonElement>(null);
  const [createdEmail, setCreatedEmail] = useState("");
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [role, setRole] = useState<NewAccount["role"]>("member");
  const [filter, setFilter] = useState("");
  const [view, setView] = useState("all");
  const query = useQuery({
    queryKey: ["users", offset],
    queryFn: ({ signal }) =>
      read<AccountPage>(`/api/users?offset=${offset}`, signal),
  });
  const create = useMutation({
    mutationFn: () =>
      write<Account>("/api/users", "POST", {
        email,
        password,
        role,
        reason: "Account created",
      } satisfies NewAccount),
    onSuccess: async (account) => {
      setEmail("");
      setPassword("");
      setRole("member");
      setAdding(false);
      setCreatedEmail(account.email);
      await client.invalidateQueries({ queryKey: ["users"] });
    },
  });
  const page = query.data?.items ?? [];
  const needle = filter.trim().toLowerCase();
  const visible = page.filter(
    (account) =>
      account.email.toLowerCase().includes(needle) &&
      (view === "all" ||
        (view === "disabled" ? !account.active : account.role === view)),
  );
  useEffect(() => {
    document.title = "Review Agent · Users";
  }, []);
  useEffect(() => {
    if (createdEmail && !create.isPending) addButton.current?.focus();
  }, [createdEmail, create.isPending]);
  return (
    <>
      <HStack gap={3} wrap="wrap" vAlign="center" hAlign="between">
        <VStack gap={3}>
          <Heading level={1}>Users &amp; roles</Heading>
          <Text as="p" color="secondary">
            Platform administration · Manage accounts and platform roles. An
            account belongs to a team from that team's page, not from here:
            open <Link to="/teams">Teams</Link> and add the account by email.
          </Text>
        </VStack>
        <Button
          label={String(adding ? "Cancel adding user" : "Add user")}
          variant={adding ? "secondary" : "primary"}
          ref={addButton}
          aria-expanded={adding}
          aria-controls="add-user"
          isDisabled={create.isPending}
          onClick={() => {
            setAdding((value) => !value);
            setPassword("");
            setCreatedEmail("");
            create.reset();
          }}
        />
      </HStack>
      <SettingsTabs />
      {current.role === "owner" && (
        <Collapsible trigger="Registration allowlist" defaultIsOpen={false}>
          <RegistrationAccess />
        </Collapsible>
      )}
      <Collapsible
        defaultIsOpen={false}
        trigger={
          <HStack gap={3} wrap="wrap" vAlign="center">
            What the roles allow
          </HStack>
        }
      >
        <VStack gap={4}>
          <Text as="p">
            <strong>Members</strong> receive access through their teams as
            viewers or maintainers. <strong>Global viewers</strong> can read
            review data across the deployment. <strong>Admins</strong>{" "}
            manage teams, repositories, and member accounts.{" "}
            <strong>Owners</strong> also manage privileged accounts,
            provider credentials, and platform settings.
          </Text>
        </VStack>
      </Collapsible>
      {createdEmail && (
        <Text as="p" role="status">
          Account created for {createdEmail}.
        </Text>
      )}
      {adding && (
        <Section variant="transparent" padding={0} maxWidth={760}>
          <Form
            id="add-user"
            onSubmit={(event) => {
              event.preventDefault();
              create.mutate();
            }}
          >
            <Heading level={2}>Add a user</Heading>
            <Grid
              gap={4}
              columns={{ minWidth: 240, max: 2, repeat: "fit" }}
            >
              <TextInput
                label={"Email address"}
                type="email"
                hasAutoFocus={true}
                isDisabled={create.isPending}
                isRequired={true}
                value={email}
                onChange={(value) => setEmail(value)}
                {...({
                  autoComplete: "off",
                  required: true,
                  maxLength: 320,
                } satisfies InputHTMLAttributes<HTMLInputElement>)}
              />

              <VStack gap={2}>
                <TextInput
                  label={"Initial password"}
                  type="password"
                  isDisabled={create.isPending}
                  isRequired={true}
                  value={password}
                  onChange={(value) => setPassword(value)}
                  {...({
                    autoComplete: "new-password",
                    required: true,
                    minLength: 15,
                    maxLength: 128,
                  } satisfies InputHTMLAttributes<HTMLInputElement>)}
                />
                <Text color="secondary">
                  15-128 characters. Share it privately with the user.
                </Text>
              </VStack>
              <Selector
                label={"Role"}
                options={roleOptions(current.role)}
                value={role}
                onChange={(value) => setRole(value as Account["role"])}
                isDisabled={create.isPending}
              />
            </Grid>

            {create.isError && (
              <Text as="p" role="alert">
                {create.error.message}
              </Text>
            )}
            <HStack>
              <Button
                label={String(
                  create.isPending ? "Adding user…" : "Add user",
                )}
                variant="primary"
                type="submit"
                isDisabled={create.isPending}
              />
            </HStack>
          </Form>
        </Section>
      )}
      {query.isPending && <Loading label="Loading users" rows={6} />}
      {query.isError && (
        <VStack gap={3} role="alert">
          <Text as="p">Could not load users.</Text>
          <Button
            label={"Retry"}
            variant="primary"
            type="submit"
            onClick={() => void query.refetch()}
          />
        </VStack>
      )}
      {query.data && (
        <>
          <Grid gap={4} columns={{ minWidth: 160, max: 6, repeat: "fit" }}>
            <Stat label="Accounts" value={query.data.total} />
            <Stat label="Admins" value={query.data.admin_count} />
            <Stat
              label="Members & viewers"
              value={query.data.total - query.data.admin_count}
            />
            <Stat label="Disabled" value={query.data.disabled_count} />
          </Grid>
          <Text as="p" color="secondary">
            Totals cover all accounts. Filters below apply to this page.
          </Text>
          <HStack gap={3} wrap="wrap" vAlign="center">
            <TextInput
              label={"Find a user"}
              id="user-filter"
              hasClear
              width={280}
              placeholder="name@example.com"
              value={filter}
              onChange={(value) => setFilter(value)}
              {...({
                maxLength: 320,
              } satisfies InputHTMLAttributes<HTMLInputElement>)}
            />

            <Selector
              label={"Show"}
              options={[
                { value: "all", label: "All accounts" },
                { value: "owner", label: "Owners" },
                { value: "admin", label: "Admins" },
                { value: "member", label: "Members" },
                { value: "viewer", label: "Global viewers" },
                { value: "disabled", label: "Disabled" },
              ]}
              value={view}
              onChange={(value) => setView(value)}
            />
          </HStack>
          <Text as="p" role="status">
            Showing {visible.length} of {page.length} account
            {page.length === 1 ? "" : "s"} on this page.
          </Text>
          {visible.length ? (
            <VStack gap={4}>
              {visible.map((account) => (
                <UserRow
                  key={account.id}
                  account={account}
                  current={current}
                />
              ))}
            </VStack>
          ) : (
            <Empty
              title={
                filter || view !== "all"
                  ? "No matching accounts"
                  : "No accounts on this page"
              }
            >
              {filter || view !== "all"
                ? "Clear the filter or change the role shown."
                : "Return to the first page to see this deployment's accounts."}
            </Empty>
          )}
        </>
      )}
      {(offset > 0 || query.data?.has_more) && (
        <HStack gap={3} wrap="wrap" vAlign="center" hAlign="between">
          <Button
            label={"Previous"}
            variant="secondary"
            type="submit"
            isDisabled={offset === 0}
            onClick={() => setOffset((value) => Math.max(0, value - 50))}
          />
          <Text>Page {Math.floor(offset / 50) + 1}</Text>
          <Button
            label={"Next"}
            variant="secondary"
            type="submit"
            isDisabled={!query.data?.has_more || offset >= 10000}
            onClick={() => setOffset((value) => value + 50)}
          />
        </HStack>
      )}
    </>
  );
}

function UserRow({
  account,
  current,
}: {
  account: Account;
  current: Account;
}) {
  const client = useQueryClient();
  const protectedAccount =
    current.role !== "owner" && isAdmin(account.role);
  const [role, setRole] = useState(account.role);
  const [active, setActive] = useState(account.active);
  const [password, setPassword] = useState("");
  const [armed, setArmed] = useState(false);
  const confirmButton = useRef<HTMLButtonElement>(null);
  const changed =
    role !== account.role || active !== account.active || password !== "";
  // Every field on this form is consequential, so a change is always reviewed
  // before it is applied. The list names what will happen, in the operator's
  // words rather than as a diff.
  const changes: string[] = [];
  if (role !== account.role)
    changes.push(
      `Change the role from ${roleLabels[account.role]} to ${roleLabels[role]}`,
    );
  if (active !== account.active)
    changes.push(active ? "Restore access" : "Disable access");
  if (password) changes.push("Replace the password");
  const self = account.id === current.id;
  const losesAdmin = self && isAdmin(account.role) && !isAdmin(role);
  const locksSelfOut = self && account.active && !active;
  // Editing the fields after arming invalidates what was reviewed.
  useEffect(() => {
    setArmed(false);
  }, [role, active, password]);
  useEffect(() => {
    if (armed) confirmButton.current?.focus();
  }, [armed]);
  const mutation = useMutation({
    mutationFn: () =>
      write<Account>(`/api/users/${account.id}`, "PATCH", {
        role,
        active,
        reason: "Account access updated",
        ...(password ? { password } : {}),
      } satisfies AccountUpdate),
    onSuccess: async () => {
      setPassword("");
      await client.invalidateQueries({ queryKey: ["users"] });
      if (account.id === current.id)
        await client.resetQueries({ queryKey: ["me"] });
    },
  });
  return (
    <Collapsible
      onOpenChange={(isOpen) => {
        if (isOpen && !mutation.isPending) {
          setRole(account.role);
          setActive(account.active);
          setPassword("");
          setArmed(false);
          mutation.reset();
        }
      }}
      defaultIsOpen={false}
      trigger={
        <HStack gap={3} wrap="wrap" vAlign="center">
          <Text>
            <strong>{account.email}</strong>
            {account.id === current.id && (
              <Text color="secondary" display="block" type="supporting">
                Your account
              </Text>
            )}
          </Text>
          <Text color="secondary">{roleLabels[account.role]}</Text>
          <HStack gap={2} vAlign="center">
            <StatusDot
              aria-hidden="true"
              variant={account.active ? "success" : "neutral"}
              label={account.active ? "Active" : "Disabled"}
            />
            <Text>{account.active ? "Active" : "Disabled"}</Text>
          </HStack>
          <Text type="supporting">
            {protectedAccount ? "View" : "Edit"}
          </Text>
        </HStack>
      }
    >
      <VStack gap={4} maxWidth={760}>
        <Form
          onSubmit={(event) => {
            event.preventDefault();
            if (changed && !protectedAccount && !mutation.isPending)
              setArmed(true);
          }}
        >
          {protectedAccount ? (
            <Text as="p">
              Only a platform owner can change this account.
            </Text>
          ) : null}
          <fieldset disabled={protectedAccount || mutation.isPending}>
            <VStack gap={4}>
              <Grid
                gap={4}
                columns={{ minWidth: 240, max: 2, repeat: "fit" }}
              >
                <Selector
                  label={"Role"}
                  options={roleOptions(current.role, account.role)}
                  value={role}
                  onChange={(value) => setRole(value as Account["role"])}
                  isDisabled={protectedAccount || mutation.isPending}
                />
                <Selector
                  label={"Access"}
                  options={[
                    { value: "true", label: "Active" },
                    { value: "false", label: "Disabled" },
                  ]}
                  value={String(active)}
                  onChange={(value) => setActive(value === "true")}
                  isDisabled={protectedAccount || mutation.isPending}
                />

                <TextInput
                  label={"Reset password"}
                  type="password"
                  isDisabled={mutation.isPending}
                  placeholder="Leave blank to keep it"
                  value={password}
                  onChange={(value) => setPassword(value)}
                  {...({
                    autoComplete: "new-password",
                    minLength: 15,
                    maxLength: 128,
                  } satisfies InputHTMLAttributes<HTMLInputElement>)}
                />
              </Grid>

              <Text as="p" color="secondary">
                Saving signs this account out on all devices. At least one
                active platform owner must remain, so the last one cannot be
                demoted or disabled.
              </Text>
              {mutation.isError && (
                <Text as="p" role="alert">
                  {mutation.error.message}
                </Text>
              )}
              {mutation.isSuccess && (
                <Text as="p" role="status">
                  Account updated.
                </Text>
              )}
              {armed ? (
                <VStack gap={3} role="group" aria-label="Confirm changes">
                  <Text as="p">
                    Apply these changes to <strong>{account.email}</strong>?
                  </Text>
                  <VStack as="ul" gap={3}>
                    {changes.map((change) => (
                      <li key={change}>{change}</li>
                    ))}
                    <li>Sign this account out on all devices</li>
                  </VStack>
                  {(losesAdmin || locksSelfOut) && (
                    <Text as="p">
                      {locksSelfOut
                        ? "This is your own account. You will be signed out and will not be able to sign back in."
                        : "This is your own account. You will lose administrator access, including this page."}
                    </Text>
                  )}
                  <HStack
                    gap={3}
                    wrap="wrap"
                    vAlign="center"
                    hAlign="between"
                  >
                    <Button
                      label={String(
                        mutation.isPending ? "Saving…" : "Save changes",
                      )}
                      variant="primary"
                      type="submit"
                      ref={confirmButton}
                      isDisabled={mutation.isPending}
                      onClick={() => mutation.mutate()}
                    />
                    <Button
                      label={"Keep editing"}
                      variant="secondary"
                      type="button"
                      isDisabled={mutation.isPending}
                      onClick={() => setArmed(false)}
                    />
                  </HStack>
                </VStack>
              ) : (
                <HStack>
                  <Button
                    label={"Review changes"}
                    variant="primary"
                    type="button"
                    isDisabled={mutation.isPending || !changed}
                    onClick={() => setArmed(true)}
                  />
                </HStack>
              )}
            </VStack>
          </fieldset>
        </Form>
      </VStack>
    </Collapsible>
  );
}
