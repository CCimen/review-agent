import { Button } from "@astryxdesign/core/Button";
import { Code } from "@astryxdesign/core/CodeBlock";
import { HStack, VStack } from "@astryxdesign/core/Layout";
import { Link as AstryxLink } from "@astryxdesign/core/Link";
import { Heading, Text } from "@astryxdesign/core/Text";
import { VisuallyHidden } from "@astryxdesign/core/VisuallyHidden";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useState } from "react";
import { read, write } from "../api";
import type { components } from "../api.generated";
import { useScope } from "../scope";
import { Copy, Form, Freshness, time } from "../ui";
import { type Connection, useConnectionRefresh } from "./connectionQueries";

type ModelLogin = components["schemas"]["ModelLogin"];

export function ConnectionLogin({
  connection,
  configured,
}: {
  connection: Connection;
  configured: boolean;
}) {
  const scope = useScope();
  const client = useQueryClient();
  const refresh = useConnectionRefresh();
  const [challenge, setChallenge] = useState<ModelLogin | null>(null);
  const operationId = challenge?.id ?? connection.active_login_id;
  const key = [
    "model-login",
    connection.id,
    operationId,
    "scoped",
    scope.key,
  ];
  const path = scope.path(`/api/model-connections/${connection.id}/login`);
  const session = useQuery({
    queryKey: key,
    queryFn: ({ signal }) =>
      read<ModelLogin>(
        scope.path(
          `/api/model-connections/${connection.id}/login/${operationId}`,
        ),
        signal,
      ),
    enabled: !!operationId,
    retry: false,
    refetchOnWindowFocus: false,
  });
  const current = session.data ?? challenge;
  const start = useMutation({
    mutationFn: () =>
      write<ModelLogin>(path, "POST", {
        expected_revision: connection.revision,
        reason: "Provider login started",
      } satisfies components["schemas"]["ConnectionChange"]),
    onSuccess: (value) => {
      setChallenge(value);
      client.setQueryData(
        ["model-login", connection.id, value.id, "scoped", scope.key],
        value,
      );
    },
    onSettled: () => refresh(),
  });
  const advance = useMutation({
    mutationFn: (action: "poll" | "cancel") =>
      write<ModelLogin>(
        scope.path(
          `/api/model-connections/${connection.id}/login/${operationId}/${action}`,
        ),
        "POST",
      ),
    onSuccess: (value) => {
      client.setQueryData(key, value);
    },
    onSettled: (value, error) =>
      error || value?.status !== "pending" ? refresh() : undefined,
  });
  const {
    mutate: advanceLogin,
    isPending: advancing,
    isError: advanceFailed,
  } = advance;
  const interval = current?.poll_interval ?? 5;
  const state = current?.status;
  useEffect(() => {
    if (state !== "pending" || advancing || advanceFailed || !operationId)
      return;
    const timer = window.setTimeout(
      () => advanceLogin("poll"),
      interval * 1000,
    );
    return () => window.clearTimeout(timer);
  }, [
    state,
    advancing,
    advanceFailed,
    operationId,
    interval,
    session.dataUpdatedAt,
    advanceLogin,
  ]);
  return (
    <VStack gap={4} as="section">
      <Heading level={2}>OpenAI Codex login</Heading>
      <Text as="p">
        Pause the connection and finish or cancel its queued reviews before
        changing the account.
      </Text>
      {operationId ? <Freshness query={session} quiet /> : null}
      {current?.status === "pending" ? (
        <VStack gap={3} role="status">
          {challenge?.user_code ? (
            <>
              <Text as="p">
                Open the verification page and enter this code:
              </Text>
              <Copy value={challenge.user_code} label="device code">
                <Code>{challenge.user_code}</Code>
              </Copy>
              <Text as="p">
                <AstryxLink
                  href={challenge.verification_url ?? undefined}
                  target="_blank"
                  rel="noreferrer"
                >
                  Open auth.openai.com
                  <VisuallyHidden> (opens in a new tab)</VisuallyHidden>
                </AstryxLink>
              </Text>
            </>
          ) : (
            <Text as="p">
              Continue in the provider verification tab, or cancel this
              login to request a new code.
            </Text>
          )}
          <Text as="p" color="secondary" display="block" type="supporting">
            Expires {time(current.expires_at)}. Checks every {interval}{" "}
            seconds while this page is open.
          </Text>
          <Button
            label={"Cancel login"}
            variant="secondary"
            type="button"
            isDisabled={advancing}
            onClick={() => advance.mutate("cancel")}
          />
        </VStack>
      ) : current ? (
        <Text as="p" role="status">
          {current.status === "approved"
            ? "Account recorded. Enable the connection when its model policy is ready."
            : current.status === "needs_attention"
              ? "The login result is uncertain. A platform owner must reconcile this connection."
              : `Login ${current.status.replaceAll("_", " ")}.`}
        </Text>
      ) : null}
      {start.isError || advance.isError ? (
        <Text as="p" role="alert">
          {(start.error ?? advance.error)?.message}
        </Text>
      ) : null}
      {connection.state === "disabled" && configured ? (
        <Form
          onSubmit={(event) => {
            event.preventDefault();
            start.mutate();
          }}
        >
          <HStack gap={3} wrap="wrap" align="center">
            <Button
              label={String(
                start.isPending ? "Starting login…" : "Connect OpenAI Codex",
              )}
              variant="primary"
              type="submit"
              isDisabled={
                start.isPending ||
                !!connection.queued_jobs ||
                !!connection.leased_jobs ||
                !!connection.active_executions
              }
            />
          </HStack>
        </Form>
      ) : null}
    </VStack>
  );
}
