import { Button } from "@astryxdesign/core/Button";
import { Divider } from "@astryxdesign/core/Divider";
import { HStack, VStack } from "@astryxdesign/core/Layout";
import { Selector } from "@astryxdesign/core/Selector";
import { StatusDot } from "@astryxdesign/core/StatusDot";
import { Heading, Text } from "@astryxdesign/core/Text";
import { useQuery } from "@tanstack/react-query";
import { useEffect, useState } from "react";
import { type RepositoryRequestPage, type Team, read } from "../api";
import type { components } from "../api.generated";
import { ApprovalDocumentationSummary } from "../documentation/TeamDocumentation";
import { isAdmin, ScopedLink as Link, useScope } from "../scope";
import { ConfirmAction } from "../shared/ConfirmAction";
import { Empty, Freshness, time } from "../ui";
import { useTeamRefresh } from "./useTeamRefresh";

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
  const refresh = useTeamRefresh();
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
                        onConfirmed={refresh}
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
                        onConfirmed={refresh}
                        label="Reject request"
                        path={`/api/repository-requests/${request.id}/reject`}
                        description={`${request.team_name} sees this explanation on the request.`}
                        reasonLabel="Why can this repository not be approved?"
                      />
                    </>
                  ) : null}
                  {maintain || admin ? (
                    <ConfirmAction
                      onConfirmed={refresh}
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
