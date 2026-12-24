import type { components } from "./api.generated";

export type BuildInfo = components["schemas"]["BuildInfo"];
export type RepositoryPage = components["schemas"]["RepositoryPage"];
export type PullRequestGroup = components["schemas"]["PullRequestGroup"];
export type PullRequestPage = components["schemas"]["PullRequestPage"];
export type HistoryPage = components["schemas"]["HistoryPage"];
export type HistoryItem = components["schemas"]["HistoryItem"];
export type ReviewDetail = components["schemas"]["ReviewDetail"];
export type AccountPage = components["schemas"]["AccountPage"];
export type Overview = components["schemas"]["Overview"];
export type UsageReport = components["schemas"]["UsageReport"];
export type UsageRow = components["schemas"]["UsageRow"];
export type ActivityCounts = components["schemas"]["ActivityCounts"];
export type ActivityDay = components["schemas"]["ActivityDay"];
export type Operations = components["schemas"]["Operations"];
export type QueueStatus = components["schemas"]["QueueStatus"];
export type WorkerInstance = components["schemas"]["WorkerInstance"];
export type WorkerEventPage = components["schemas"]["WorkerEventPage"];
export type Account = components["schemas"]["Account"];
export type NewAccount = components["schemas"]["NewAccount"];
export type AccountUpdate = components["schemas"]["AccountUpdate"];
export type PasswordChange = components["schemas"]["PasswordChange"];
export type IdentityProvider = components["schemas"]["IdentityProvider"];
export type AccountIdentity = components["schemas"]["AccountIdentity"];
export type OIDCStart = components["schemas"]["OIDCStart"];

export type Team = components["schemas"]["Team"];
export type TeamPage = components["schemas"]["TeamPage"];
export type TeamMemberPage = components["schemas"]["TeamMemberPage"];
export type AuditPage = components["schemas"]["AuditPage"];
export type AuditEvent = components["schemas"]["AuditEvent"];
export type RepositoryRequestPage =
  components["schemas"]["RepositoryRequestPage"];
export type TeamRepositoryPage = components["schemas"]["TeamRepositoryPage"];

export class APIError extends Error {
  constructor(
    public status: number,
    message?: string,
    readonly writeFailure?: { detail: string | undefined; notStarted: boolean },
  ) {
    super(
      message ??
        (status === 401
          ? "Sign in to continue."
          : status === 422
            ? "These filters are invalid. Reset the filters and try again."
            : "Review data is unavailable. Retry shortly."),
    );
  }
}

export function isTemporaryFailure(error: Error) {
  return (
    !(error instanceof APIError) ||
    error.status === 408 ||
    error.status === 429 ||
    error.status >= 500
  );
}

export async function write<T = void>(
  path: string,
  method: "POST" | "PATCH" | "PUT",
  body?: unknown,
  signal?: AbortSignal,
): Promise<T> {
  const response = await fetch(path, {
    method,
    signal,
    credentials: "same-origin",
    headers: { "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (!response.ok) {
    const error: unknown = await response.json().catch(() => null);
    const detail =
      error &&
      typeof error === "object" &&
      "detail" in error &&
      typeof error.detail === "string"
        ? error.detail.trim() || undefined
        : undefined;
    throw new APIError(response.status, detail ?? "Check the submitted fields and try again.", {
      detail,
      notStarted: response.headers.get("Review-Agent-Write-Status") === "not-started",
    });
  }
  return response.status === 204
    ? (undefined as T)
    : (response.json() as Promise<T>);
}

export async function login(email: string, password: string): Promise<void> {
  const response = await fetch("/api/auth/login", {
    method: "POST",
    credentials: "same-origin",
    headers: { "Content-Type": "application/x-www-form-urlencoded" },
    body: new URLSearchParams({ username: email, password }),
  });
  if (!response.ok)
    throw new APIError(
      response.status,
      response.status === 400
        ? "Email or password is incorrect, or this account is disabled."
        : "Sign-in is unavailable. Please try again.",
    );
}

export async function read<T>(
  path: string,
  signal: AbortSignal,
  headers: Record<string, string> = {},
): Promise<T> {
  const response = await fetch(path, {
    signal,
    credentials: "same-origin",
    headers: { Accept: "application/json", ...headers },
  });
  if (!response.ok) throw new APIError(response.status);
  return response.json() as Promise<T>;
}

export async function readCurrentAccount(signal: AbortSignal): Promise<Account | null> {
  try {
    return await read<Account>("/api/me", signal);
  } catch (error) {
    // Anonymous is a settled session state. Keeping it as data preserves the
    // sign-in form while background account checks are in flight.
    if (error instanceof APIError && error.status === 401) return null;
    throw error;
  }
}
