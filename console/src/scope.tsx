import { Button } from "@astryxdesign/core/Button";
import { Center } from "@astryxdesign/core/Center";
import { ComplexSelector } from "@astryxdesign/core/ComplexSelector";
import { EmptyState } from "@astryxdesign/core/EmptyState";
import { VStack } from "@astryxdesign/core/Layout";
import { Link as AstryxLink } from "@astryxdesign/core/Link";
import { List, ListItem } from "@astryxdesign/core/List";
import { Text } from "@astryxdesign/core/Text";
import { TextInput } from "@astryxdesign/core/TextInput";
import type { UseQueryResult } from "@tanstack/react-query";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import type { ComponentProps, InputHTMLAttributes, ReactNode, RefObject } from "react";
import { createContext, createRef, useContext, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import type { To } from "react-router-dom";
import {
  Link,
  createPath,
  parsePath,
  useLocation,
  useMatch,
  useNavigate,
  useNavigationType,
} from "react-router-dom";
import type { Account, Team, TeamPage } from "./api";
import { APIError, isTemporaryFailure, read } from "./api";
import { Empty, Freshness } from "./ui";

export const roleLabels: Record<Account["role"], string> = {
  owner: "Owner",
  admin: "Admin",
  viewer: "Global viewer",
  member: "Member",
};
export const isAdmin = (role: Account["role"]) =>
  role === "owner" || role === "admin";

type DirectoryFocus = { link: string } | "heading" | "other";

interface Scope {
  current: Account;
  allTeamsLabel: string;
  teamId: string | null;
  team: Team | undefined;
  teamKey: readonly (string | null)[];
  directoryRole: (team: Team) => Team["role"];
  teamQuery: UseQueryResult<Team | null>;
  applyTeamUpdate: (saved: Team) => void;
  teams: TeamPage | undefined;
  key: string;
  directoryKey: string;
  directoryFocus: RefObject<DirectoryFocus | null>;
  rememberTeam: (id: string) => void;
  returnTeamId: () => string | undefined;
  path: (path: string) => string;
}
const ScopeContext = createContext<Scope | null>(null);
export function useScope() {
  const scope = useContext(ScopeContext);
  if (!scope) throw new Error("Console scope is required");
  return scope;
}

// The API returns decimal IDs. Share one cache entry for URLs such as
// /history/024 and /history/24 without rounding IDs through Number.
export function routeIdKey(id: string | undefined) {
  return id && /^\d+$/.test(id) ? id.replace(/^0+(?=\d)/, "") : id;
}

/** Preserve the viewing context across console pages, while keeping page filters local. */
export function contextualTo(to: To, search: string): To {
  if (typeof to === "string" && /^(?:[a-z][a-z0-9+.-]*:|\/\/)/i.test(to))
    return to;
  const target = typeof to === "string" ? parsePath(to) : to;
  const params = new URLSearchParams(target.search);
  const current = new URLSearchParams(search);
  const inheritPeriod = !["days", "start", "end"].some((key) =>
    params.has(key),
  );
  const period =
    current.has("start") || current.has("end") ? ["start", "end"] : ["days"];
  for (const name of ["team_id", ...(inheritPeriod ? period : []), "purpose"]) {
    const value = current.get(name);
    if (value && !params.has(name)) params.set(name, value);
  }
  // An explicitly empty filter selects all teams or all review purposes.
  if (params.get("team_id") === "") params.delete("team_id");
  if (params.get("purpose") === "") params.delete("purpose");
  return { ...target, search: params.size ? `?${params}` : "" };
}
export function ScopedLink({
  to,
  ...props
}: Omit<ComponentProps<typeof Link>, "color" | "type">) {
  const { children, ...linkProps } = props;
  return (
    <AstryxLink
      as={ScopedAnchor}
      href={typeof to === "string" ? to : createPath(to)}
      {...linkProps}
    >
      {children}
    </AstryxLink>
  );
}
/** Adapt Astryx's anchor contract to the router while retaining viewing context. */
export function ScopedAnchor({ href = "/", ...props }: ComponentProps<"a">) {
  const { search } = useLocation();
  // Astryx supplies a `to` alongside `href`; the scoped destination owns it.
  return <Link {...props} to={contextualTo(href, search)} />;
}

export function teamIdFromPath(pathname: string) {
  return /^\/teams\/([1-9]\d{0,18})$/.exec(pathname)?.[1] ?? null;
}

export function teamTab(params: URLSearchParams, role: Account["role"]) {
  const tab = params.get("tab");
  if (tab === "audit" && isAdmin(role)) return tab;
  return tab === "members" || tab === "models" || tab === "documentation" || tab === "requests"
    ? tab
    : "repositories";
}

const teamSelectorKey = (identity: string) => ["teams", "selector", identity] as const;

function teamDetailKey(id: string | null, identity: string) {
  return ["team", id, identity] as const;
}

export function ScopeProvider({
  current,
  children,
}: {
  current: Account;
  children: ReactNode;
}) {
  const { pathname, search, key: historyKey, state } = useLocation();
  const navigate = useNavigate();
  const client = useQueryClient();
  const requestedTeamId = new URLSearchParams(search).get("team_id");
  const routeTeamId = teamIdFromPath(pathname);
  const account = `${current.id}:${current.role}`;
  const identity = `${account}:${current.access_revision}`;
  const teams = useQuery({
    queryKey: teamSelectorKey(identity),
    queryFn: ({ signal }) =>
      read<TeamPage>("/api/teams?limit=100", AbortSignal.any([signal, AbortSignal.timeout(15_000)])),
    retry: false,
  });
  const onlyTeam =
    current.role === "member" && teams.data?.total === 1
      ? teams.data.items[0]
      : undefined;
  const teamId =
    routeTeamId ?? requestedTeamId ?? (onlyTeam ? String(onlyTeam.id) : null);
  const valid = teamId === null || /^[1-9]\d{0,18}$/.test(teamId);
  const teamKey = useMemo(() => teamDetailKey(teamId, identity), [teamId, identity]);
  const selected = useQuery<Team | null>({
    queryKey: teamKey,
    queryFn: ({ signal }) => read<Team>(`/api/teams/${teamId}`, AbortSignal.any([signal, AbortSignal.timeout(15_000)])),
    enabled: valid && teamId !== null,
    retry: false,
  });
  const denied =
    !valid || selected.data === null ||
    (selected.error instanceof APIError &&
      [401, 403, 404, 422].includes(selected.error.status));
  const selection = `${identity}:${teamId ?? "all"}`;
  const key = `${selection}:${selected.data?.role ?? ""}`;
  // The list uses account access, independent of the selected team's role.
  // Resolving a role must not discard the focused row or an active search.
  const memberDirectory = current.role === "member" && !denied;
  const directoryKey = memberDirectory ? identity : `${selection}:${denied ? "denied" : ""}`;
  const directory = !!useMatch("/teams");
  // An approval can change the admin's own revision. Only a focus hint survives.
  const entry = directory
    ? `${isAdmin(current.role) ? account : identity}:${denied}:${state?.directoryEntry ?? historyKey}`
    : null;
  const navigation = useNavigationType();
  // An account refresh can remount the list during one visit. A new trip
  // through history starts with the original team again.
  const directoryFocus = useMemo(() => createRef<DirectoryFocus>(), [entry]);
  const previousDirectory = useRef<string | null>(null);
  const directoryReturns = useRef(new Map<string, string>());
  useLayoutEffect(() => {
    const from = previousDirectory.current;
    previousDirectory.current = entry;
    // A new trip replaces the forward history, including its old focus target.
    if (from && from !== entry && navigation === "PUSH" && directoryReturns.current.get(from) !== routeTeamId)
      directoryReturns.current.delete(from);
  }, [entry, navigation, routeTeamId]);
  // A missing workspace invalidates list data, not an admin's create draft.
  const directoryPage = isAdmin(current.role) ? selection : directoryKey;
  // Only an explicit team switch can discard the same owner's settings draft.
  const pageKey = useMatch("/settings") && current.role === "owner"
    ? `settings:${current.id}:${requestedTeamId ?? "all"}`
    : directory ? directoryPage : key;
  useEffect(() => {
    // Cancel requests as well as discarding results after an access revision changes.
    const predicate = ({ queryKey }: { queryKey: readonly unknown[] }) => {
      if (!queryKey.includes("scoped")) return false;
      // On denial the list switches keys and reads the remaining teams afresh.
      if (queryKey[0] === "teams" && queryKey[1] === "list")
        return queryKey.at(-1) !== directoryKey;
      return denied || !queryKey.includes(key);
    };
    void client
      .cancelQueries({ predicate })
      .then(() => client.removeQueries({ predicate }));
  }, [client, key, directoryKey, denied]);
  useEffect(() => {
    const destination =
      routeTeamId ??
      (requestedTeamId === null && onlyTeam ? String(onlyTeam.id) : null);
    if (destination === null || destination === requestedTeamId) return;
    const params = new URLSearchParams(search);
    params.set("team_id", destination);
    // Adding a sole workspace preserves the directory visit, even during Back.
    navigate({ pathname, search: params.toString() }, {
      replace: true,
      state: directory ? { ...state, directoryEntry: historyKey } : undefined,
    });
  }, [pathname, routeTeamId, requestedTeamId, onlyTeam, search, directory, historyKey, state, navigate]);
  const path = (url: string) => {
    const target = new URL(url, "https://console.invalid");
    if (teamId !== null) target.searchParams.set("team_id", teamId);
    return `${target.pathname}${target.search}`;
  };
  const globalPage = [
    "/teams",
    "/repository-requests",
    "/audit",
    "/users",
    "/account",
    "/settings",
    "/operations",
    "/access",
  ].some((route) => pathname === route || pathname.startsWith(`${route}/`));
  const showDenied = denied && (routeTeamId !== null || !globalPage);
  // A stale sole membership can auto-select the denied team on return.
  // Refresh only for an explicit URL so the selector cannot trigger itself.
  const deniedTeamId = showDenied ? routeTeamId ?? requestedTeamId : null;
  useEffect(() => {
    if (deniedTeamId !== null && current.role === "member") {
      void client.resetQueries({ queryKey: teamSelectorKey(identity), exact: true });
    }
  }, [client, current.role, deniedTeamId, identity]);
  useLayoutEffect(() => {
    if (showDenied) document.title = "Review Agent · Team access is unavailable";
  }, [showDenied]);
  return (
    <ScopeContext
      value={{
        current,
        allTeamsLabel: current.role === "member" ? "All my teams" : "All teams",
        teamId,
        team: selected.data ?? undefined,
        teamKey,
        teamQuery: selected,
        directoryRole(team) {
          // Back can restore a fresh list that predates a visit to a team.
          const detail = client.getQueryData<Team | null>(teamDetailKey(String(team.id), identity));
          return detail && detail.revision > team.revision ? detail.role : team.role;
        },
        applyTeamUpdate(saved) {
          const current = client.getQueryState<Team | null>(teamKey);
          if (
            current?.data?.id === saved.id &&
            (!current.error || isTemporaryFailure(current.error)) &&
            current.data.revision < saved.revision
          ) {
            client.setQueryData(teamKey, saved);
          }
        },
        teams: teams.data,
        key,
        directoryKey,
        directoryFocus,
        // Back can happen before the detail route has even mounted.
        rememberTeam(id) {
          if (!entry) return;
          const targets = directoryReturns.current;
          targets.delete(entry);
          targets.set(entry, id);
          if (targets.size > 50) targets.delete(targets.keys().next().value!);
        },
        returnTeamId: () => entry && (navigation === "POP" || state?.directoryEntry)
          ? directoryReturns.current.get(entry)
          : undefined,
        path,
      }}
    >
      {showDenied ? (
        <main>
          <Center minHeight="100dvh" padding={6} role="status">
            <EmptyState
              headingLevel={1}
              title="Team access is unavailable"
              description="Your account can no longer open this team."
              actions={
                <Button
                  as={Link}
                  href="/teams"
                  label="Choose an available team"
                  size="lg"
                  variant="primary"
                />
              }
            />
          </Center>
        </main>
      ) : teamId && !selected.data && !globalPage ? (
        <main>
          <Center minHeight="100dvh" padding={6}>
            <Freshness query={selected} />
          </Center>
        </main>
      ) : current.role === "member" && !globalPage && !teams.data ? (
        <main>
          <Center minHeight="100dvh" padding={6}>
            <Freshness query={teams} />
          </Center>
        </main>
      ) : current.role === "member" &&
        !globalPage &&
        teams.data?.total === 0 ? (
        <main>
          <Center minHeight="100dvh" padding={6}>
            <Empty title="Your account is ready">
              Ask a platform administrator or team maintainer to add you to a
              team. <Link to="/account">Your account</Link>
            </Empty>
          </Center>
        </main>
      ) : (
        <div key={pageKey}>{children}</div>
      )}
    </ScopeContext>
  );
}

export function ScopeSelector() {
  const scope = useScope();
  const { teamId, team, teams, current } = scope;
  const { search } = useLocation();
  const navigate = useNavigate();
  const [open, setOpen] = useState(false);
  const [draft, setDraft] = useState("");
  const [term, setTerm] = useState("");
  const [after, setAfter] = useState(0);
  useEffect(() => {
    const timer = window.setTimeout(() => setTerm(draft.trim()), 200);
    return () => window.clearTimeout(timer);
  }, [draft]);
  const matches = useQuery({
    queryKey: ["teams", "picker", term, after, "scoped", scope.key],
    queryFn: ({ signal }) =>
      read<TeamPage>(
        `/api/teams?${new URLSearchParams({ search: term, after_id: String(after), limit: "20" })}`,
        signal,
      ),
    enabled: open && (term.length > 0 || after > 0),
  });
  const page = term || after ? matches.data : teams;
  const label = teamId
    ? (team?.name ?? "Team unavailable")
    : scope.allTeamsLabel;
  const select = (id: string) => {
    const params = new URLSearchParams();
    const currentParams = new URLSearchParams(search);
    for (const name of ["days", "start", "end", "purpose"]) {
      const value = currentParams.get(name);
      if (value) params.set(name, value);
    }
    if (id) params.set("team_id", id);
    navigate({ pathname: "/", search: params.toString() });
  };
  if (current.role === "member" && (!teams || teams.total <= 1)) {
    const onlyTeam = teams?.items[0];
    return onlyTeam ? (
      <VStack gap={1}>
        <Text type="supporting">Team workspace</Text>
        <Text weight="medium">{onlyTeam.name}</Text>
      </VStack>
    ) : null;
  }
  return (
    <ComplexSelector
      label={`Switch team · ${label}`}
      isLabelHidden
      value={teamId ?? ""}
      triggerLabel={label}
      width="100%"
      onChange={select}
      onOpenChange={(isOpen) => {
        setOpen(isOpen);
        if (isOpen) {
          setDraft("");
          setTerm("");
          setAfter(0);
        }
      }}
    >
      {(value, change, close) => (
        <VStack gap={3} width="min(320px, calc(100dvw - var(--spacing-8)))">
          <TextInput
            label={"Find a team"}
            id="team-picker-search"
            placeholder="Search teams…"
            value={draft}
            hasAutoFocus={true}
            onChange={(value) => {
              setDraft(value);
              setAfter(0);
            }}
            {...({
              maxLength: 80,
            } satisfies InputHTMLAttributes<HTMLInputElement>)}
          />

          {(term || after) && matches.isFetching ? (
            <Text role="status">Finding teams…</Text>
          ) : null}
          {(term || after) && matches.isError ? (
            <Freshness query={matches} />
          ) : null}
          <List aria-label="Available teams" density="compact">
            <ListItem
              label={scope.allTeamsLabel}
              description={
                current.role === "member"
                  ? "Combined team activity"
                  : "Platform view"
              }
              isSelected={value === ""}
              onClick={() => {
                change("");
                close();
              }}
            />
            {page?.items.map((item) => (
              <ListItem
                key={item.id}
                label={item.name}
                description={`${item.repository_count} repositories${item.role ? ` · ${item.role}` : ""}`}
                isSelected={String(item.id) === value}
                onClick={() => {
                  change(String(item.id));
                  close();
                }}
              />
            ))}
          </List>
          {page?.items.length === 0 ? (
            // An empty deployment is not a failed search. Saying "no matches"
            // when nothing was typed blames the reader for the empty list.
            <Text>
              {draft.trim()
                ? "No teams match this search."
                : "No teams yet. Create one from team management."}
            </Text>
          ) : null}
          {page?.next_after_id ? (
            <Button
              label="More teams"
              variant="ghost"
              onClick={() => setAfter(page.next_after_id ?? 0)}
            />
          ) : null}
          <AstryxLink as={ScopedAnchor} href="/teams" onClick={close}>
            {isAdmin(current.role) ? "Manage teams" : "Browse teams"}
          </AstryxLink>
        </VStack>
      )}
    </ComplexSelector>
  );
}
