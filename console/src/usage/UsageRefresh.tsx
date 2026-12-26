import { Button } from "@astryxdesign/core/Button";
import { HStack } from "@astryxdesign/core/Layout";
import type { UseQueryResult } from "@tanstack/react-query";
import { RefreshCw } from "lucide-react";
import { Freshness } from "../ui";

export function UsageRefresh<T>({
  query,
  showingData,
}: {
  query: UseQueryResult<T, Error>;
  showingData: boolean;
}) {
  return (
    <HStack gap={3} wrap="wrap" vAlign="center">
      <Freshness query={query} interval={false} showingData={showingData} />
      {!query.isError && (
        <Button
          label={query.isFetching ? "Refreshing…" : "Refresh"}
          icon={<RefreshCw size="1em" aria-hidden="true" />}
          onClick={() => void query.refetch()}
          isDisabled={query.isFetching}
        />
      )}
    </HStack>
  );
}
