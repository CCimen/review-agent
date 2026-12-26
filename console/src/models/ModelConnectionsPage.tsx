import { Button } from "@astryxdesign/core/Button";
import { HStack, VStack } from "@astryxdesign/core/Layout";
import {
  Table,
  TableBody,
  TableCell,
  TableHeader,
  TableHeaderCell,
  TableRow,
} from "@astryxdesign/core/Table";
import { Heading, Text } from "@astryxdesign/core/Text";
import { useQuery } from "@tanstack/react-query";
import { useEffect, useState } from "react";
import { useSearchParams } from "react-router-dom";
import { read } from "../api";
import type { components } from "../api.generated";
import { providerNames } from "../modelField";
import { ScopedLink as Link, useScope } from "../scope";
import { Empty, Freshness } from "../ui";
import { ConnectionEditor } from "./ConnectionEditor";
import { stateNames } from "./connectionQueries";

type ConnectionPage = components["schemas"]["ConnectionPage"];

export function ModelConnectionsPage() {
  const scope = useScope();
  const [params, setParams] = useSearchParams();
  const [adding, setAdding] = useState(false);
  const after = params.get("after_id") ?? "0";
  const query = useQuery({
    queryKey: ["model-connections", "list", after, "scoped", scope.key],
    queryFn: ({ signal }) =>
      read<ConnectionPage>(
        scope.path(
          `/api/model-connections?after_id=${encodeURIComponent(after)}`,
        ),
        signal,
      ),
  });
  useEffect(() => {
    document.title = "Review Agent · Model connections";
  }, []);
  return (
    <>
      <HStack gap={3} wrap="wrap" vAlign="center" hAlign="between">
        <VStack gap={3}>
          <Heading level={1}>Model connections</Heading>
          <Text as="p">
            {scope.team
              ? `Provider accounts available to ${scope.team.name}.`
              : "Shared and team-owned provider accounts."}
          </Text>
        </VStack>
        {scope.current.role === "owner" ? (
          <Button
            label={String(adding ? "Close form" : "Add connection")}
            variant={adding ? "secondary" : "primary"}
            onClick={() => setAdding(!adding)}
            aria-expanded={adding}
          />
        ) : null}
      </HStack>
      {adding && scope.current.role === "owner" ? (
        <VStack gap={4} as="section">
          <Heading level={2}>Add a managed connection</Heading>
          <ConnectionEditor done={() => setAdding(false)} />
        </VStack>
      ) : null}
      <Freshness query={query} />
      {query.data?.items.length ? (
        <VStack
          gap={4}
          role="region"
          tabIndex={0}
          aria-label="Model connections"
        >
          <Table>
            <TableHeader>
              <TableRow>
                <TableHeaderCell>Connection</TableHeaderCell>
                <TableHeaderCell>Owner</TableHeaderCell>
                <TableHeaderCell>Status</TableHeaderCell>
                <TableHeaderCell>Recorded accounts</TableHeaderCell>
              </TableRow>
            </TableHeader>
            <TableBody>
              {query.data.items.map((connection) => (
                <TableRow key={connection.id}>
                  <TableHeaderCell scope="row">
                    <Link to={`/model-connections/${connection.id}`}>
                      {connection.name}
                    </Link>
                  </TableHeaderCell>
                  <TableCell>
                    {connection.team_name ?? "Platform · Shared"}
                  </TableCell>
                  <TableCell>
                    <Text>{stateNames[connection.state]}</Text>
                  </TableCell>
                  <TableCell>
                    {connection.accounts.some((account) => account.verified)
                      ? connection.accounts
                          .filter((account) => account.verified)
                          .map((account) => providerNames[account.provider])
                          .join(", ")
                      : "No identity recorded"}
                  </TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </VStack>
      ) : query.data ? (
        <Empty title="No model connections in this view">
          An administrator can assign a shared or dedicated connection to
          your team.
        </Empty>
      ) : null}
      {after !== "0" || query.data?.next_after_id ? (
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
          <Button
            label={"Next connections"}
            variant="secondary"
            type="submit"
            isDisabled={!query.data?.next_after_id}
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
