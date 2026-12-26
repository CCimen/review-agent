import { AppShell } from "@astryxdesign/core/AppShell";
import { Badge } from "@astryxdesign/core/Badge";
import { Button } from "@astryxdesign/core/Button";
import { Dialog, DialogHeader } from "@astryxdesign/core/Dialog";
import { HStack, Layout, LayoutContent, VStack } from "@astryxdesign/core/Layout";
import { Link as AstryxLink } from "@astryxdesign/core/Link";
import { List, ListItem } from "@astryxdesign/core/List";
import { Section } from "@astryxdesign/core/Section";
import {
  SideNav,
  SideNavHeading,
  SideNavItem,
  SideNavSection,
  useSideNavCollapse,
  useSideNavRenderMode,
} from "@astryxdesign/core/SideNav";
import { Text } from "@astryxdesign/core/Text";
import { TextInput } from "@astryxdesign/core/TextInput";
import { useMediaQuery } from "@astryxdesign/core/hooks";
import { useQuery } from "@tanstack/react-query";
import {
  Activity,
  ChartColumn,
  BookOpen,
  Bot,
  Cable,
  FileClock,
  FileText,
  FolderGit2,
  GitPullRequest,
  HeartPulse,
  LogOut,
  Moon,
  Search,
  Settings,
  Sun,
  Users,
} from "lucide-react";
import { type ReactNode, useEffect, useRef, useState } from "react";
import { matchPath, useLocation, useNavigate } from "react-router-dom";
import { useOverview } from "../activityQueries";
import { type Account, type RepositoryPage, read } from "../api";
import {
  ScopeSelector,
  ScopedAnchor,
  contextualTo,
  isAdmin,
  roleLabels,
  useScope,
} from "../scope";
import { type ConfirmSignOut, SignOutGuard } from "../shared/signOutGuard";
import { number, useBuildInfo } from "../ui";

const sections = [
  { path: "/", label: "Activity", icon: Activity, group: "Workspace" },
  {
    path: "/repositories",
    label: "Repositories",
    icon: FolderGit2,
    group: "Workspace",
  },
  {
    path: "/documentation",
    label: "Documentation",
    icon: FileText,
    group: "Workspace",
  },
  {
    path: "/quality",
    label: "Review quality",
    icon: BookOpen,
    group: "Workspace",
  },
  { path: "/teams", detail: "/teams/:teamId", label: "Teams", icon: Users, group: "Workspace" },
  {
    path: "/usage",
    label: "Usage",
    icon: ChartColumn,
    group: "Administration",
    admin: true,
  },
  {
    path: "/model-connections",
    detail: "/model-connections/:connectionId",
    label: "Model connections",
    icon: Bot,
    group: "Administration",
  },
  {
    path: "/operations",
    label: "Health",
    icon: HeartPulse,
    group: "Administration",
    admin: true,
  },
  {
    path: "/audit",
    label: "Audit log",
    icon: FileClock,
    group: "Administration",
    admin: true,
  },
  {
    path: "/settings",
    label: "Settings",
    icon: Settings,
    group: "Administration",
    owner: true,
  },
  {
    path: "/users",
    label: "Users",
    icon: Users,
    group: "Administration",
    admin: true,
  },
  {
    path: "/integrations",
    label: "Integrations",
    icon: Cable,
    group: "Administration",
    admin: true,
  },
];

// Pages outside the navigation rail still need a breadcrumb and a parent section.
const secondaryPages = [
  { path: "/history", label: "Pull requests", section: "/", searchable: true },
  { path: "/history/:runId", label: "Review request", section: "/" },
  { path: "/overview", label: "Statistics", section: "/", searchable: true },
  { path: "/account", label: "Your account", section: null, searchable: true },
  { path: "/access", label: "Repository access", section: "/repositories" },
  { path: "/repository-requests", label: "Repository requests", section: "/repositories" },
  { path: "/findings/:fingerprint", label: "Finding", section: "/quality" },
];

function pageLocation(pathname: string) {
  const page = secondaryPages.find(({ path }) => matchPath(path, pathname));
  if (page) return page;
  const section = sections.find(({ path, detail }) =>
    matchPath(path, pathname) || (detail && matchPath(detail, pathname)),
  );
  if (section) return { section: section.path, label: section.label };
  return { section: null, label: "Page not found" };
}

function ExpandedRailContent({ children }: { children: ReactNode }) {
  return useSideNavCollapse().isCollapsed ? null : children;
}

function ConsoleHeading() {
  const topBar = useSideNavRenderMode() === "topbar";
  return (
    <SideNavHeading
      heading="Review Agent"
      subheading={topBar ? undefined : "Operator console"}
      headingHref="/"
      as={ScopedAnchor}
      icon={<GitPullRequest size="1em" aria-hidden="true" />}
    />
  );
}

export function ConsoleLayout({
  current,
  theme,
  toggleTheme,
  children,
  logout,
  signingOut,
}: {
  current: Account;
  theme: "light" | "dark";
  toggleTheme: () => void;
  children: ReactNode;
  logout: () => void;
  signingOut: boolean;
}) {
  const isNarrow = useMediaQuery("(max-width: 768px)");
  const signOutGuard = useRef<ConfirmSignOut | null>(null);
  const scope = useScope();
  const build = useBuildInfo();
  const { pathname, search: routeSearch } = useLocation();
  const navigate = useNavigate();
  const [search, setSearch] = useState("");
  const [searchTerm, setSearchTerm] = useState("");
  const [paletteOpen, setPaletteOpen] = useState(false);
  const navigation = sections.filter(
    (section) =>
      (!section.admin || isAdmin(current.role)) &&
      (!section.owner || current.role === "owner"),
  );
  const overview = useOverview({ days: "30" });
  const repositories = useQuery({
    queryKey: ["command-repositories", searchTerm, "scoped", scope.key],
    queryFn: ({ signal }) =>
      read<RepositoryPage>(
        scope.path(
          `/api/repositories?limit=8&search=${encodeURIComponent(searchTerm)}`,
        ),
        signal,
      ),
    enabled: paletteOpen && searchTerm.length >= 2,
  });
  useEffect(() => {
    const timer = window.setTimeout(() => setSearchTerm(search.trim()), 200);
    return () => window.clearTimeout(timer);
  }, [search]);
  function openPalette() {
    setSearch("");
    setSearchTerm("");
    setPaletteOpen(true);
  }
  function closePalette() {
    setPaletteOpen(false);
  }
  function go(path: string) {
    closePalette();
    navigate(contextualTo(path, routeSearch));
  }
  useEffect(() => {
    function shortcut(event: KeyboardEvent) {
      if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "k") {
        event.preventDefault();
        setPaletteOpen((open) => !open);
        setSearch("");
        setSearchTerm("");
      }
    }
    window.addEventListener("keydown", shortcut);
    return () => window.removeEventListener("keydown", shortcut);
  }, []);
  const { section: activeSection, label: title } = pageLocation(pathname);
  const commands = [
    ...navigation,
    ...secondaryPages.filter((page) => page.searchable),
  ].filter((section) =>
    section.label.toLowerCase().includes(search.toLowerCase()),
  );
  const iconProps = { size: "1em", "aria-hidden": true } as const;
  const workspaceLabel = scope.teamId
    ? (scope.team?.name ?? "Team workspace")
    : scope.allTeamsLabel;
  return (
    <>
      <AppShell
        variant="elevated"
        height="auto"
        sideNav={
          <SideNav
            aria-label="Console sections"
            collapsible
            header={<ConsoleHeading />}
            topContent={
              <ExpandedRailContent>
                <Section variant="transparent" padding={2}>
                  <ScopeSelector />
                </Section>
              </ExpandedRailContent>
            }
            footer={
              <ExpandedRailContent>
                <Section variant="transparent" padding={2}>
                  <VStack gap={3}>
                    <VStack gap={1}>
                      <Text type="supporting">Deployment</Text>
                      <Text weight="medium" maxLines={6}>
                        {typeof window === "undefined"
                          ? "Review Agent"
                          : window.location.hostname}
                      </Text>
                    </VStack>
                    {overview.data?.review_capacity != null && (
                      <VStack gap={1}>
                        <Text type="supporting">Online review capacity</Text>
                        <Text>
                          {number.format(overview.data.review_capacity)} slots ·{" "}
                          {number.format(
                            overview.data.live_review_workers ?? 0,
                          )}{" "}
                          workers
                        </Text>
                      </VStack>
                    )}
                    <VStack gap={1}>
                      <AstryxLink as={ScopedAnchor} href="/account" maxLines={6}>
                        {current.email}
                      </AstryxLink>
                      <Text type="supporting">
                        Your account · {roleLabels[current.role]}
                      </Text>
                    </VStack>
                  </VStack>
                </Section>
              </ExpandedRailContent>
            }
          >
            {(["Workspace", "Administration"] as const).map((group) => (
              <SideNavSection key={group} title={group}>
                {navigation
                  .filter((section) => section.group === group)
                  .map((section) => (
                    <SideNavItem
                      key={section.path}
                      label={section.label}
                      href={section.path}
                      as={ScopedAnchor}
                      isSelected={activeSection === section.path}
                      icon={<section.icon {...iconProps} />}
                      endContent={
                        section.path === "/" && overview.data ? (
                          <Badge
                            label={number.format(overview.data.active_requests)}
                          />
                        ) : undefined
                      }
                    />
                  ))}
              </SideNavSection>
            ))}
          </SideNav>
        }
      >
        <Section
          padding={6}
          paddingInline={isNarrow ? 4 : 6}
          paddingBlock={3}
          maxWidth={1440}
        >
          <HStack gap={3} wrap="wrap" align="center" justify="between">
            <Text color="secondary">
              {workspaceLabel} / {title}
            </Text>
            <HStack gap={2} wrap="wrap" align="center">
              <Button
                label="Search"
                icon={<Search {...iconProps} />}
                isIconOnly={isNarrow}
                variant="ghost"
                onClick={openPalette}
                tooltip="Search pages and repositories (⌘K / Ctrl+K)"
              />
              <Button
                label={theme === "light" ? "Dark theme" : "Light theme"}
                icon={
                  theme === "light" ? (
                    <Moon {...iconProps} />
                  ) : (
                    <Sun {...iconProps} />
                  )
                }
                isIconOnly={isNarrow}
                variant="ghost"
                onClick={toggleTheme}
                tooltip={theme === "light" ? "Dark theme" : "Light theme"}
              />
              <Button
                label={signingOut ? "Signing out…" : "Sign out"}
                icon={<LogOut {...iconProps} />}
                isIconOnly={isNarrow}
                variant="ghost"
                isDisabled={signingOut}
                onClick={() => {
                  if (signOutGuard.current) signOutGuard.current(logout);
                  else logout();
                }}
                tooltip="Sign out"
              />
            </HStack>
          </HStack>
        </Section>
        <SignOutGuard value={signOutGuard}>{children}</SignOutGuard>
        <Section
          padding={6}
          paddingInline={isNarrow ? 4 : 6}
          paddingBlock={3}
          maxWidth={1440}
        >
          <HStack as="footer" gap={4} wrap="wrap" align="center">
            <Text type="supporting">
              {build.data && !build.isError ? (
                <>
                  {build.data.version === "development"
                    ? "Development build"
                    : build.data.version}
                  {build.data.revision && (
                    <abbr title={`Source revision ${build.data.revision}`}>
                      {" "}
                      · {build.data.revision.slice(0, 7)}
                    </abbr>
                  )}
                </>
              ) : build.isError ? (
                <Button
                  label="Version unavailable · Retry"
                  variant="ghost"
                  size="sm"
                  onClick={() => void build.refetch()}
                  isDisabled={build.isFetching}
                />
              ) : (
                "Loading version…"
              )}
            </Text>
            <AstryxLink href="/api/docs" target="_blank" rel="noreferrer">
              API reference
            </AstryxLink>
            {/* The two counts and a timestamp that used to close this row
                belonged to other pages: the active request count is already
                the badge on Activity, the repository count is a figure on
                Repositories, and every page states the freshness of the data
                it is actually showing. At the foot of a team's member list
                they described nothing on screen. What remains identifies the
                deployment, which is what a footer is for. */}
          </HStack>
        </Section>
      </AppShell>
      <Dialog isOpen={paletteOpen} onOpenChange={setPaletteOpen} width={640}>
        <Layout
          height="auto"
          header={
            <DialogHeader
              title="Search the console"
              onOpenChange={setPaletteOpen}
            />
          }
          content={
            <LayoutContent>
              <VStack gap={3}>
                <TextInput
                  label="Search pages, repositories, or request ID"
                  value={search}
                  onChange={setSearch}
                  placeholder="Page, repository, or request ID"
                  startIcon="search"
                  hasClear
                  hasAutoFocus
                  width="100%"
                />
                <List density="compact" aria-label="Search results">
                  {commands.map((section) => (
                    <ListItem
                      key={section.path}
                      label={section.label}
                      onClick={() => go(section.path)}
                    />
                  ))}
                  {/^[1-9]\d{0,14}$/.test(search.trim()) && (
                    <ListItem
                      label={`Open request #${search.trim()}`}
                      onClick={() => go(`/history/${search.trim()}`)}
                    />
                  )}
                  {searchTerm.length >= 2 &&
                    repositories.data?.items.map((repo) => (
                      <ListItem
                        key={repo.repository}
                        label={repo.repository}
                        onClick={() =>
                          go(
                            `/history?repository=${encodeURIComponent(repo.repository)}`,
                          )
                        }
                      />
                    ))}
                  <ListItem
                    label={`Use ${theme === "light" ? "dark" : "light"} theme`}
                    onClick={() => {
                      toggleTheme();
                      closePalette();
                    }}
                  />
                </List>
                {searchTerm.length >= 2 && repositories.isFetching && (
                  <Text role="status">Searching repositories…</Text>
                )}
                {searchTerm.length >= 2 && repositories.isError && (
                  <Text role="alert">Repository search is unavailable.</Text>
                )}
              </VStack>
            </LayoutContent>
          }
        />
      </Dialog>
    </>
  );
}
