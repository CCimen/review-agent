// Login layout adapted from Astryx's Login Card template.
// Copyright (c) Meta Platforms, Inc. and affiliates.
import { Banner } from "@astryxdesign/core/Banner";
import { Button } from "@astryxdesign/core/Button";
import { Card } from "@astryxdesign/core/Card";
import { Center } from "@astryxdesign/core/Center";
import { Divider } from "@astryxdesign/core/Divider";
import { VStack } from "@astryxdesign/core/Layout";
import { Heading, Text } from "@astryxdesign/core/Text";
import { TextInput } from "@astryxdesign/core/TextInput";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { GitPullRequest } from "lucide-react";
import { type InputHTMLAttributes, useEffect, useState } from "react";
import { useLocation, useNavigate } from "react-router-dom";
import { type IdentityProvider, type OIDCStart, APIError, login, read, write } from "../api";
import type { components } from "../api.generated";
import { Form } from "../ui";

/** A check that failed for a reason other than the capability being absent.
 *  Both optional sign-in endpoints answer 404 when the deployment does not
 *  offer them, which is a configuration, not a fault. */
function checkFailed(query: { isError: boolean; error: Error | null }) {
  return (
    query.isError &&
    !(query.error instanceof APIError && query.error.status === 404)
  );
}

export function Login() {
  const client = useQueryClient();
  const { search, hash, pathname } = useLocation();
  const navigate = useNavigate();
  const [token, setToken] = useState(
    () => new URLSearchParams(hash.slice(1)).get("register_token") ?? "",
  );
  const [mode, setMode] = useState<"login" | "register" | "complete">(() =>
    token
      ? "complete"
      : new URLSearchParams(search).get("register") === "1"
        ? "register"
        : "login",
  );
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [sent, setSent] = useState(false);
  /* Both ask a question about how this deployment is configured, not about
     anything that changes while someone looks at the sign-in card. Under the
     console's defaults they inherited a five second staleness and a ten
     second refetch, so a deployment offering neither re-asked for both, and
     was answered 404 for both, for as long as the page stayed open. */
  const capability = {
    staleTime: Infinity,
    refetchInterval: false,
    refetchOnWindowFocus: false,
    retry: false,
  } as const;
  const registration = useQuery({
    queryKey: ["registration-availability"],
    queryFn: ({ signal }) =>
      read<components["schemas"]["RegistrationAvailability"]>(
        "/api/auth/registration",
        signal,
      ),
    ...capability,
  });
  const provider = useQuery({
    queryKey: ["identity-provider"],
    queryFn: ({ signal }) =>
      read<IdentityProvider>("/api/auth/oidc/provider", signal),
    ...capability,
  });
  const sso = useMutation({
    mutationFn: () =>
      write<OIDCStart>(
        mode === "register"
          ? "/api/auth/oidc/register"
          : "/api/auth/oidc/start",
        "POST",
      ),
    onSuccess: ({ authorization_url }) =>
      window.location.assign(authorization_url),
  });
  const ssoError = new URLSearchParams(search).get("sso_error");
  const ssoMessage =
    ssoError === "account"
      ? "Ask your administrator to provision your account, or sign in with your password and link organization sign-in from Your account."
      : ssoError === "registration"
        ? "Registration is not allowed for this organization account. Use an approved email, or sign in to your existing account and link organization sign-in."
        : ssoError === "expired"
          ? "This sign-in request expired or was already used. Start again from this page."
          : ssoError === "cancelled"
            ? "Organization sign-in was cancelled. You can try again."
            : ssoError
              ? "Organization sign-in could not be verified. Try again or contact your administrator."
              : null;
  const mutation = useMutation({
    mutationFn: () =>
      mode === "register"
        ? write("/api/auth/register", "POST", { email })
        : mode === "complete"
          ? write("/api/auth/register/complete", "POST", {
              token,
              password,
            })
          : login(email, password),
    onSuccess: async () => {
      if (mode === "register") {
        setSent(true);
        return;
      }
      setPassword("");
      setToken("");
      setMode("login");
      client.removeQueries({
        predicate: (query) => query.queryKey[0] !== "me",
      });
      await client.resetQueries({ queryKey: ["me"] });
    },
  });
  useEffect(() => {
    document.title =
      mode === "login"
        ? "Review Agent · Sign in"
        : "Review Agent · Register";
  }, [mode]);
  useEffect(() => {
    if (token && hash)
      void navigate({ pathname, search, hash: "" }, { replace: true });
  }, [token, hash, pathname, search, navigate]);
  const switchMode = (next: "login" | "register") => {
    setMode(next);
    setToken("");
    setPassword("");
    setSent(false);
    mutation.reset();
    sso.reset();
  };
  const pending = mutation.isPending || sso.isPending;
  const canRegister =
    registration.data?.enabled || provider.data?.registration_enabled;
  const showForm = mode !== "register" || registration.data?.enabled;
  const title =
    mode === "complete"
      ? "Choose your password"
      : mode === "register"
        ? "Create your account"
        : "Sign in";
  return (
    <main>
      <Center minHeight="100dvh" padding={6}>
        <VStack gap={6} width="100%" maxWidth={400} hAlign="stretch">
          <VStack gap={2} hAlign="center">
            <GitPullRequest size={28} aria-hidden="true" />
            <Text weight="bold" size="lg">
              Review Agent
            </Text>
          </VStack>
          <Card padding={8} width="100%">
            <VStack gap={5}>
              <VStack gap={2}>
                <Heading level={1}>{title}</Heading>
                <Text color="secondary">
                  {mode === "complete"
                    ? "Finish registration with a password of 15-128 characters."
                    : mode === "register"
                      ? "Use an allowed email address. We’ll send a link to verify it and choose your password."
                      : "Review activity and administration for your team."}
                </Text>
              </VStack>
              {showForm && (
                <Form
                  onSubmit={(event) => {
                    event.preventDefault();
                    mutation.mutate();
                  }}
                >
                  {mode !== "complete" && (
                    <TextInput
                      label="Email address"
                      id="login-email"
                      type="email"
                      hasAutoFocus
                      isRequired
                      isDisabled={pending}
                      value={email}
                      onChange={(value) => {
                        setEmail(value);
                        setSent(false);
                      }}
                      {...({
                        autoComplete: "username",
                        required: true,
                        maxLength: 320,
                      } satisfies InputHTMLAttributes<HTMLInputElement>)}
                    />
                  )}
                  {mode !== "register" && (
                    <TextInput
                      label={
                        mode === "complete" ? "New password" : "Password"
                      }
                      id="login-password"
                      type="password"
                      isRequired
                      hasAutoFocus={mode === "complete"}
                      isDisabled={pending}
                      value={password}
                      onChange={setPassword}
                      {...({
                        autoComplete:
                          mode === "complete"
                            ? "new-password"
                            : "current-password",
                        required: true,
                        minLength: mode === "complete" ? 15 : undefined,
                        maxLength: 128,
                      } satisfies InputHTMLAttributes<HTMLInputElement>)}
                    />
                  )}
                  {mutation.isError && (
                    <Banner
                      key={mutation.submittedAt}
                      status="error"
                      title={
                        mode === "login"
                          ? "Could not sign in"
                          : "Could not complete registration"
                      }
                      description={mutation.error.message}
                    />
                  )}
                  {sent && (
                    <Text role="status">
                      If this email is allowed and has no account, a
                      verification link is on its way. Check your inbox and
                      spam folder. The link expires in 30 minutes. Wait one
                      minute before requesting another.
                    </Text>
                  )}
                  <Button
                    label={
                      mode === "complete"
                        ? "Create account and sign in"
                        : mode === "register"
                          ? sent
                            ? "Send another link"
                            : "Send verification link"
                          : "Sign in"
                    }
                    type="submit"
                    variant="primary"
                    isLoading={mutation.isPending}
                    isDisabled={pending}
                    width="100%"
                  />
                </Form>
              )}
              {mode === "register" &&
                registration.data &&
                provider.data &&
                !canRegister && (
                  <Text role="status">
                    Registration is currently unavailable. Contact your
                    administrator for an account.
                  </Text>
                )}
              {ssoMessage && (
                <Banner
                  status="error"
                  title="Could not complete organization sign-in"
                  description={ssoMessage}
                />
              )}
              {mode !== "complete" &&
                provider.data?.name &&
                (mode === "login" ||
                  provider.data.registration_enabled) && (
                  <VStack gap={4}>
                    {showForm && (
                      <Divider
                        label={
                          mode === "register"
                            ? "Or register with"
                            : "Or sign in with"
                        }
                      />
                    )}
                    <Button
                      label={`Continue with ${provider.data.name}`}
                      variant="secondary"
                      width="100%"
                      isLoading={sso.isPending}
                      isDisabled={pending}
                      onClick={() => sso.mutate()}
                    />
                    {sso.isError && (
                      <Banner
                        status="error"
                        title="Organization sign-in is unavailable"
                        description={sso.error.message}
                      />
                    )}
                  </VStack>
                )}
              {checkFailed(provider) && (
                <VStack gap={2}>
                  <Text role="alert" color="secondary">
                    Could not check organization sign-in.
                  </Text>
                  <Button
                    label="Check again"
                    variant="ghost"
                    isLoading={provider.isFetching}
                    onClick={() => void provider.refetch()}
                  />
                </VStack>
              )}
              {checkFailed(registration) && (
                <VStack gap={2}>
                  <Text role="alert" color="secondary">
                    Could not check whether registration is open.
                  </Text>
                  <Button
                    label="Check registration"
                    variant="ghost"
                    isLoading={registration.isFetching}
                    onClick={() => void registration.refetch()}
                  />
                </VStack>
              )}
              {mode !== "login" ? (
                <VStack gap={2}>
                  {mode === "complete" && (
                    <Button
                      label="Request a new registration link"
                      variant="ghost"
                      isDisabled={pending}
                      onClick={() => switchMode("register")}
                    />
                  )}
                  <Button
                    label="Back to sign in"
                    variant="ghost"
                    isDisabled={pending}
                    onClick={() => switchMode("login")}
                  />
                </VStack>
              ) : canRegister ? (
                <VStack gap={2} hAlign="center">
                  <Text type="supporting">Don’t have an account?</Text>
                  <Button
                    label="Register"
                    variant="ghost"
                    isDisabled={pending}
                    onClick={() => switchMode("register")}
                  />
                </VStack>
              ) : null}
            </VStack>
          </Card>
          <Text type="supporting">
            Ask your Review Agent administrator for an account or a password
            reset.
          </Text>
        </VStack>
      </Center>
    </main>
  );
}
