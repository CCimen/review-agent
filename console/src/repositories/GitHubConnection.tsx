import { Button } from "@astryxdesign/core/Button";
import { Collapsible } from "@astryxdesign/core/Collapsible";
import { HStack, VStack } from "@astryxdesign/core/Layout";
import { Heading, Text } from "@astryxdesign/core/Text";
import { VisuallyHidden } from "@astryxdesign/core/VisuallyHidden";
import { useQuery } from "@tanstack/react-query";
import { useEffect, useState } from "react";
import { read } from "../api";
import type { components } from "../api.generated";
import { ExternalLink, Freshness } from "../ui";

type Connection = components["schemas"]["AppConnection"];
const connectionLabels = {
  not_configured: "Not connected",
  connected: "Connected",
  needs_update: "Update required",
  unavailable: "Could not verify",
} as const;

export function GitHubConnection({
  level = 2,
  access,
}: {
  level?: 2 | 3;
  access?: { refresh: () => void; refreshing: boolean };
} = {}) {
  const query = useQuery({
    queryKey: ["github-connection"],
    queryFn: ({ signal }) => read<Connection>("/api/access/connection", signal),
    refetchInterval: 60_000,
  });
  const data = query.data;
  const [detailsOpen, setDetailsOpen] = useState(false);
  const connectionProblem = query.isError || (!!data && data.status !== "connected");
  useEffect(() => {
    if (connectionProblem) setDetailsOpen(true);
  }, [connectionProblem]);
  const details = (
    <VStack gap={3}>
      <Freshness query={query} interval={60} />
      {data?.app && (
        <Text as="p">
          <strong>{data.app}</strong> · {data.owner}
        </Text>
      )}
      {data?.status === "connected" && (
        <Text as="p" color="secondary">
          GitHub verified the App credentials and permissions. Installation access and
          webhook delivery are checked separately.
        </Text>
      )}
      {data?.status === "not_configured" && (
        <Text as="p">
          Configure the App ID and private key in the admin service’s deployment
          configuration to connect GitHub.
        </Text>
      )}
      {!!data?.issues?.length && (
        <VStack as="ul" gap={3}>
          {data.issues.map((issue) => (
            <li key={issue}>{issue}</li>
          ))}
        </VStack>
      )}
      <HStack gap={4} wrap="wrap" vAlign="center">
        <Button
          label="Check connection now"
          isLoading={query.isFetching}
          tooltip={query.isFetching ? "Checking connection…" : undefined}
          onClick={() => void query.refetch()}
        />
        {data?.edit_url && (
          <ExternalLink href={data.edit_url}>Edit GitHub App</ExternalLink>
        )}
        {!access && data?.install_url && (
          <ExternalLink href={data.install_url}>Install or manage access</ExternalLink>
        )}
        {data?.app_url && <ExternalLink href={data.app_url}>App page</ExternalLink>}
      </HStack>
      {data?.edit_url && (
        <Text as="p" color="secondary">
          Editing the App requires access to its owning GitHub account. Permission changes
          may also need approval in each installation.
        </Text>
      )}
    </VStack>
  );
  return (
    <VStack gap={3} as="section">
      <HStack gap={3} wrap="wrap" vAlign="center" hAlign="between">
        <Heading level={level}>
          {access ? "Organizations and accounts" : "GitHub App"}
        </Heading>
        {data && (
          <Text>
            {access && "GitHub App · "}
            {connectionLabels[data.status]}
          </Text>
        )}
      </HStack>
      {access && (
        <>
          {data?.install_url && (
            <Text as="p">
              Install the App on GitHub, choose which repositories it can read, then return
              here and refresh access.
            </Text>
          )}
          <HStack gap={3} wrap="wrap" vAlign="center">
            {data?.install_url && (
              <Button
                variant="primary"
                size="lg"
                href={data.install_url}
                target="_blank"
                rel="noreferrer"
                label="Connect organization on GitHub"
              >
                Connect organization on GitHub
                <VisuallyHidden> (opens in a new tab)</VisuallyHidden>
              </Button>
            )}
            <Button
              label="Refresh access"
              size="lg"
              isLoading={access.refreshing}
              tooltip={
                access.refreshing ? "Refreshing installations and repositories…" : undefined
              }
              onClick={access.refresh}
            />
          </HStack>
        </>
      )}
      {access ? (
        <Collapsible
          isOpen={detailsOpen}
          onOpenChange={setDetailsOpen}
          trigger={
            <HStack minHeight={44} vAlign="center">
              GitHub App details
            </HStack>
          }
        >
          {details}
        </Collapsible>
      ) : (
        details
      )}
    </VStack>
  );
}
