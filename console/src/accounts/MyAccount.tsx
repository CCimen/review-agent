import { Banner } from "@astryxdesign/core/Banner";
import { Button } from "@astryxdesign/core/Button";
import { Card } from "@astryxdesign/core/Card";
import { HStack, VStack } from "@astryxdesign/core/Layout";
import { Heading, Text } from "@astryxdesign/core/Text";
import { TextInput } from "@astryxdesign/core/TextInput";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { type InputHTMLAttributes, useEffect, useState } from "react";
import { useLocation } from "react-router-dom";
import {
  type Account,
  type PasswordChange,
  type AccountIdentity,
  type OIDCStart,
  read,
  write,
} from "../api";
import { roleLabels } from "../scope";
import { Form } from "../ui";

export function MyAccount({ current }: { current: Account }) {
  const client = useQueryClient();
  const { search } = useLocation();
  const linkError = new URLSearchParams(search).get("sso_error");
  const identity = useQuery({
    queryKey: ["account-identity", current.id, current.access_revision],
    queryFn: ({ signal }) =>
      read<AccountIdentity>("/api/account/identity", signal),
  });
  const linkIdentity = useMutation({
    mutationFn: () =>
      write<OIDCStart>("/api/account/identity/link", "POST"),
    onSuccess: ({ authorization_url }) =>
      window.location.assign(authorization_url),
  });
  const [oldPassword, setOldPassword] = useState("");
  const [password, setPassword] = useState("");
  const [confirm, setConfirm] = useState("");
  const mutation = useMutation({
    mutationFn: async () => {
      if (password !== confirm)
        throw new Error("The new passwords do not match.");
      await write("/api/account/password", "POST", {
        current_password: oldPassword,
        password,
      } satisfies PasswordChange);
    },
    onSuccess: async () => {
      setOldPassword("");
      setPassword("");
      setConfirm("");
      await client.resetQueries({ queryKey: ["me"] });
    },
  });
  useEffect(() => {
    document.title = "Review Agent · Your account";
  }, []);
  return (
    <>
      <HStack gap={3} wrap="wrap" vAlign="center" hAlign="between">
        <VStack gap={3}>
          <Heading level={1}>Your account</Heading>
          <Text as="p">
            {current.email} · {roleLabels[current.role]}
          </Text>
        </VStack>
      </HStack>
      {linkError && (
        <Banner
          status="error"
          title="Organization sign-in was not linked"
          description={
            linkError === "account"
              ? `Use an organization account with the verified email ${current.email}. An existing link cannot be replaced.`
              : "The linking request expired, was cancelled, or could not be verified. Try linking again."
          }
        />
      )}
      {identity.data?.provider_name && (
        <Card padding={6}>
          <VStack gap={3}>
            <Heading level={2}>Organization sign-in</Heading>
            {identity.data.linked ? (
              <Text>
                {identity.data.provider_name} is linked to your account.
              </Text>
            ) : (
              <>
                <Text>
                  Sign in to your organization with the same verified email
                  as this account to link it.
                </Text>
                <Button
                  label={`Link ${identity.data.provider_name}`}
                  variant="secondary"
                  isLoading={linkIdentity.isPending}
                  onClick={() => linkIdentity.mutate()}
                />
              </>
            )}
            {linkIdentity.isError && (
              <Banner
                status="error"
                title="Could not start account linking"
                description={linkIdentity.error.message}
              />
            )}
          </VStack>
        </Card>
      )}
      {identity.isError && (
        <VStack gap={2}>
          <Text role="alert">
            Could not load organization sign-in settings.
          </Text>
          <Button
            label="Retry sign-in settings"
            variant="ghost"
            isLoading={identity.isFetching}
            onClick={() => void identity.refetch()}
          />
        </VStack>
      )}
      <Form
        onSubmit={(event) => {
          event.preventDefault();
          mutation.mutate();
        }}
      >
        <Heading level={2}>Change password</Heading>
        <Text as="p" color="secondary">
          You will be signed out on all devices after changing it.
        </Text>

        <TextInput
          label={"Current password"}
          type="password"
          isRequired={true}
          value={oldPassword}
          onChange={(value) => setOldPassword(value)}
          {...({
            autoComplete: "current-password",
            required: true,
            maxLength: 128,
          } satisfies InputHTMLAttributes<HTMLInputElement>)}
        />

        <VStack gap={2}>
          <TextInput
            label={"New password"}
            type="password"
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
          <Text color="secondary">15-128 characters.</Text>
        </VStack>

        <TextInput
          label={"Confirm new password"}
          type="password"
          isRequired={true}
          value={confirm}
          onChange={(value) => setConfirm(value)}
          {...({
            autoComplete: "new-password",
            required: true,
            minLength: 15,
            maxLength: 128,
          } satisfies InputHTMLAttributes<HTMLInputElement>)}
        />

        {mutation.isError && (
          <Text as="p" role="alert">
            {mutation.error.message}
          </Text>
        )}
        <Button
          label={String(
            mutation.isPending ? "Changing password…" : "Change password",
          )}
          variant="primary"
          type="submit"
          isDisabled={mutation.isPending}
        />
      </Form>
    </>
  );
}
