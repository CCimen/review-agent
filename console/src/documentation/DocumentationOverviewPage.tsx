import { Button } from "@astryxdesign/core/Button";
import { HStack, VStack } from "@astryxdesign/core/Layout";
import { List, ListItem } from "@astryxdesign/core/List";
import { StatusDot } from "@astryxdesign/core/StatusDot";
import { Table, pixel, proportional, type TableColumn } from "@astryxdesign/core/Table";
import { Heading, Text } from "@astryxdesign/core/Text";
import { TextInput } from "@astryxdesign/core/TextInput";
import { useMediaQuery } from "@astryxdesign/core/hooks";
import { useQuery } from "@tanstack/react-query";
import { useEffect } from "react";
import { read, type RepositoryPage } from "../api";
import { ScopedLink as Link, useScope } from "../scope";
import { Empty, Freshness, Loading, useFilters, useLiveSearch } from "../ui";
import { EffectiveMode, ModeHelp, DeploymentPaused } from "./DocumentationMode";

/** Where documentation reviews stand across the deployment.
 *
 *  The setting lives in three places by design: a deployment switch, a team
 *  default, and a repository override. This screen answers which repositories
 *  run documentation reviews, and why. It changes nothing on its own and hands
 *  each repository to the editor that owns it. */
export function DocumentationOverviewPage() {
  const scope = useScope();
  /* A table puts the mode in a second column, and on a phone a second column
     is off the screen: the page would show a list of repository names and
     hide the one thing it exists to say. Narrow screens get the same fields
     stacked. */
  const isNarrow = useMediaQuery("(max-width: 768px)");
  const { params, update } = useFilters();
  const search = params.get("search") ?? "";
  const offset = Math.max(0, Number(params.get("offset")) || 0);
  const { draft, setDraft, flush } = useLiveSearch(search, (value) =>
    update({ search: value }, { replace: true }),
  );
  useEffect(() => {
    document.title = "Review Agent · Documentation reviews";
  }, []);
  const queryParams = new URLSearchParams({
    search,
    offset: String(offset),
    limit: "50",
  });
  const query = useQuery({
    queryKey: ["repositories", queryParams.toString(), "scoped", scope.key],
    queryFn: ({ signal }) =>
      read<RepositoryPage>(
        scope.path(`/api/repositories?${queryParams}`),
        signal,
      ),
  });
  const data = query.data;
  const deploymentEnabled = data?.items[0]?.documentation.deployment_enabled;
  const columns: TableColumn<RepositoryPage["items"][number]>[] = [
    {
      key: "repository",
      header: "Repository",
      width: proportional(2, { minWidth: 240 }),
      renderCell: (repo) => (
        <VStack gap={1}>
          <Text weight="medium">{repo.repository}</Text>
          <Text type="supporting">
            {repo.team_id ? (
              <Link
                to={`/teams/${repo.team_id}?team_id=${repo.team_id}&tab=documentation`}
              >
                {repo.team_name}
              </Link>
            ) : (
              "No team"
            )}
          </Text>
        </VStack>
      ),
    },
    {
      key: "mode",
      header: "Documentation reviews",
      width: proportional(1, { minWidth: 220 }),
      renderCell: (repo) => <EffectiveMode mode={repo.documentation} />,
    },
    {
      key: "actions",
      header: "Settings",
      width: pixel(150),
      renderCell: (repo) => (
        <Link
          to={`/repositories?documentation_repository=${repo.repository_id}`}
        >
          Open settings
        </Link>
      ),
    },
  ];
  return (
    <>
      <VStack gap={3}>
        <Heading level={1}>Documentation reviews</Heading>
        <Text as="p" color="secondary">
          Which repositories check that documentation matches the change, and
          where each mode comes from.
        </Text>
        <ModeHelp />
      </VStack>
      {/* The deployment switch overrides every team and repository, so it is
          settled before the list that it governs. */}
      {deploymentEnabled === false ? (
        <DeploymentPaused enabled={false} />
      ) : deploymentEnabled === true ? (
        <HStack gap={3} wrap="wrap" vAlign="center">
          <HStack gap={2} vAlign="center">
            <StatusDot
              variant="success"
              label="Enabled for this deployment"
              aria-hidden="true"
            />
            <Text>Enabled for this deployment</Text>
          </HStack>
          {scope.current.role === "owner" ? (
            <Link to="/settings">Change in Settings</Link>
          ) : null}
        </HStack>
      ) : null}
      <HStack gap={4} wrap="wrap" vAlign="end">
        <TextInput
          label="Find a repository"
          id="documentation-search"
          startIcon="search"
          hasClear
          width={280}
          placeholder="owner/repository"
          value={draft}
          onChange={(value) => setDraft(value)}
          onEnter={flush}
        />
        <Link to="/teams">Team defaults</Link>
      </HStack>
      <Freshness query={query} />
      {query.isPending && <Loading rows={6} label="Loading repositories" />}
      {data &&
        (data.items.length ? (
          isNarrow ? (
            <List hasDividers>
              {data.items.map((repo) => (
                <ListItem
                  key={repo.repository_id}
                  label={repo.repository}
                  description={
                    <VStack gap={2}>
                      <EffectiveMode mode={repo.documentation} />
                      <HStack gap={4} wrap="wrap" vAlign="center">
                        {repo.team_id ? (
                          <Link
                            to={`/teams/${repo.team_id}?team_id=${repo.team_id}&tab=documentation`}
                          >
                            {repo.team_name}
                          </Link>
                        ) : (
                          <Text type="supporting">No team</Text>
                        )}
                        <Link
                          to={`/repositories?documentation_repository=${repo.repository_id}`}
                        >
                          Open settings
                        </Link>
                      </HStack>
                    </VStack>
                  }
                />
              ))}
            </List>
          ) : (
            <Table
              aria-label="Documentation review modes"
              data={data.items}
              columns={columns}
              idKey="repository_id"
              density="balanced"
              dividers="rows"
              hasHover
              verticalAlign="top"
            />
          )
        ) : (
          <Empty
            title={search ? "No matching repositories" : "No repositories yet"}
          >
            {search
              ? `No repository matches “${search}”.`
              : "Repositories appear here once Review Agent has registered them."}
          </Empty>
        ))}
      {data && (offset > 0 || data.has_more) && (
        <HStack gap={3} wrap="wrap" vAlign="center" hAlign="between">
          <Button
            label="Previous"
            variant="secondary"
            isDisabled={offset === 0}
            onClick={() => update({ offset: String(Math.max(0, offset - 50)) })}
          />
          <Text>Page {Math.floor(offset / 50) + 1}</Text>
          <Button
            label="Next"
            variant="secondary"
            isDisabled={!data.has_more || offset >= 10000}
            onClick={() => update({ offset: String(offset + 50) })}
          />
        </HStack>
      )}
    </>
  );
}
