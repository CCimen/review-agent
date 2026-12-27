import assert from "node:assert/strict";
import { after, before, test } from "node:test";
import { createElement } from "react";
import { renderToStaticMarkup, renderToReadableStream } from "react-dom/server";
import { createServer } from "vite";
import { QueryClient, QueryClientProvider, QueryObserver } from "@tanstack/react-query";
import { MemoryRouter, Routes, Route } from "react-router-dom";
import { readFile } from "node:fs/promises";

let server;
let ReviewMarkdown;
let ReviewPage;
let APIError;
let Users;
let RepositoryAccessPage;
let SettingsPage;
let QualityPage;
let HermesHealth;
let settingsDefaults;
let ScopeProvider;
let contextualTo;
let AuditLog;
let AuditJSON;
let ConnectionQuota;
let modelSuggestions;
let IntegrationsPage;
let OperationsPage;
let UsagePage;
let TeamDocumentationSection;
let RepositoryDocumentationSection;
let Members;
let RepositoryRequests;
let RepositoryReviewRequestersSection;
const account = (role = "owner", access_revision = 0) => ({
  id: "test-account",
  email: "owner@example.test",
  active: true,
  role,
  access_revision,
});
const scopedKey = (key, role = "viewer", revision = 0) => [
  ...key,
  "scoped",
  `test-account:${role}:${revision}:all:`,
];
before(async () => {
  server = await createServer({
    server: { middlewareMode: true },
    appType: "custom",
  });
  ({ ReviewMarkdown } = await server.ssrLoadModule("/src/reviewMarkdown.tsx"));
  ({ ScopeProvider, contextualTo } =
    await server.ssrLoadModule("/src/scope.tsx"));
  ({ ReviewPage } = await server.ssrLoadModule("/src/history.tsx"));
  ({ APIError } = await server.ssrLoadModule("/src/api.ts"));
  ({ Users } = await server.ssrLoadModule("/src/accounts/Users.tsx"));
  ({ RepositoryAccessPage } = await server.ssrLoadModule(
    "/src/repositories/RepositoryAccessPage.tsx",
  ));
  ({ SettingsPage } = await server.ssrLoadModule("/src/settings.tsx"));
  ({ QualityPage } = await server.ssrLoadModule("/src/quality.tsx"));
  ({ HermesHealth } = await server.ssrLoadModule("/src/deployment.tsx"));
  ({ AuditLog, AuditJSON } = await server.ssrLoadModule("/src/audit.tsx"));
  ({ ConnectionQuota } = await server.ssrLoadModule("/src/modelQuota.tsx"));
  ({ modelSuggestions } = await server.ssrLoadModule("/src/modelField.tsx"));
  ({ IntegrationsPage } = await server.ssrLoadModule("/src/integrations.tsx"));
  ({ OperationsPage } = await server.ssrLoadModule("/src/operations.tsx"));
  ({ UsagePage } = await server.ssrLoadModule("/src/usage.tsx"));
  ({ TeamDocumentationSection } = await server.ssrLoadModule("/src/documentation/TeamDocumentation.tsx"));
  ({ RepositoryDocumentationSection } = await server.ssrLoadModule("/src/documentation/RepositoryDocumentation.tsx"));
  ({ Members } = await server.ssrLoadModule("/src/teams/Members.tsx"));
  ({ RepositoryRequests } = await server.ssrLoadModule("/src/teams/RepositoryRequests.tsx"));
  ({ RepositoryReviewRequestersSection } = await server.ssrLoadModule("/src/reviewRequesters.tsx"));
  const contract = JSON.parse(
    await readFile(new URL("../openapi.json", import.meta.url), "utf8"),
  );
  settingsDefaults = Object.fromEntries(
    Object.entries(
      contract.components.schemas.DeploymentSettings.properties,
    ).map(([key, value]) => [key, value.default]),
  );
});
after(async () => {
  await server?.close();
});
const elements = (html, tag) =>
  html.match(new RegExp(`<${tag}\\b[^>]*>[\\s\\S]*?</${tag}>`, "g")) ?? [];
const textContent = (html) => html.replace(/<[^>]+>/g, "");
const button = (html, label) =>
  elements(html, "button").find((item) => textContent(item).includes(label)) ??
  "";

const render = (markdown) =>
  renderToStaticMarkup(
    createElement(ReviewMarkdown, {
      markdown,
      repository: "example/repository",
      headSha: "a".repeat(40),
    }),
  );

const testClient = () =>
  new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity } } });

const renderConsolePage = (component, cache, entry = "/", role = "owner") => {
  const client = testClient();
  for (const [key, value] of cache) client.setQueryData(key, value);
  const html = renderRoute(client, component, entry, role);
  client.clear();
  return html;
};

const renderRoute = (client, component, entry, role) =>
  renderToStaticMarkup(
    createElement(
      QueryClientProvider,
      { client },
      createElement(
        MemoryRouter,
        { initialEntries: [entry] },
        createElement(ScopeProvider, { current: account(role) }, component),
      ),
    ),
  );

const usage = {
  generated_at: "2026-09-10T10:00:00Z",
  window_start: "2026-09-03T10:00:00Z",
  window_end: "2026-09-10T10:00:00Z",
  dimension: "repository", sort: "requests", has_more: false,
  totals: {
    groups: 26, requests: 100, published_requests: 80, failed_requests: 5,
    manual_requests: 74, manual_requester_count: 12, active_days: 6, last_request_at: "2026-09-10T09:00:00Z",
    repository_count: 26, requester_count: 14, unknown_requester_requests: 2,
    started_attempts: 150, reported_attempts: 100,
    model_starts: 110, reported_model_starts: 95,
    prompt_tokens: 1000, completion_tokens: 250, total_tokens: 1250,
  },
  items: [{
    key: "repository:26", label: "example/api", team_id: null,
    repository: "example/api", requester: null,
    requests: 1, published_requests: 0, failed_requests: 0,
    manual_requests: 1, active_days: 1, last_request_at: "2026-09-09T15:00:00Z",
    repository_count: 1, requester_count: 0, unknown_requester_requests: 1,
    started_attempts: 1, reported_attempts: 0,
    model_starts: 0, reported_model_starts: 0,
    prompt_tokens: null, completion_tokens: null, total_tokens: null,
  }],
};

test("custom usage dates replace a rolling period and include the last UTC day", async () => {
  const { calendarFilter } = await server.ssrLoadModule("/src/ui.tsx");
  let period = { days: "7" };
  const dates = calendarFilter(period, (next) => { period = next; });
  dates.onChange({ start: "2026-03-31", end: "2026-04-01" });
  assert.deepEqual(period, {
    start: "2026-03-31T00:00:00.000Z",
    end: "2026-04-02T00:00:00.000Z",
  });
  const range = new URLSearchParams(period);
  const query = `${range}&dimension=repository&sort=requests&search=&offset=0&limit=25`;
  const report = { ...usage, window_start: period.start, window_end: period.end };
  const html = renderConsolePage(createElement(UsagePage), [
    [scopedKey(["usage", query], "owner"), report],
  ], `/usage?${range}`);
  assert.match(html, /example\/api/);
  assert.match(html, /2 requests have no recorded user/);
  assert.match(html, /74 manual · 6 active UTC days/);
  assert.match(html, /12 with manual starts/);
  assert.match(html, /1 active day · 1 manual/);
});

test("admin usage keeps totals across pages, unknown tokens and repository drilldown", (t) => {
  const href = (anchor) => {
    assert.ok(anchor, "Expected a usage drilldown link");
    const url = anchor.match(/href="([^"]+)"/)[1].replaceAll("&amp;", "&");
    return new URL(url, "https://console.invalid");
  };
  const params = "days=7&dimension=repository&sort=total_tokens&search=&offset=25&limit=25&requester=alice";
  const known = { requester_count: 1, unknown_requester_requests: 0 };
  const row = { ...usage.items[0], ...known };
  const ranked = { ...usage, sort: "total_tokens", totals: { ...usage.totals, ...known }, items: [row] };
  for (const role of ["owner", "admin"]) {
    const client = new QueryClient();
    t.after(() => client.clear());
    const key = scopedKey(["usage", params], role);
    client.setQueryData(key, ranked);
    const html = renderRoute(client, createElement(UsagePage),
      "/usage?days=7&offset=25&requester=alice&sort=total_tokens", role);
    const reports = client.getQueryCache().findAll({ queryKey: ["usage"] });
    assert.deepEqual(reports.map((report) => report.queryKey), [key]);
    assert.match(html, /100 of 150 job attempts/);
    assert.match(html, /95 of 110 model starts/);
    assert.match(html, /Not recorded/);
    assert.match(html, /0 of 1 job attempt/);
    assert.match(html, /No model starts recorded/);
    assert.match(html, /26–26 of 26 repositories/);
    assert.match(html, /aria-rowcount="26"/);
    assert.match(html, /aria-rowindex="26"/);
    const drill = elements(html, "a").find((a) => textContent(a) === "example/api");
    const link = href(drill);
    assert.equal(link.pathname, "/usage");
    assert.deepEqual(Object.fromEntries(link.searchParams), {
      dimension: "requester", repository: "example/api", days: "7",
      requester: "alice", sort: "total_tokens",
    });
    const query = "days=7&dimension=requester&sort=total_tokens&search=&offset=0&limit=25&repository=example%2Fapi&requester=alice";
    const report = renderConsolePage(createElement(UsagePage), [
      [scopedKey(["usage", query], role), {
        ...ranked, dimension: "requester", totals: { ...row, groups: 1 },
        items: [{ ...row, key: "user:alice", label: "alice", repository: null, requester: "alice" }],
      }],
    ], link.pathname + link.search, role);
    const history = href(elements(report, "a").find((a) => textContent(a).includes("all requesters")));
    assert.equal(history.pathname, "/history");
    assert.deepEqual(Object.fromEntries(history.searchParams), {
      repository: "example/api", start: usage.window_start, end: usage.window_end,
    });
    assert.match(html, /role="tablist"/);
    assert.match(html, /aria-controls="usage-panel-requester"/);
    assert.match(button(html, "Next"), /disabled/);
    assert.doesNotMatch(button(html, "Previous"), / disabled/);
  }
});

test("usage groups by the team at request time without opening its current repositories", async (t) => {
  const team = [["team", "12", "test-account:owner:0"], { id: 12, name: "Platform", role: "maintainer" }];
  const entry = "/usage?team_id=12&dimension=admission_team&repository=example/api";
  const request = await listRequest(t, UsagePage, entry, "usage", [team]);
  assert.equal(request.searchParams.get("team_id"), "12");
  assert.equal(request.searchParams.get("dimension"), "admission_team");
  request.searchParams.delete("team_id");
  const row = { ...usage.items[0], repository: null };
  const report = {
    ...usage, dimension: "admission_team",
    items: [
      { ...row, key: "admission_team:8", label: "Payments", team_id: 8 },
      { ...row, key: "unknown_admission_team", label: "Unknown team at admission" },
    ],
  };
  const html = renderConsolePage(createElement(UsagePage), [
    team, [["usage", request.searchParams.toString(), "scoped", "test-account:owner:0:12:maintainer"], report],
  ], entry);
  assert.match(textContent(html), /currently owned by Platform/);
  assert.match(html, /Payments/);
  assert.match(html, /Unknown team at admission/);
  assert.doesNotMatch(html, /href="\/(usage|history)\?/);
});

test("usage hides cached private data from global viewers and distinguishes loading from empty", async (t) => {
  const page = { dimension: "repository", sort: "requests", search: "", offset: "0", limit: "25" };
  const params = new URLSearchParams({ days: "30", ...page }).toString();
  const denied = renderConsolePage(createElement(UsagePage), [
    [scopedKey(["usage", params], "viewer"), usage],
  ], "/usage", "viewer");
  assert.doesNotMatch(denied, /example\/api|Recorded tokens|Known GitHub users/);
  const pending = renderConsolePage(createElement(UsagePage), [], "/usage");
  assert.match(pending, /Recorded tokens, loading/);
  assert.doesNotMatch(pending, /Not recorded|No matching usage|Nothing recorded yet/);
  const emptyReport = {
    ...usage, items: [], totals: {
      groups: 0, requests: 0, published_requests: 0, failed_requests: 0,
      repository_count: 0, requester_count: 0, unknown_requester_requests: 0,
      started_attempts: 0, reported_attempts: 0,
      model_starts: 0, reported_model_starts: 0,
      prompt_tokens: null, completion_tokens: null, total_tokens: null,
    },
  };
  const empty = renderConsolePage(createElement(UsagePage), [
    [scopedKey(["usage", params], "owner"), emptyReport],
  ], "/usage");
  assert.match(empty, /Nothing recorded yet/);
  assert.equal(button(empty, "Reset filters"), "");
  assert.doesNotMatch(empty, /Tokens reported for/);

  const { reportFilters } = await server.ssrLoadModule("/src/ui.tsx");
  const { usageReset } = await server.ssrLoadModule("/src/usage.tsx");
  const team = [["team", "12", "test-account:owner:0"], { id: 12, role: "maintainer" }];
  const range = { start: usage.window_start, end: usage.window_end };
  const filters = { search: "missing", purpose: "documentation", repository: "example/api", requester: "alice" };
  const current = new URLSearchParams({ team_id: "12", ...range, ...filters });
  const query = new URLSearchParams({ ...range, ...page, ...filters });
  const filtered = renderConsolePage(createElement(UsagePage), [
    team, [["usage", query.toString(), "scoped", "test-account:owner:0:12:maintainer"], emptyReport],
  ], `/usage?${current}`);
  assert.match(filtered, /No matching usage/);
  assert.ok(button(filtered, "Reset filters"));
  const navigate = t.mock.fn();
  reportFilters(current, navigate).update(usageReset);
  const [next] = navigate.mock.calls[0].arguments;
  assert.deepEqual(Object.fromEntries(next), { team_id: "12", days: "30" });
  const url = await listRequest(t, UsagePage, `/usage?${next}`, "usage", [team]);
  assert.equal(url.pathname, "/api/usage");
  assert.deepEqual(Object.fromEntries(url.searchParams), { team_id: "12", days: "30", ...page });

  const stalePage = renderConsolePage(createElement(UsagePage), [
    [scopedKey(["usage", params.replace("offset=0", "offset=100")], "owner"), { ...usage, items: [] }],
  ], "/usage?offset=100");
  assert.ok(button(stalePage, "Go to first page"));
  assert.doesNotMatch(stalePage, /Nothing recorded yet|No matching usage/);
});

test("queue health uses all worker reports and explains capacity waits with a truncated worker list", () => {
  const html = renderConsolePage(createElement(OperationsPage), [[
    ["operations"],
    {
      generated_at: "2026-09-09T12:00:00Z", stale_after_seconds: 90,
      workers: [], workers_truncated: true,
      queues: [{
        kind: "webhook", waiting: 2, due: 1, delayed: 1, leased: 0,
        expired_leases: 0, failed: 4, live_workers: 0, worker_capacity: 0,
        capacity_waiting: 1, cooldown_waiting: 0, cooldown_until: null,
        oldest_waiting_at: "2026-09-09T11:50:00Z",
        oldest_due_at: "2026-09-09T11:55:00Z",
        next_available_at: "2026-09-09T12:05:00Z",
        last_progress_at: "2026-09-09T11:49:00Z",
        last_terminal_reason: "review_permission_denied",
        last_terminal_at: "2026-09-09T11:48:00Z",
      }, {
        kind: "review", waiting: 3, due: 3, paused_due: 1, delayed: 0, leased: 0,
        expired_leases: 0, failed: 0, live_workers: 1, worker_capacity: 4,
      }],
    },
  ]]);
  assert.match(html, /Work is waiting without an online worker report/);
  assert.match(html, /Waiting for review capacity: 1/);
  assert.match(html, /Oldest due since/);
  assert.match(html, /Due now/);
  assert.match(html, /1 of 3 due jobs is blocked by a paused model connection/);
  assert.match(html, /href="\/model-connections"/);
  assert.doesNotMatch(html, /Ready to start/);
  assert.match(html, /Retained failures/);
  assert.doesNotMatch(html, /Worker list incomplete/);
});

test("integration management distinguishes report grants, content grants and revoked credentials", () => {
  const html = renderConsolePage(createElement(IntegrationsPage), [
    [
      scopedKey(["integrations", 0], "owner"),
      {
        items: [
          {
            id: 1,
            name: "Metrics <script>consumer</script>",
            deployment_wide: false,
            read_review_content: false,
            created_at: "2026-09-08T12:00:00Z",
            expires_at: "2026-10-08T12:00:00Z",
            revoked_at: null,
            teams: [{ id: 1, name: "Payments" }],
            state: "active",
          },
          {
            id: 2,
            name: "Retired consumer",
            deployment_wide: true,
            read_review_content: true,
            created_at: "2026-09-08T12:00:00Z",
            expires_at: "2026-10-08T12:00:00Z",
            revoked_at: "2026-09-08T13:00:00Z",
            teams: [],
            state: "revoked",
          },
        ],
        next_after_id: null,
      },
    ],
  ]);
  assert.match(html, /Users &amp; roles/);
  assert.match(html, /Metrics &lt;script&gt;consumer&lt;\/script&gt;/);
  assert.match(html, /Payments/);
  assert.match(html, /Reports only/);
  assert.match(html, /Reports and published content/);
  assert.match(html, /Entire deployment/);
  assert.match(html, /Revoked/);
  assert.equal(
    elements(html, "button").filter((item) => textContent(item) === "Revoke")
      .length,
    1,
  );
  assert.match(html, /Permissions are fixed/);
  assert.match(html, /Open the API reference/);
});

test("account quota preserves actual windows, small percentages, and shared scope", () => {
  const connection = {
    id: 1,
    revision: 2,
    team_id: null,
    state: "enabled",
    accounts: [{ provider: "openai-codex", revision: 1, verified: true }],
  };
  const html = renderConsolePage(
    createElement(ConnectionQuota, { connection }),
    [
      [
        scopedKey(["model-quota", 1, 2, 1], "owner"),
        {
          provider: "openai-codex",
          refreshing: false,
          stale: true,
          next_refresh_at: null,
          unavailable_reason: "provider_unavailable",
          snapshot: {
            fetched_at: 1788897600,
            plan: "Pro",
            reset_credits_available: 0,
            limit_reached_type: null,
            spend_control_reached: null,
            buckets: [
              {
                id: "codex",
                name: null,
                normal_model_slug: null,
                allowed: true,
                limit_reached: false,
                windows: [
                  {
                    kind: "primary",
                    used_percent: 0.5,
                    duration_seconds: 7200,
                    resets_at: 1900000000,
                  },
                  {
                    kind: "secondary",
                    used_percent: null,
                    duration_seconds: 259200,
                    resets_at: null,
                  },
                ],
              },
              {
                id: "other",
                name: "Other <script>bucket</script>",
                normal_model_slug: "other-model",
                allowed: null,
                limit_reached: null,
                windows: [],
              },
            ],
          },
        },
      ],
    ],
  );
  assert.match(html, /Totals include other teams/);
  assert.match(html, /View token usage/);
  assert.match(html, /99.5%/);
  assert.match(html, /0.5% used/);
  assert.match(html, /2 hours/);
  assert.match(html, /3 days/);
  assert.match(html, /Available usage resets: 0/);
  assert.match(html, /This reading may be out of date/);
  assert.match(html, /Unknown/);
  assert.match(html, /Other &lt;script&gt;bucket&lt;\/script&gt;/);
  assert.doesNotMatch(html, /<script>|Weekly|Session quota/);
});

test("quota without provider data remains unknown", () => {
  const connection = {
    id: 2,
    revision: 1,
    team_id: 7,
    state: "enabled",
    accounts: [{ provider: "openai-codex", revision: 1, verified: true }],
  };
  const html = renderConsolePage(
    createElement(ConnectionQuota, { connection }),
    [
      [
        scopedKey(["model-quota", 2, 1, 1], "owner"),
        {
          provider: "openai-codex",
          refreshing: false,
          stale: true,
          next_refresh_at: null,
          unavailable_reason: "provider_unavailable",
          snapshot: null,
        },
      ],
    ],
  );
  assert.match(html, /Quota is currently unknown/);
  assert.doesNotMatch(html, /0%|Available usage resets: 0/);
});

test("audit requires a purpose and justification before rendering records", () => {
  const html = renderConsolePage(createElement(AuditLog), []);
  assert.match(html, /Explain why you need access/);
  assert.match(html, /Purpose/);
  assert.match(html, /role="combobox"/);
  assert.match(html, /Select a purpose/);
  assert.match(button(html, "Access audit log"), /disabled=""/);
  assert.match(html, /minLength="10"/);
  assert.match(html, /0\/500/);
  assert.doesNotMatch(html, /Export matching events|Audit events<\/table>/);
});

test("audit event JSON preserves nested values and escapes untrusted content", () => {
  const event = {
    id: 42,
    action: "audit_viewed",
    reason: "Investigate <script>unsafe</script>",
    details: { purpose: "access_review", returned_count: 5 },
  };
  const html = renderToStaticMarkup(createElement(AuditJSON, { event }));
  assert.match(html, /View JSON · #42/);
  assert.match(html, /Copy JSON/);
  assert.match(textContent(html), /&quot;returned_count&quot;: 5/);
  assert.match(
    textContent(html),
    /&quot;purpose&quot;: &quot;access_review&quot;/,
  );
  assert.match(html, /&lt;script&gt;unsafe&lt;\/script&gt;/);
  assert.doesNotMatch(html, /<script>/);
});

test("access distinguishes GitHub scope from review activation and preserves disabled repositories", () => {
  const capability = {
    configured: true,
    default_profile: "default-standard",
    detail: "Configured",
  };
  const cache = [
    [
      ["access", "installations", 0],
      {
        capability,
        next_after_id: null,
        items: [
          {
            installation_id: 12,
            account: "example",
            account_type: "organization",
            repository_selection: "all",
            repository_activation: "explicit",
            status: "active",
            contents_permission: "read",
            issues_permission: "write",
            pull_requests_permission: "write",
            updated_at: "2026-09-08T08:00:00Z",
            activation_policy_changed_at: null,
          },
        ],
      },
    ],
    [
      ["access", "repositories", 0],
      {
        capability,
        next_after_id: null,
        items: [
          {
            repository_id: 5,
            repository: "example/repository",
            access: "available",
            enabled: false,
            automatic_activation_blocked: true,
            profile: null,
          },
          {
            repository_id: 6,
            repository: "example/new-repository",
            access: "available",
            enabled: false,
            automatic_activation_blocked: false,
            profile: null,
          },
        ],
      },
    ],
  ];
  const html = renderConsolePage(createElement(RepositoryAccessPage), cache);
  assert.match(html, /Refresh access/);
  assert.doesNotMatch(html, /Sync repositories|Next installations|Next repositories/);
  assert.match(html, /without assigning a team/);
  // A repository that was never enabled is not the same as one an admin disabled.
  assert.match(html, /example\/repository[\s\S]*?>Disabled<[\s\S]*?Automatic activation blocked/);
  assert.match(html, /example\/new-repository[\s\S]*?>Not enabled</);
  const trigger = (markup) => elements(markup, "button").find((item) => textContent(item).includes("Add repository")) ?? "";
  assert.match(trigger(html), /aria-expanded="false"/);
  // The Repositories page's Add repository action opens the form directly.
  assert.match(trigger(renderConsolePage(createElement(RepositoryAccessPage), cache, "/access?add=1")), /aria-expanded="true"/);
  assert.match(html, /Last recorded GitHub access/);
  assert.match(html, /All repositories/);
  assert.match(html, /Only explicitly enabled repositories/);
  assert.match(html, /Automatic activation blocked/);
  assert.match(html, /Add repository/);
  assert.match(html, /value="default-standard"/);
  assert.match(html, /Check live GitHub status/);
});

test("a successful membership retry waits for the parent to render the confirmed access", () => {
  const identity = "test-account:member:0";
  const teamKey = ["team", "3", identity];
  const team = { id: 3, name: "Platform", role: "maintainer" };
  // Render the previous props against the fresh cache, before React updates the parent.
  const renderRetry = (revision, role) => renderConsolePage(
    createElement(Members, { team, maintain: true }),
    [
      [["me"], account("member", revision)],
      [["teams", "selector", identity], { total: 1, items: [team] }],
      [teamKey, { ...team, role }],
      [["membership-access", ...teamKey], true],
    ],
    "/teams/3?tab=members", "member",
  );
  for (const html of [renderRetry(1, "maintainer"), renderRetry(0, "viewer")]) {
    assert.match(html, /Checking team access/);
    assert.equal(button(html, "Add or change a member"), "");
  }
  assert.ok(button(renderRetry(0, "maintainer"), "Add or change a member"));
});

test("teams follow requests to their outcome while the platform queue starts with pending work", () => {
  const request = (id, status, decision_reason = null) => ({
    id, team_id: 3, team_name: "Platform", repository_name: `example/repo-${id}`,
    status, reason: "Repository access requested", submitted_at: "2026-09-29T10:00:00Z",
    decision_reason, decided_at: decision_reason ? "2026-09-29T11:00:00Z" : null,
  });
  const page = { items: [request(1, "pending"), request(2, "rejected", "Owned by the payments team")], pending: 1, next_before_id: null };
  const teamPage = (maintain) =>
    renderConsolePage(
      createElement(RepositoryRequests, { team: { id: 3, name: "Platform", role: maintain ? "maintainer" : "viewer" }, maintain }),
      [
        // Two teams keep the member in the "all" scope instead of auto-selecting one.
        [["teams", "selector", "test-account:member:0"], { total: 2, items: [], next_after_id: null }],
        [["repository-requests", 3, "", null, "scoped", "test-account:member:0:all:"], page],
      ],
      "/",
      "member",
    );
  const maintainer = teamPage(true);
  assert.match(maintainer, /Rejected/);
  assert.match(maintainer, /Decision: Owned by the payments team/);
  assert.match(maintainer, /Pending/);
  assert.ok(button(maintainer, "Withdraw request"));
  assert.equal(button(maintainer, "Approve repository"), "");
  assert.equal(button(maintainer, "Reject request"), "");
  const viewer = teamPage(false);
  assert.equal(button(viewer, "Withdraw request"), "");
  const queue = renderConsolePage(createElement(RepositoryRequests), [
    [["repository-requests", undefined, "pending", null, "scoped", "test-account:owner:0:all:"], { ...page, items: [request(1, "pending")] }],
  ]);
  assert.doesNotMatch(queue, /Rejected/);
  for (const label of ["Approve repository", "Reject request", "Withdraw request"])
    assert.ok(button(queue, label), label);
});

test("settings expose saved operational defaults and distinguish older startup observations", () => {
  const settings = { ...settingsDefaults, model: "gpt-demo", job_retry_seconds: 47 };
  const data = {
    settings,
    defaults_revision: "a".repeat(64),
    revision: 2,
    history: [{
      id: 2,
      actor: "owner",
      reason: "Updated retry delay",
      created_at: "2026-09-08T09:00:00Z",
      settings,
    }],
    next_before_id: null,
    startup_loads: [
      {
        service: "publisher",
        hostname: "publisher-1",
        revision: 1,
        loaded_at: "2026-09-08T08:00:00Z",
      },
    ],
  };
  const html = renderConsolePage(createElement(SettingsPage), [
    [["deployment-settings", "test-account", 0], data],
    [
      ["provider-models"],
      {
        capability: { configured: true },
        items: [{ provider: "openai-codex", model: "gpt-demo" }],
      },
    ],
  ]);
  assert.match(
    button(html, "Advanced operational settings"),
    /aria-expanded="false"/,
  );
  assert.match(html, /value="47"/);
  assert.doesNotMatch(html, /<datalist/);
  assert.match(html, /gpt-demo/);
  assert.match(html, /The provider checks access when a review runs/);
  assert.match(html, /1 model listed/);
  assert.match(html, /Older settings loaded/);
  assert.match(html, /Updated retry delay/);
  assert.match(html, /No unsaved changes/);
});

test("settings keep the saved model visible while Hermes lists no models", () => {
  const data = {
    settings: { ...settingsDefaults, model: "retired-model" },
    revision: 2,
    history: [],
    next_before_id: null,
    startup_loads: [],
  };
  const pages = [
    [["deployment-settings", "test-account", 0], data],
    [["deployment-settings", "other-owner", 0, 2], {
      ...data, revision: 3, settings: { ...data.settings, model: "other-model" },
    }],
  ];
  const loading = renderConsolePage(createElement(SettingsPage), pages);
  assert.match(loading, /retired-model/);
  assert.match(loading, /Loading model suggestions/);
  assert.match(loading, /Saving and restoring are unavailable/);
  const unavailable = renderConsolePage(createElement(SettingsPage), [
    ...pages,
    [["provider-models"], { capability: { configured: false }, items: [] }],
  ]);
  assert.match(unavailable, /retired-model/);
  assert.match(unavailable, /No suggestions for this provider/);
});

test("model suggestions put the exact name first when many models match", () => {
  const catalog = Array.from({ length: 13 }, (_, n) => `review-model-${n}`);
  const listed = modelSuggestions([...catalog, "review-model"], "review-model");
  assert.equal(listed.length, 12);
  assert.deepEqual(listed[0], { id: "review-model", label: "review-model" });
  const unlisted = modelSuggestions(catalog, " review-model ");
  assert.equal(unlisted.length, 12);
  assert.deepEqual(unlisted[0], { id: "review-model", label: "Use “review-model”" });
});

test("quality shows feedback denominators and an empty report state without implying accuracy", () => {
  const html = renderConsolePage(
    createElement(QualityPage, { current: { role: "viewer" } }),
    [
      [
        scopedKey(["quality", "report", "days=30&purpose=code"], "owner"),
        {
          published_findings: 12,
          false_positive_signals: { count: 0, denominator: 12 },
          scope_confusion_signals: { count: 0, denominator: 3 },
          missed_issue_signals: { count: 0, denominator: 3 },
          triage_backlog: 0,
          oldest_triage_backlog_seconds: null,
          cohorts: [],
        },
      ],
      [
        scopedKey(["quality", "feedback", "limit=50&offset=0&purpose=code"], "owner"),
        { items: [], total: 0, pending: 0, next_offset: null, offset: 0 },
      ],
    ],
  );
  assert.match(html, /12 published findings in this period/);
  assert.match(html, /3 completed reviews in this period/);
  assert.match(html, /No missed issues reported/);
  assert.match(html, /without feedback have not been assessed/);
  assert.match(html, /href="\/history\?days=30&amp;status=published&amp;purpose=code"/);
});

test("engine readiness remains distinct from a successful provider request", () => {
  const html = renderConsolePage(createElement(HermesHealth), [
    [
      ["hermes-runtime"],
      {
        capability: { configured: true },
        runtime: {
          status: "degraded",
          version: "0.21.0",
          model: "gpt-test",
          active_agents: 2,
          busy: true,
          drainable: true,
          chat_available: true,
          checks: [{ name: "disk", status: "degraded" }],
        },
      },
    ],
  ]);
  assert.match(html, /Needs attention/);
  assert.match(html, /Disk space/);
  assert.match(html, /0\.21\.0/);
  assert.match(html, /They do not send a model request/);
});

test("published findings retain Markdown, tables, code and native fix-brief disclosure", () => {
  const html = render(
    "## Review\n\n### F1: High · Handle cancellation\n\n[Source](src/job.py)\n\n| Priority | Finding |\n| --- | --- |\n| High | Cancellation |\n\n<details>\n<summary>Fix brief</summary>\n\n```python\nfinally: cleanup()\n```\n\n</details>",
  );
  assert.match(html, /<h3[^>]*>F1: High · Handle cancellation<\/h3>/);
  assert.match(html, /<table[^>]*aria-label="Review table"/);
  assert.match(button(html, "Fix brief"), /aria-expanded="false"/);
  assert.match(textContent(html), /finally: cleanup\(\)/);
  assert.match(
    html,
    /href="https:\/\/github.com\/example\/repository\/blob\/a{40}\/src\/job.py"/,
  );
  assert.match(html, /opens in a new tab/);
});

test("untrusted published content cannot execute HTML, submit forms or load remote images", () => {
  const html = render(
    '## Finding\n\n<script>alert(1)</script>\n\n<img src="https://tracker.test/pixel" onerror="alert(1)">\n\n[unsafe](javascript:alert%281%29)\n\n<a href="data:text/html,attack" onclick="alert(1)">link</a>\n\n<iframe src="https://tracker.test/frame"></iframe>\n\n<form action="/api/users"><input name="role" value="admin"><button>Submit</button></form>\n\n![tracking](https://tracker.test/markdown-pixel)\n\n<p style="position:fixed" id="main">Visible evidence</p>',
  );
  assert.match(html, /Visible evidence/);
  assert.doesNotMatch(html, /<(script|img|iframe|form|input|button)\b/);
  assert.doesNotMatch(
    html,
    /\b(onerror|onclick|style)=|href="(?:javascript|data):|id="main"/,
  );
  assert.doesNotMatch(html, /tracker\.test/);
});

const request = {
  purpose: "code",
  id: 24,
  repository: "example/repository",
  pr_number: 721,
  state: "published",
  phase: "posted",
  findings_count: 3,
  started_at: "2026-09-07T12:00:00Z",
  posted_at: "2026-09-07T12:46:24Z",
  completed_at: "2026-09-07T12:46:24Z",
  last_heartbeat_at: "2026-09-07T12:46:24Z",
  head_sha: "a".repeat(40),
  base_sha: "b".repeat(40),
  previous_head_sha: "c".repeat(40),
  failure_code: null,
  job_failure_code: null,
  publication_failure_code: null,
  next_attempt_at: null,
  quota_wait_until: null,
  model_connection_paused: null,
  recovered: false,
  is_latest: true,
  publication_superseded: false,
  attempt_count: 1,
  max_attempts: 3,
  usage: {
    started_attempts: 2,
    reported_attempts: 1,
    prompt_tokens: 8000,
    completion_tokens: 4345,
    total_tokens: 12345,
  },
  coverage: {
    state: "incomplete",
    registration_complete: true,
    changed_files_reported: 237,
    changed_files_registered: 237,
    changed_paths_with_complete_diff: 213,
    unseen_paths: 12,
    truncated_paths: 8,
    unavailable_paths: 4,
  },
};
const review = {
  item: request,
  markdown: "### F1: Handle cancellation",
  content_truncated: false,
  publication_links: [
    {
      label: "Open published review on GitHub",
      url: "https://github.com/example/repository/pull/721#issuecomment-123",
    },
  ],
  links_truncated: false,
  requests: [request],
  next_cursor: null,
};
const readerEntry = "/history/24?days=7&status=published&before_id=99";
const renderReader = async (client, role = "viewer", revision = 0, entry = readerEntry) => {
  const stream = await renderToReadableStream(
    createElement(
      QueryClientProvider,
      { client },
      createElement(
        MemoryRouter,
        {
          initialEntries: [entry],
        },
        createElement(
          ScopeProvider,
          { current: account(role, revision) },
          createElement(
            Routes,
            null,
            createElement(Route, {
              path: "/history/:runId",
              element: createElement(ReviewPage),
            }),
          ),
        ),
      ),
    ),
  );
  await stream.allReady;
  return new Response(stream).text();
};

test("a paused connection takes priority over quota and retry times", async () => {
  const client = testClient();
  const queued = {
    ...request,
    state: "queued",
    posted_at: null,
    completed_at: null,
    quota_wait_until: "2026-09-08T15:40:00Z",
    attempt_count: 0,
  };
  client.setQueryData(scopedKey(["review", "24", null]), {
    ...review,
    item: queued,
    markdown: null,
    requests: [queued],
  });
  const html = await renderReader(client);
  assert.match(html, /Waiting for account quota/);
  assert.match(html, /next quota check is due/);
  assert.match(html, /provider confirms quota is available/);

  for (const timing of [
    { quota_wait_until: null, next_attempt_at: null },
    { quota_wait_until: queued.quota_wait_until, next_attempt_at: "2026-09-10T12:00:00Z" },
  ]) {
    const paused = { ...queued, ...timing, model_connection_paused: true };
    client.setQueryData(scopedKey(["review", "24", null], "admin"), {
      ...review, item: paused, markdown: null, requests: [],
    });
    const blocked = await renderReader(client, "admin");
    assert.match(blocked, /model connection is paused/);
    assert.doesNotMatch(blocked, /Next attempt due|next quota check|Work resumes/);
  }
  client.clear();
});

test("review progress distinguishes delayed delivery, expired leases and actual phases", async () => {
  const inventory = {
    ...request.coverage,
    registration_complete: false,
    changed_files_reported: 20000,
    changed_files_registered: 3000,
    changed_paths_with_complete_diff: 2700,
  };
  for (const [changes, expected, summary] of [
    [{ state: "queued", phase: "reviewing", next_attempt_at: "2026-09-10T12:00:00Z" }, /Next attempt/],
    [
      { state: "running", phase: "collecting_diff", coverage: inventory },
      /Reading changes/, /3,000 of 20,000 changed files listed\. 2,700 complete diffs available\./,
    ],
    [
      { state: "running", phase: "reviewing", coverage: { ...inventory, changed_files_registered: 20000 } },
      /Reviewing code/, /File list unconfirmed/,
    ],
    [
      {
        state: "running",
        phase: "reviewing",
        coverage: {
          ...request.coverage,
          state: "complete",
          changed_files_reported: 1,
          changed_files_registered: 1,
          changed_paths_with_complete_diff: 1,
        },
      },
      /Reviewing code/, /1 changed file listed\. 1 complete diff available\./,
    ],
    [{ state: "running", phase: "reviewing", purpose: "documentation" }, /Reviewing documentation/],
    [
      {
        state: "running",
        phase: "collecting_diff",
        coverage: {
          ...inventory,
          state: "unknown",
          changed_files_reported: null,
          changed_files_registered: 0,
          changed_paths_with_complete_diff: 0,
        },
      },
      /Reading changes/,
    ],
    [{ state: "publishing", phase: "publishing", next_attempt_at: "2026-09-10T12:00:00Z", publication_failure_code: "github_rate_limited" }, /Publication retry scheduled/],
    [{ state: "stalled", phase: "reviewing" }, /Worker lease expired/],
  ]) {
    const client = testClient();
    const item = { ...request, posted_at: null, completed_at: null, ...changes };
    client.setQueryData(scopedKey(["review", "24", null]), {
      ...review, item, markdown: null, requests: [item],
    });
    const html = await renderReader(client);
    assert.match(html, expected);
    const result = textContent(elements(html, "section")[0]).split("Execution details")[0];
    if (summary) assert.match(result, summary);
    else assert.doesNotMatch(result, /complete diffs?/i);
    assert.doesNotMatch(html, /role="progressbar"|Check the changed files on GitHub/);
    if (item.state === "stalled") assert.doesNotMatch(html, /Review in progress/);
    client.clear();
  }
});

test("superseded requests distinguish a later request of the same purpose from a changed PR alone", async () => {
  const client = testClient();
  const item = {
    ...request, state: "superseded", posted_at: null,
    failure_code: "snapshot_superseded", is_latest: false,
  };
  const docs = { ...request, purpose: "documentation", id: 27 };
  const latest = { ...request, id: 26 };
  const render = async (selected, requests, entry = readerEntry) => {
    const params = new URL(entry, "https://console.invalid").searchParams;
    const purpose = params.get("purpose");
    const key = ["review", "24", params.get("requests_before"), ...(purpose ? [purpose] : [])];
    client.setQueryData(scopedKey(key), {
      ...review, item: selected, requests, markdown: selected.posted_at ? review.markdown : null,
    });
    const html = await renderReader(client, "viewer", 0, entry);
    return elements(html, "section").find((s) => s.includes('aria-label="Review request 24"'));
  };
  const replaced = await render(item, [docs, latest, item]);
  assert.match(replaced, /href="\/history\/26\?days=7&amp;status=published&amp;before_id=99"/);
  assert.doesNotMatch(replaced, /history\/27|Check the changed files on GitHub|pull request changed/);
  const unfiltered = await render(item, [docs]);
  assert.match(unfiltered, /href="\/history\/24\?[^"]*purpose=code"/);
  const filtered = await render(
    item, [{ ...docs, id: 23 }], readerEntry + "&purpose=documentation&requests_before=25",
  );
  const fallback = elements(filtered, "a").find((a) => textContent(a).includes("Show newest code"));
  assert.ok(fallback, "Expected a link to the newest code requests");
  const destination = fallback.match(/href="([^"]+)"/)[1].replaceAll("&amp;", "&");
  const url = new URL(destination, "https://console.invalid");
  assert.equal(url.pathname, "/history/24");
  assert.deepEqual(Object.fromEntries(url.searchParams), {
    days: "7", status: "published", before_id: "99", purpose: "code",
  });
  const newest = await render(item, [latest, item], destination);
  assert.match(newest, /href="\/history\/26\?/);

  const published = { ...request, publication_superseded: true, is_latest: false };
  const earlier = await render(published, [latest, published]);
  assert.match(earlier, /href="\/history\/26\?/);
  assert.match(textContent(earlier), /A later review replaced this publication/);
  assert.match(textContent(earlier), /Open latest code review request #26/);
  assert.match(textContent(earlier), /F1: Handle cancellation/);
  assert.doesNotMatch(earlier, /Stopped before publication/);

  const stopped = await render({ ...item, is_latest: true }, [docs]);
  assert.match(textContent(stopped), /No later code review request/);
  assert.doesNotMatch(stopped, /Select a later request|history\/27/);
  client.clear();
});

test("review destination leads with publication and coverage, preserves filters and exposes diagnostics separately", async () => {
  const client = testClient();
  client.setQueryData(scopedKey(["review", "24", null]), review);
  const html = await renderReader(client);
  assert.match(
    html,
    /href="\/history\?days=7&amp;status=published&amp;before_id=99"/,
  );
  assert.match(html, /#issuecomment-123/);
  const result = textContent(elements(html, "section")[0]);
  assert.match(result, /Published · Incomplete coverage/);
  assert.match(result, /Complete diffs for 213 of 237 changed files/);
  assert.match(result, /12 not fetched · 8 partially fetched · 4 unavailable/);
  assert.match(result, /Check the changed files on GitHub.*Recorded tokens/);
  assert.match(html, /46 min 24 s/);
  assert.match(html, /Recorded tokens/);
  assert.match(html, /12,345 total/);
  assert.match(textContent(html), /8,000 prompt · 4,345 completion/);
  assert.match(
    textContent(html),
    /Partial · 1 of 2 attempts reported across all jobs/,
  );
  assert.match(html, /Attempts for one job/);
  assert.match(html, /aria-current="page"/);
  assert.match(button(html, "Execution details"), /aria-expanded="false"/);
  assert.ok(
    html.indexOf("F1: Handle cancellation") < html.indexOf("Execution details"),
  );
  assert.match(html, /<table[^>]*aria-label="Requests, newest first"/);
  assert.match(html, /<thead[\s\S]*?Request[\s\S]*?Result[\s\S]*?<\/thead>/);
  assert.match(textContent(elements(html, "tbody")[0]), /Request #24/);
  client.clear();
});

test("a request removed by retention does not continue displaying its cached publication", async () => {
  const client = testClient();
  const queryKey = scopedKey(["review", "24", null]);
  client.setQueryData(queryKey, review);
  await assert.rejects(
    client.fetchQuery({
      queryKey,
      queryFn: async () => {
        throw new APIError(404);
      },
    }),
  );
  const html = await renderReader(client);
  assert.match(html, /Review request not found/);
  assert.doesNotMatch(html, /F1: Handle cancellation|Recorded publication/);
  client.clear();
});

test("zero findings reflect file coverage in both the published result and its history row", async () => {
  for (const [state, expected] of [
    ["incomplete", /File list unconfirmed/],
    ["unknown", /Changed file count unknown/],
    ["complete", null],
  ]) {
    const client = testClient();
    const item = {
      ...request, findings_count: 0,
      coverage: {
        ...request.coverage, state,
        registration_complete: state === "complete",
        changed_files_reported: state === "unknown" ? null : 237,
        changed_paths_with_complete_diff: 237,
        unseen_paths: 0, truncated_paths: 0, unavailable_paths: 0,
      },
    };
    client.setQueryData(scopedKey(["review", "24", null]), {
      ...review, item, requests: [item], markdown: null,
    });
    const html = await renderReader(client);
    for (const tag of ["section", "tbody"]) {
      const fragment = elements(html, tag)[0];
      if (expected) {
        assert.match(fragment, /Published ·/);
        assert.match(fragment, expected);
        assert.match(fragment, />0 findings reported</);
      } else {
        assert.match(fragment, />Published</);
        assert.match(fragment, />0 findings</);
        assert.doesNotMatch(fragment, /role="alert"|File list unconfirmed|Changed file count unknown/);
      }
    }
    assert.doesNotMatch(html, /237 of 237|0 not fetched|0 unavailable/);
    client.clear();
  }
});

test("queued reviews expose contextual admin actions without premature coverage or duplicate waiting content", async () => {
  const client = testClient();
  const queued = {
    ...request,
    state: "queued",
    phase: "accepted",
    posted_at: null,
    completed_at: null,
    usage: {
      started_attempts: 0, reported_attempts: 0,
      prompt_tokens: null, completion_tokens: null, total_tokens: null,
    },
    coverage: {
      ...request.coverage,
      registration_complete: true,
      changed_paths_with_complete_diff: 0,
    },
  };
  client.setQueryData(scopedKey(["review", "24", null], "admin"), {
    can_maintain: true,
    ...review,
    item: queued,
    requests: [queued],
    markdown: null,
  });
  client.setQueryData(scopedKey(["run-controls", 24], "admin"), {
    run: {
      id: 24,
      status: "running",
      phase: "accepted",
      last_heartbeat_at: request.last_heartbeat_at,
    },
    job: {
      id: 1,
      status: "queued",
      lease_generation: 0,
      available_at: request.started_at,
    },
    actions: {
      release_retry: {
        available: false,
        reason: "Only delayed retries can be released.",
      },
      cancel: { available: true, reason: "Cancel this review." },
      mark_stalled: {
        available: true,
        reason: "Mark failed if the worker heartbeat is stale.",
      },
    },
    audit: [],
  });
  const html = await renderReader(client, "admin");
  assert.doesNotMatch(html, /Waiting for a worker/);
  assert.doesNotMatch(html, /0 of 0 attempts/);
  assert.doesNotMatch(
    html,
    /Complete diffs were available|may leave changes unreviewed|Review not published yet/,
  );
  assert.match(html, /aria-haspopup="dialog"[^>]*>[\s\S]*?Review actions/);
  assert.match(button(html, "Advanced actions"), /aria-expanded="false"/);
  assert.match(html, /Cancel review/);
  assert.doesNotMatch(html, />Remove retry delay<|>Run controls</);
  assert.ok(html.indexOf("Review actions") < html.indexOf("Execution details"));
  client.setQueryData(scopedKey(["review", "24", null]), {
    ...review,
    item: queued,
    requests: [queued],
    can_maintain: false,
    markdown: null,
  });
  const viewer = await renderReader(client);
  assert.doesNotMatch(viewer, /Review actions|Cancel review/);
  client.clear();
});

test("user management has Settings navigation and retains account totals and creation", () => {
  const users = { items: [], total: 12, admin_count: 3, disabled_count: 2, has_more: false };
  const html = renderConsolePage(
    createElement(Users, { current: account() }),
    [[["users", 0], users]],
    "/users",
  );
  assert.match(html, /aria-label="Settings views"/);
  assert.match(html, /href="\/settings"/);
  assert.match(
    html,
    /<a(?=[^>]*aria-current="(?:page|true)")(?=[^>]*href="\/users")[^>]*>[\s\S]*?Users &amp; roles[\s\S]*?<\/a>/,
  );
  assert.match(html, /Add user/);
  assert.match(html, /Accounts/);
  assert.match(html, />12</);
  assert.doesNotMatch(html, /Neither role changes reviews or jobs/);
});

test("navigation keeps team and reporting period while leaving page filters local", () => {
  assert.deepEqual(
    contextualTo(
      "/quality?repository=example%2Frepository",
      "?team_id=12&days=7&status=failed&before_id=99",
    ),
    {
      pathname: "/quality",
      search: "?repository=example%2Frepository&team_id=12&days=7",
    },
  );
  for (const [target, current, expected] of [
    ["/history", "?start=a&end=b&days=30&offset=25", { start: "a", end: "b" }],
    ["/history?days=7", "?start=a&end=b", { days: "7" }],
    ["/history?start=a&end=b", "?days=90", { start: "a", end: "b" }],
    ["/history?purpose=", "?purpose=documentation&team_id=12&days=7", { team_id: "12", days: "7" }],
    ["/history", "?purpose=documentation", { purpose: "documentation" }],
  ]) {
    const { search } = contextualTo(target, current);
    assert.deepEqual(Object.fromEntries(new URLSearchParams(search)), expected);
  }
  assert.equal(
    contextualTo("https://github.com/example/repository", "?team_id=12"),
    "https://github.com/example/repository",
  );
});

test("assignment links leave an empty team scope but keep period and purpose", async () => {
  const { TeamsPage } = await server.ssrLoadModule("/src/teams/TeamsPage.tsx");
  const { TeamDetail } = await server.ssrLoadModule("/src/teams/TeamDetail.tsx");
  const team = { id: 12, name: "Platform", repository_count: 0 };
  const scope = "test-account:owner:0:12:";
  const cache = [
    [["team", "12", "test-account:owner:0"], team],
    [["teams", "list", "", "0", "scoped", scope], { items: [team], total: 1 }],
    [["team-repositories", 12, 0, "scoped", scope], { items: [] }],
  ];
  for (const [page, path, label] of [
    [TeamsPage, "/teams", "Assign repositories"],
    [TeamDetail, "/teams/12", "Assign a repository"],
  ]) {
    const html = renderConsolePage(createElement(page), cache, `${path}?team_id=12&days=7&purpose=code`);
    const link = elements(html, "a").find((a) => textContent(a) === label);
    assert.match(link ?? "", /href="\/repositories\?days=7&amp;purpose=code"/, label);
  }
});

test("daily statistics label UTC publication days and exclude the ending midnight", async () => {
  const { OverviewPage } = await server.ssrLoadModule("/src/overview.tsx");
  const counts = {
    requests: 1, published_reviews: 1, reviewed_prs: 1, failed_requests: 0,
    median_publication_seconds: 1, p95_publication_seconds: 1, total_tokens: null,
  };
  for (const [start, end, expected] of [
    ["2026-09-03T00:00:00Z", "2026-09-04T00:00:00Z", "1 of 1 days"],
    ["2026-09-04T00:00:00Z", "2026-09-05T12:00:00Z", "1 of 2 days"],
  ]) {
    const params = new URLSearchParams({ start, end }).toString();
    const html = renderConsolePage(createElement(OverviewPage), [
      [scopedKey(["overview", params], "owner"), {
        window_start: start, window_end: end, retained_since: "2026-09-01T00:00:00Z",
        window: counts, lifetime: counts, recent_failure_reasons: [],
        daily_publications: [{ date: start.slice(0, 10), published_reviews: 1 }],
      }],
    ], `/overview?${params}`);
    const label = new Date(start).toLocaleDateString(undefined, {
      month: "short", day: "numeric", timeZone: "UTC",
    });
    assert.equal(textContent(html).match(/\d+ of \d+ days/)?.[0], expected);
    assert.ok(elements(html, "li").some((item) => textContent(item).includes(label)), label);
  }
});

test("a membership revision cannot reuse the previous scope's cached review", async () => {
  const client = testClient();
  client.setQueryData(scopedKey(["review", "24", null]), review);
  const before = await renderReader(client);
  assert.match(before, /F1: Handle cancellation/);
  const after = await renderReader(client, "viewer", 1);
  assert.doesNotMatch(after, /F1: Handle cancellation|Recorded publication/);
  client.clear();
});

test("members with one team need no selector; multiple teams and platform admins can switch", async () => {
  const { ScopeSelector } = await server.ssrLoadModule("/src/scope.tsx");
  const renderSelector = (role, teams) => {
    const page = { total: teams.length, items: teams, next_after_id: null };
    return renderConsolePage(
      createElement(ScopeSelector),
      [[["teams", "selector", `test-account:${role}:0`], page]],
      "/teams",
      role,
    );
  };
  const teams = [
    { id: 10, name: "Payments", repository_count: 3, role: "viewer" },
    { id: 20, name: "Service desk", repository_count: 1, role: "maintainer" },
  ];
  const single = renderSelector("member", teams.slice(0, 1));
  assert.match(single, /Payments/);
  assert.doesNotMatch(
    single,
    /Switch team|popoverTarget|popovertarget|All teams/,
  );
  const multiple = renderSelector("member", teams);
  assert.match(multiple, /Switch team/);
  assert.match(multiple, /All my teams/);
  for (const role of ["admin", "owner"]) {
    const platform = renderSelector(role, teams.slice(0, 1));
    assert.match(platform, /Switch team/);
    assert.match(platform, /All teams/);
    assert.match(platform, /aria-haspopup="dialog"/);
  }
});

test("activity keeps request metadata and does not report unpublished findings", async () => {
  const { ActivityPage } = await server.ssrLoadModule("/src/activity.tsx");
  const { ReviewResult } = await server.ssrLoadModule("/src/reviewProgress.tsx");
  const recovered = {
    ...request,
    id: 25,
    state: "failed",
    phase: "failed",
    posted_at: null,
    findings_count: 99,
    max_attempts: null,
    failure_code: "job_retry_exhausted",
    recovered: true,
  };
  const compact = renderToStaticMarkup(createElement(ReviewResult, { item: recovered }));
  assert.match(compact, /The review worker used all its retry attempts/);
  assert.match(compact, /Later review published/);
  assert.doesNotMatch(compact, /99 findings/);
  const html = renderConsolePage(createElement(ActivityPage), [
    [
      scopedKey(["activity", "days=30&status=all&limit=50"], "owner"),
      {
        items: [
          { ...request, findings_count: 7 },
          recovered,
        ],
        total: 2,
        next_cursor: 24,
      },
    ],
  ]);
  assert.match(html, /aria-label="Review requests"/);
  for (const label of [
    "Pull request",
    "State",
    "Progress",
    "Commit",
    "Findings",
    "Job attempts",
    "Recorded tokens",
    "Last activity",
  ])
    assert.match(html, new RegExp(`>${label}<`));
  assert.match(html, /href="\/history\/24"/);
  assert.match(html, />Published<\/span>/);
  assert.match(html, />Failed<\/span>/);
  assert.match(html, />7<\/td>/);
  assert.doesNotMatch(html, />99<\/td>/);
  assert.match(html, /The review worker used all its retry attempts/);
  assert.match(html, /Recovered: a later review published/);
  assert.match(html, /12,345 tokens/);
  assert.match(html, /Older requests/);
});

test("signed-out account remains stable during refetch and can become signed in", async (t) => {
  const { readCurrentAccount } = await server.ssrLoadModule("/src/api.ts");
  let reply = () => Promise.resolve(new Response(null, { status: 401 }));
  t.mock.method(globalThis, "fetch", (...args) => reply(...args));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const observer = new QueryObserver(client, {
    queryKey: ["me"], queryFn: ({ signal }) => readCurrentAccount(signal),
  });
  const unsubscribe = observer.subscribe(() => {});
  try {
    await observer.refetch();
    assert.equal(observer.getCurrentResult().data, null);
    let finish;
    reply = () => new Promise((resolve) => { finish = resolve; });
    const pending = observer.refetch();
    assert.equal(observer.getCurrentResult().isFetching, true);
    assert.equal(observer.getCurrentResult().data, null);
    assert.equal(observer.getCurrentResult().isPending, false);
    finish(new Response(null, { status: 401 }));
    await pending;
    assert.equal(observer.getCurrentResult().data, null);
    reply = () => Promise.resolve(Response.json(account()));
    await observer.refetch();
    assert.deepEqual(observer.getCurrentResult().data, account());
    reply = () => Promise.resolve(new Response(null, { status: 401 }));
    await observer.refetch();
    assert.equal(observer.getCurrentResult().data, null);
    for (const status of [403, 500]) {
      reply = () => Promise.resolve(new Response(null, { status }));
      await observer.refetch();
      assert.equal(observer.getCurrentResult().error.status, status);
    }
  } finally {
    unsubscribe();
    client.clear();
  }
});

test("login retains native validation and password manager attributes", async () => {
  const { Login } = await server.ssrLoadModule("/src/accounts/Login.tsx");
  const html = renderConsolePage(createElement(Login), []);
  for (const [type, autocomplete, maxLength] of [
    ["email", "username", 320],
    ["password", "current-password", 128],
  ]) {
    const input = (html.match(/<input\b[^>]*>/g) ?? []).find((tag) =>
      tag.includes(`type="${type}"`),
    );
    assert.ok(input);
    assert.match(input, new RegExp(`autoComplete="${autocomplete}"`));
    assert.match(input, /required=""/);
    assert.match(input, new RegExp(`maxLength="${maxLength}"`));
  }
  assert.match(html, /<button[^>]*type="submit"/);
});

test("organization sign-in appears only for the configured provider", async () => {
  const { Login } = await server.ssrLoadModule("/src/accounts/Login.tsx");
  const { MyAccount } = await server.ssrLoadModule("/src/accounts/MyAccount.tsx");
  const disabled = renderConsolePage(createElement(Login), [[['identity-provider'], { name: null }]]);
  assert.doesNotMatch(disabled, /Continue with/);
  const enabled = renderConsolePage(createElement(Login), [[['identity-provider'], { name: 'Organization SSO' }]]);
  assert.match(enabled, /Continue with Organization SSO/);
  assert.match(enabled, /type="password"/);
  assert.match(enabled, /Or sign in with/);
  const unlinked = renderConsolePage(createElement(MyAccount, { current: account() }), [[['account-identity', 'test-account', 0], { provider_name: 'Organization SSO', linked: false }]]);
  assert.match(unlinked, /Link Organization SSO/);
  assert.match(unlinked, /verified email/);
  const linked = renderConsolePage(createElement(MyAccount, { current: account() }), [[['account-identity', 'test-account', 0], { provider_name: 'Organization SSO', linked: true }]]);
  assert.match(linked, /Organization SSO is linked/);
  assert.doesNotMatch(linked, /Link Organization SSO/);
});

test("registration uses an email step and a password step only after a verification link", async () => {
  const { Login } = await server.ssrLoadModule("/src/accounts/Login.tsx");
  const cache = [
    [["registration-availability"], { enabled: true, email_configured: true }],
    [["identity-provider"], { name: null, registration_enabled: false }],
  ];
  const login = renderConsolePage(createElement(Login), cache);
  assert.match(button(login, "Register"), /Register/);
  const signup = renderConsolePage(createElement(Login), cache, "/?register=1");
  assert.match(signup, /Create your account/);
  assert.match(signup, /Send verification link/);
  assert.match(signup, /type="email"/);
  assert.doesNotMatch(signup, /type="password"/);
  const complete = renderConsolePage(createElement(Login), cache, `/#register_token=${"x".repeat(43)}`);
  assert.match(complete, /Choose your password/);
  assert.match(complete, /autoComplete="new-password"/);
  assert.match(complete, /minLength="15"/);
  assert.match(complete, /Create account and sign in/);
  assert.doesNotMatch(complete, /type="email"/);
  const closed = renderConsolePage(createElement(Login), [[
    ["registration-availability"], { enabled: false, email_configured: false },
  ]]);
  assert.equal(button(closed, "Register"), "");
});

test("registration settings explain allowlist matching and mail configuration without a reason prompt", async () => {
  const { RegistrationAccess } = await server.ssrLoadModule("/src/registration.tsx");
  const html = renderConsolePage(createElement(RegistrationAccess), [
    [["registration-settings"], { revision: 0, enabled: false, allowed_domains: [], allowed_emails: [] }],
    [["registration-availability"], { enabled: false, email_configured: false }],
  ]);
  assert.match(html, /Allow self-registration/);
  assert.match(html, /Allowed email domains/);
  assert.match(html, /Allowed individual emails/);
  assert.match(html, /Subdomains must be listed separately/);
  assert.match(html, /Email delivery is not configured/);
  assert.doesNotMatch(html, /Reason for change|Email ownership is not verified/);
  assert.match(button(html, "Save registration settings"), /type="submit"/);
});

test("console shell preserves role-based navigation without browser globals", async () => {
  const { ConsoleLayout } = await server.ssrLoadModule("/src/layout/ConsoleLayout.tsx");
  for (const role of ["owner", "admin", "viewer"]) {
    const html = renderConsolePage(
      createElement(
        ConsoleLayout,
        {
          current: account(role),
          theme: "light",
          toggleTheme() {},
          logout() {},
          signingOut: false,
        },
        createElement("h1", null, "Page content"),
      ),
      [],
    );
    assert.match(html, /Page content/);
    assert.match(html, /href="\/repositories"/);
    assert.equal(html.includes('href="/settings"'), role === "owner");
    assert.equal(html.includes('href="/audit"'), role !== "viewer");
    assert.equal(html.includes('href="/users"'), role !== "viewer");
  }
});

test("forms block invalid numeric drafts and submit valid values", async () => {
  const { Form } = await server.ssrLoadModule("/src/ui.tsx");
  let submitted = 0;
  let prevented = 0;
  let focused = 0;
  const form = Form({ onSubmit: () => submitted++ });
  const event = (invalid) => ({
    preventDefault: () => prevented++,
    currentTarget: {
      querySelector: (selector) => {
        assert.equal(selector, '[aria-invalid="true"]');
        return invalid ? { focus: () => focused++ } : null;
      },
    },
  });
  form.props.onSubmit(event(true));
  assert.equal(submitted, 0);
  assert.equal(prevented, 1);
  assert.equal(focused, 1);
  form.props.onSubmit(event(false));
  assert.equal(submitted, 1);
});


test("SMTP setup exposes owner controls and never fills a saved password", async () => {
  const { EmailDelivery } = await server.ssrLoadModule("/src/email.tsx");
  const configured = { revision: 1, enabled: true, configuration: {
    host: "smtp.example.com", port: 587, sender: "review@example.com", tls: "starttls", username: "mailer",
  }, password_set: true, credential_storage_available: true };
  const html = renderConsolePage(createElement(EmailDelivery), [[["email-settings"], configured]]);
  assert.match(html, /SMTP server/);
  assert.match(html, /Sender email/);
  assert.match(html, /type="password"[^>]*value=""/);
  assert.match(html, /A password is saved/);
  assert.match(button(html, "Save email settings"), /type="submit"/);
  assert.doesNotMatch(button(html, "Send test to me"), /disabled=""/);
  assert.doesNotMatch(html, /Reason for change/);
  const unavailable = renderConsolePage(createElement(EmailDelivery), [[["email-settings"], {
    ...configured, revision: 0, enabled: false, configuration: null, password_set: false, credential_storage_available: false,
  }]]);
  assert.match(unavailable, /Password storage needs a deployment key/);
  assert.match(button(unavailable, "Send test to me"), /disabled=""/);
});

function activityTabParams(html, path) {
  const target = elements(html, "a").find((a) => a.includes(`href="${path}?`));
  assert(target, `Missing link to ${path}`);
  const href = target.match(/href="([^"]+)"/)[1].replaceAll("&amp;", "&");
  return Object.fromEntries(new URL(href, "https://console.invalid").searchParams);
}

// SSR registers the page's actual query but does not run it automatically.
async function listRequest(t, page, entry, key, cache = []) {
  const client = new QueryClient();
  t.after(() => client.clear());
  for (const [queryKey, data] of cache) client.setQueryData(queryKey, data);
  const fetch = t.mock.method(globalThis, "fetch", async () =>
    Response.json({ items: [], total: 0, next_cursor: null }),
  );
  renderRoute(client, createElement(page), entry, "owner");
  await client.getQueryCache().find({ queryKey: [key], exact: false }).fetch();
  return new URL(fetch.mock.calls[0].arguments[0], "https://console.invalid");
}

test("repository edits keep the prior route until an exact name can be queried", async (t) => {
  const { reportFilters } = await server.ssrLoadModule("/src/ui.tsx");
  const { History } = await server.ssrLoadModule("/src/history.tsx");
  const params = new URLSearchParams({ repository: "old/api", before_id: "99" });
  const navigate = t.mock.fn();
  const { update } = reportFilters(params, navigate);
  update({ repository: "example/" });
  assert.equal(navigate.mock.callCount(), 0);
  assert.equal(params.get("repository"), "old/api");
  update({ repository: "example/api" });
  const [next] = navigate.mock.calls[0].arguments;
  assert.deepEqual(Object.fromEntries(next), { repository: "example/api" });
  const url = await listRequest(t, History, `/history?${next}`, "pull-requests");
  assert.equal(url.pathname, "/api/pull-requests");
  assert.equal(url.searchParams.get("repository"), "example/api");
  assert.equal(url.searchParams.has("before_id"), false);
});

test("a rolling activity period replaces both date bounds and resets pagination", async (t) => {
  const { reportFilters } = await server.ssrLoadModule("/src/ui.tsx");
  const { ActivityPage } = await server.ssrLoadModule("/src/activity.tsx");
  const filters = { status: "failed", purpose: "code", repository: "example/api", pr_number: "24" };
  const params = new URLSearchParams({
    ...filters, start: usage.window_start, end: usage.window_end, before_id: "99",
  });
  const navigate = t.mock.fn();
  reportFilters(params, navigate).update({ days: "7" });
  const [next] = navigate.mock.calls[0].arguments;
  const expected = { ...filters, days: "7" };
  assert.deepEqual(Object.fromEntries(next), expected);
  const url = await listRequest(t, ActivityPage, `/?${next}`, "activity");
  assert.equal(url.pathname, "/api/history");
  assert.deepEqual(Object.fromEntries(url.searchParams), { ...expected, limit: "50" });
});

test("activity tabs apply complete or cleared repository edits and ignore partial names", async () => {
  const { ActivityTabs } = await server.ssrLoadModule("/src/activity.tsx");
  for (const [repositoryDraft, repository] of [
    ["example/", "old/api"],
    ["example/api/extra", "old/api"],
    ["  example/api  ", "example/api"],
    ["", null],
  ]) {
    const html = renderConsolePage(
      createElement(ActivityTabs, { repositoryDraft }),
      [],
      "/history?repository=old%2Fapi&status=failed&before_id=99",
    );
    const expected = { status: "failed" };
    if (repository) expected.repository = repository;
    for (const path of ["/", "/history"])
      assert.deepEqual(activityTabParams(html, path), expected);
  }
});

test("filtered activity describes a member's combined team totals", async () => {
  const { ActivityPage } = await server.ssrLoadModule("/src/activity.tsx");
  const html = renderConsolePage(createElement(ActivityPage), [
    [["teams", "selector", "test-account:member:0"], {
      total: 2, items: [{ id: 1, name: "API" }, { id: 2, name: "Web" }],
    }],
    [scopedKey(["overview", "days=30"], "member"), {
      active_requests: 1, window: { published_reviews: 5, failed_requests: 2 },
    }],
  ], "/?status=failed", "member");
  assert.match(html, /Totals cover all my teams/);
});

test("both activity views keep the exact usage window and list filters across tabs", async () => {
  const { ActivityPage } = await server.ssrLoadModule("/src/activity.tsx");
  const { History } = await server.ssrLoadModule("/src/history.tsx");
  const { window_start: start, window_end: end } = usage;
  const filters = {
    start,
    end,
    status: "failed",
    purpose: "code",
    repository: "example/api",
    pr_number: "24",
  };
  const entry = new URLSearchParams({ ...filters, before_id: "99" });
  const query = new URLSearchParams({
    start,
    end,
    status: filters.status,
    limit: "50",
    purpose: filters.purpose,
    repository: filters.repository,
    pr_number: filters.pr_number,
    before_id: "99",
  });
  for (const [page, key, path, other] of [
    [ActivityPage, "activity", "/", "/history"],
    [History, "pull-requests", "/history", "/"],
  ]) {
    const html = renderConsolePage(
      createElement(page),
      [
        [
          scopedKey([key, query.toString()], "owner"),
          { items: [], total: 14, next_cursor: null },
        ],
      ],
      `${path}?${entry}`,
    );
    assert.match(html, /No older/);
    assert.deepEqual(activityTabParams(html, other), filters);

    const period = new URLSearchParams({ start, end });
    const empty = renderConsolePage(createElement(page), [[
      scopedKey([key, `${period}&status=all&limit=50`], "owner"),
      { items: [], total: 0, next_cursor: null },
    ]], `${path}?${period}`);
    assert.match(empty, /Select a different reporting period/);
    assert.doesNotMatch(empty, /Clear filters|requests yet|Request another review/);
  }
});

test("pull request results use aligned table columns", async () => {
  const { History } = await server.ssrLoadModule("/src/history.tsx");
  const html = renderConsolePage(createElement(History), [[
    scopedKey(["pull-requests", "days=30&status=all&limit=50"], "owner"),
    { items: [{ pull_request_id: 1, latest: request, matching_requests: 1, total_requests: 1 }], total: 1, next_cursor: null },
  ]], "/history");
  assert.match(html, /<table[^>]*aria-label="Pull requests"/);
  assert.match(html, /<thead[\s\S]*?Pull request[\s\S]*?Latest matching result[\s\S]*?Started[\s\S]*?<\/thead>/);
  assert.match(html, /<tbody[\s\S]*?PR #/);
  assert.match(html, /12,345 tokens/);
});

test("duration carries rounded seconds and minutes across unit boundaries", async () => {
  const { duration } = await server.ssrLoadModule("/src/ui.tsx");
  assert.equal(duration(59.5), "1 min");
  assert.equal(duration(299.6), "5 min");
  assert.equal(duration(3599.5), "1 h");
  assert.equal(duration(7199), "2 h");
});

test("request usage distinguishes missing, partial and reported zero totals", async () => {
  const { ReviewUsageSummary } = await server.ssrLoadModule(
    "/src/reviewUsage.tsx",
  );
  const renderedUsage = (usage) =>
    textContent(renderConsolePage(createElement(ReviewUsageSummary, { usage }), []));
  assert.match(
    renderedUsage({
      started_attempts: 1,
      reported_attempts: 0,
      prompt_tokens: null,
      completion_tokens: null,
      total_tokens: null,
    }),
    /Tokens not reported0 of 1 attempts reported/,
  );
  assert.match(
    renderedUsage({
      started_attempts: 1,
      reported_attempts: 1,
      prompt_tokens: 0,
      completion_tokens: 0,
      total_tokens: 0,
    }),
    /^0 tokens$/,
  );
});

test("review access preserves automatic GitHub permissions and limits console controls to maintainers", () => {
  for (const canManage of [true, false]) {
    const data = {
      repository_id: 7, repository: "example/api", can_manage: canManage,
      next_after_user_id: null,
      items: [{ github_user_id: 5001, github_login: "CCimen", granted_at: "2026-10-07T07:00:00Z" }],
    };
    const html = renderConsolePage(createElement(RepositoryReviewRequestersSection, {
      repositoryId: 7, close() {},
    }), [
      [[...scopedKey(["review-requesters", 7], "viewer"), 0], data],
    ], "/repositories?review_requesters_repository=7", "viewer");
    assert.match(html, /Users with write or admin access.*can request reviews automatically/);
    assert.match(html, /CCimen/);
    assert.equal(Boolean(button(html, "Allow reviews")), canManage);
    assert.equal(Boolean(button(html, "Remove CCimen")), canManage);
    if (canManage) {
      const usernameLabel = html.match(/<label for="([^"]+)"[^>]*>GitHub username<\/label>/);
      assert.ok(usernameLabel);
      assert.ok((html.match(/<input\b[^>]*>/g) ?? [])
        .some((input) => input.includes(`id="${usernameLabel[1]}"`)));
      assert.match(html, /maxLength="39"/);
      assert.match(html, /required=""/);
    } else {
      assert.match(html, /A team maintainer or platform administrator can change this list/);
    }
  }
});

test("documentation policies distinguish deployment stop, inheritance, overrides and read-only access", () => {
  const resolved = { configured_mode: "automatic", effective_mode: "off", source: "team", deployment_enabled: false };
  const repository = {
    repository_id: 7, repository: "example/api", team_id: 2, team_name: "Platform",
    repository_override: null, team_default: "automatic", resolved,
    revision: "revision", repository_revision: 1, team_revision: 1, deployment_revision: 1,
    capability: "not_checked", configuration: "not_checked", can_manage: false,
  };
  const html = renderConsolePage(createElement(RepositoryDocumentationSection, { repositoryId: 7 }), [
    [scopedKey(["repository-documentation", 7], "viewer"), repository],
  ], "/repositories?documentation_repository=7", "viewer");
  assert.match(html, /Effective mode/);
  assert.match(html, /Team default/);
  assert.match(html, /Automatic when enabled/);
  assert.match(html, /Documentation reviews are disabled for this deployment/);
  assert.match(html, /Not checked/);
  assert.match(html, /A team maintainer or platform administrator can change this mode/);
  assert.doesNotMatch(html, /Save repository mode/);
  assert.match(html, /https:\/\/github.com\/example\/api\/blob\/HEAD\/\.review-agent\/documentation.toml/);

  const team = {
    team_id: 2, default_mode: "automatic", proposed_mode: "automatic", revision: "revision",
    deployment_enabled: false, inherited_count: 1, exception_count: 1, next_after_id: null,
    can_manage: true, repositories: [
      { repository_id: 7, repository: "example/api", repository_override: null, before: resolved, after: resolved },
      { repository_id: 8, repository: "example/private", repository_override: "manual", before: { ...resolved, configured_mode: "manual", source: "repository" }, after: { ...resolved, configured_mode: "manual", source: "repository" } },
    ],
  };
  const teamHtml = renderConsolePage(createElement(TeamDocumentationSection, { teamId: 2 }), [
    [scopedKey(["team-documentation", 2], "owner"), team],
  ], "/repositories");
  assert.match(teamHtml, /Inherits team default/);
  assert.match(teamHtml, /Exception · Manual/);
  assert.match(teamHtml, /Current effective mode/);
  assert.match(teamHtml, /After saving/);
  assert.match(button(teamHtml, "Save team default"), /disabled/);
  assert.match(teamHtml, /documentation_repository=8/);
});

test("documentation reader distinguishes incomplete assessment and links the recorded GitHub Check", async () => {
  const client = testClient();
  const item = { ...request, purpose: "documentation", findings_count: 0 };
  client.setQueryData(scopedKey(["review", "24", null]), {
    ...review, item, requests: [item], markdown: "Documentation review could not cover every selected claim.",
    publication_links: [{ label: "Open Documentation check on GitHub", url: "https://github.com/example/repository/runs/456" }],
    documentation: { base_sha: item.base_sha, comparison_sha: null, head_sha: item.head_sha, outcome: "incomplete", semantic_inference_used: false, coverage_complete: false, incomplete_reasons: ["comparison_unavailable"], scope: null, evidence: [] },
  });
  const html = await renderReader(client);
  assert.match(textContent(html), /Documentation review · Request #24/);
  assert.match(html, /Documentation review incomplete/);
  const rows = textContent(elements(html, "tbody")[0]);
  assert.match(rows, /Published/);
  assert.doesNotMatch(rows, /Incomplete|Complete diffs/);
  assert.match(html, /comparison unavailable/);
  assert.match(html, /No model-assisted assessment was used/);
  assert.match(html, /Documentation scope and evidence/);
  assert.match(html, /https:\/\/github.com\/example\/repository\/runs\/456/);
  assert.doesNotMatch(html, /Check the changed files on GitHub/);
  assert.match(html, /12,345 total/);
  client.clear();
});

test("new model choices prefer the last choice, then a verified account, then the default", async () => {
  const { nextModelProvider } = await server.ssrLoadModule("/src/models/ConnectionEditor.tsx");
  const anthropic = { provider: "anthropic", verified: false };
  const codex = { provider: "openai-codex", verified: false };
  const codexOnly = [anthropic, { ...codex, verified: true }];
  assert.equal(nextModelProvider([], codexOnly), "openai-codex");
  assert.equal(nextModelProvider([], [{ ...anthropic, verified: true }, codex]), "anthropic");
  assert.equal(nextModelProvider([], [anthropic, codex]), "openai-codex");
  assert.equal(nextModelProvider([{ provider: "anthropic" }], codexOnly), "anthropic");
});

test("team capacity uses the newest revision of the assigned connection", async () => {
  const { TeamModels } = await server.ssrLoadModule("/src/teams/TeamModels.tsx");
  const older = {
    id: 1, name: "Shared", team_id: null, state: "enabled", allowed_routes: [],
    accounts: [], revision: 3, max_concurrency: 4,
  };
  const newer = { ...older, revision: 4, max_concurrency: 1 };
  const other = { ...older, id: 2, name: "Dedicated", revision: 5, max_concurrency: 8 };
  for (const [connection, listed] of [[older, newer], [newer, older]]) {
    const policy = { team_id: 1, connection, max_concurrency: 2, effective_provider: "openai-codex", effective_model: "test" };
    const html = renderConsolePage(createElement(TeamModels, { team: { id: 1 }, maintain: true }), [
      [scopedKey(["team-model-policy", 1], "owner"), policy],
      [scopedKey(["model-connections", "team-options", 1, 0], "owner"), { items: [other, listed] }],
    ]);
    assert.match(textContent(html), /1 parallel job shared by its teams/);
  }
});

test("dedicated connection recovery directs the team to the role that can act", async () => {
  const { TeamModels } = await server.ssrLoadModule("/src/teams/TeamModels.tsx");
  function summary(state, maintain) {
    const connection = { id: 2, name: "Dedicated", team_id: 1, state, accounts: [],
      can_manage: maintain, allowed_routes: [], revision: 1, max_concurrency: 4 };
    const policy = { team_id: 1, connection, max_concurrency: 2, effective_provider: "openai-codex", effective_model: "test" };
    return textContent(renderConsolePage(createElement(TeamModels, { team: { id: 1 }, maintain }), [
      [scopedKey(["team-model-policy", 1], "member"), policy],
      [scopedKey(["model-connections", "team-options", 1, 0], "member"), { items: [connection] }],
    ], "/teams", "member"));
  }
  for (const maintain of [false, true]) {
    assert.match(summary("needs_attention", maintain), /platform owner must reconcile/);
  }
  const paused = summary("disabled", false);
  assert.match(paused, /Running jobs can finish/);
  assert.match(paused, /Queued jobs, including the final job of a split review, wait until this connection is enabled/);
  assert.match(paused, /Contact a team maintainer/);
});
