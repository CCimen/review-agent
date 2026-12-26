import { Button } from "@astryxdesign/core/Button";
import { Center } from "@astryxdesign/core/Center";
import { VStack } from "@astryxdesign/core/Layout";
import { Section } from "@astryxdesign/core/Section";
import { Heading, Text } from "@astryxdesign/core/Text";
import { useMediaQuery } from "@astryxdesign/core/hooks";
import { Theme } from "@astryxdesign/core/theme";
import { neutralTheme } from "@astryxdesign/theme-neutral/built";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Suspense, lazy, useEffect, useState } from "react";
import { Navigate, Route, Routes, useLocation } from "react-router-dom";
import { Login } from "./accounts/Login";
import { MyAccount } from "./accounts/MyAccount";
import { Users } from "./accounts/Users";
import { ActivityPage } from "./activity";
import { readCurrentAccount, write } from "./api";
import { AuditLog } from "./audit";
import { DocumentationOverviewPage } from "./documentation/DocumentationOverviewPage";
import { useInterruptedMoves } from "./documentation/RepositoryOwnership";
import { History, ReviewPage } from "./history";
import { ConsoleLayout } from "./layout/ConsoleLayout";
import { OperationsPage } from "./operations";
import { OverviewPage } from "./overview";
import { FindingPage, QualityPage } from "./quality";
import { RepositoriesPage } from "./repositories/RepositoriesPage";
import { RepositoryAccessPage } from "./repositories/RepositoryAccessPage";
import { ScopedAnchor, ScopeProvider, isAdmin } from "./scope";
import { SettingsPage } from "./settings";
import { RepositoryRequests } from "./teams/RepositoryRequests";
import { TeamDetail } from "./teams/TeamDetail";
import { TeamsPage } from "./teams/TeamsPage";
import { Empty, Freshness } from "./ui";
import { UsagePage } from "./usage";

const ModelConnectionPage = lazy(() =>
  import("./models/ModelConnectionPage").then((module) => ({
    default: module.ModelConnectionPage,
  })),
);
const IntegrationsPage = lazy(() =>
  import("./integrations").then((module) => ({
    default: module.IntegrationsPage,
  })),
);
const ModelConnectionsPage = lazy(() =>
  import("./models/ModelConnectionsPage").then((module) => ({
    default: module.ModelConnectionsPage,
  })),
);

function NotFound() {
  useEffect(() => {
    document.title = "Review Agent · Page not found";
  }, []);
  return (
    <>
      <VStack gap={3}>
        <Heading level={1}>Page not found</Heading>
        <Text as="p" color="secondary">
          The console has no page at this address.
        </Text>
      </VStack>
      <Empty title="Nothing here">
        <VStack gap={3} hAlign="center">
          <Text color="secondary">
            The link may be out of date, or the page may have moved. Everything
            the console can show is in the navigation.
          </Text>
          <Button
            label="Go to activity"
            variant="secondary"
            href="/"
            as={ScopedAnchor}
          />
        </VStack>
      </Empty>
    </>
  );
}

function initialTheme(): "light" | "dark" {
  try {
    const saved = localStorage.getItem("review-agent.theme");
    if (saved === "light" || saved === "dark") return saved;
  } catch {
    // Theme switching also works when browser storage is unavailable.
  }
  return window.matchMedia("(prefers-color-scheme: dark)").matches
    ? "dark"
    : "light";
}

export function App() {
  const [theme, setTheme] = useState(initialTheme);
  useEffect(() => {
    try {
      localStorage.setItem("review-agent.theme", theme);
    } catch {
      // Keep the choice for the current tab when storage is unavailable.
    }
  }, [theme]);
  return (
    <Theme theme={neutralTheme} mode={theme}>
      <Application
        theme={theme}
        toggleTheme={() =>
          setTheme((value) => (value === "light" ? "dark" : "light"))
        }
      />
    </Theme>
  );
}

function Application({
  theme,
  toggleTheme,
}: {
  theme: "light" | "dark";
  toggleTheme: () => void;
}) {
  const isNarrow = useMediaQuery("(max-width: 768px)");
  const client = useQueryClient();
  const { pathname, search: routeSearch } = useLocation();
  const me = useQuery({
    queryKey: ["me"],
    queryFn: ({ signal }) => readCurrentAccount(AbortSignal.any([signal, AbortSignal.timeout(15_000)])),
    retry: false,
  });
  const signedOut = me.data === null;
  const interruptedMoves = useInterruptedMoves(me.data);
  useEffect(() => {
    if (signedOut)
      client.removeQueries({
        predicate: (query) => query.queryKey[0] !== "me",
      });
  }, [signedOut, client]);
  const logout = useMutation({
    mutationFn: () => write("/api/auth/logout", "POST"),
    onSuccess: async () => {
      client.removeQueries({
        predicate: (query) => query.queryKey[0] !== "me",
      });
      await client.resetQueries({ queryKey: ["me"] });
    },
  });
  if (signedOut) return <Login />;
  if (!me.data)
    return (
      <main>
        <Center minHeight="100dvh" padding={6}>
          <VStack gap={4} width="100%" maxWidth={400}>
            <Heading level={1}>Review Agent</Heading>
            <Freshness query={me} />
          </VStack>
        </Center>
      </main>
    );
  const current = me.data;
  return (
    <ScopeProvider current={current}>
      <ConsoleLayout
        current={current}
        theme={theme}
        toggleTheme={toggleTheme}
        logout={() => logout.mutate()}
        signingOut={logout.isPending}
      >
        <Section padding={0} maxWidth={1440} key={pathname}>
          <VStack
            gap={isNarrow ? 4 : 5}
            paddingBlock={isNarrow ? 3 : 5}
            paddingInline={isNarrow ? 4 : 6}
          >
            {logout.isError && (
              <Text as="p" role="alert">
                Could not sign out. Please try again.
              </Text>
            )}
            <Routes>
              <Route path="/teams" element={<TeamsPage interruptedMoves={interruptedMoves} />} />
              <Route path="/teams/:teamId" element={<TeamDetail interruptedMoves={interruptedMoves} />} />
              <Route
                path="/repository-requests"
                element={<RepositoryRequests />}
              />
              <Route
                path="/audit"
                element={
                  isAdmin(current.role) ? (
                    <AuditLog />
                  ) : (
                    <Navigate to="/" replace />
                  )
                }
              />
              <Route path="/" element={<ActivityPage />} />
              <Route path="/overview" element={<OverviewPage />} />
              <Route path="/usage" element={<UsagePage />} />
              <Route path="/repositories" element={<RepositoriesPage />} />
              <Route path="/history" element={<History />} />
              <Route path="/history/:runId" element={<ReviewPage />} />
              <Route
                path="/model-connections"
                element={
                  <Suspense
                    fallback={
                      <Text as="p" role="status">
                        Loading model connections…
                      </Text>
                    }
                  >
                    <ModelConnectionsPage />
                  </Suspense>
                }
              />
              <Route
                path="/model-connections/:connectionId"
                element={
                  <Suspense
                    fallback={
                      <Text as="p" role="status">
                        Loading connection…
                      </Text>
                    }
                  >
                    <ModelConnectionPage />
                  </Suspense>
                }
              />
              <Route
                path="/documentation"
                element={<DocumentationOverviewPage />}
              />
              <Route path="/quality" element={<QualityPage />} />
              <Route
                path="/findings/:fingerprint"
                element={<FindingPage key={`${pathname}${routeSearch}`} />}
              />
              <Route
                path="/settings"
                element={
                  current.role === "owner" ? (
                    <SettingsPage />
                  ) : (
                    <Navigate to="/" replace />
                  )
                }
              />
              <Route
                path="/access"
                element={
                  isAdmin(current.role) ? (
                    <RepositoryAccessPage />
                  ) : (
                    <Navigate to="/" replace />
                  )
                }
              />
              <Route
                path="/operations"
                element={
                  isAdmin(current.role) ? (
                    <OperationsPage />
                  ) : (
                    <Navigate to="/" replace />
                  )
                }
              />
              <Route
                path="/users"
                element={
                  isAdmin(current.role) ? (
                    <Users current={current} />
                  ) : (
                    <Navigate to="/" replace />
                  )
                }
              />
              <Route
                path="/integrations"
                element={
                  isAdmin(current.role) ? (
                    <Suspense
                      fallback={<Text as="p">Loading integrations…</Text>}
                    >
                      <IntegrationsPage />
                    </Suspense>
                  ) : (
                    <Navigate to="/" replace />
                  )
                }
              />
              <Route
                path="/account"
                element={<MyAccount current={current} />}
              />
              <Route path="*" element={<NotFound />} />
            </Routes>
          </VStack>
        </Section>
      </ConsoleLayout>
    </ScopeProvider>
  );
}
