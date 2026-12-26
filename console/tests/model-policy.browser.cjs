const assert = require("node:assert/strict");
const path = require("node:path");
const { chromium } = require("playwright-core");
const dist = path.resolve(__dirname, "../dist");
const { properties } = require("../openapi.json").components.schemas.DeploymentSettings;
const defaults = Object.fromEntries(Object.entries(properties).map(([k, v]) => [k, v.default]));

async function verify(browser, width) {
  const touch = width < 768;
  const page = await browser.newPage({
    viewport: { width, height: 850 }, hasTouch: touch, isMobile: touch,
    reducedMotion: "reduce", baseURL: "http://console.test",
  });
  page.setDefaultTimeout(10000);
  await page.addInitScript(theme => localStorage.setItem("review-agent.theme", theme), touch ? "dark" : "light");
  const errors = [];
  page.on("pageerror", e => errors.push(e.message));
  const team = { id: 1, name: "Platform", description: "API", role: "maintainer", revision: 1, repository_count: 1 };
  const member = { user_id: "member", email: "member@example.test", role: "viewer", active: true };
  const members = [member];
  const otherMember = id => ({ ...member, user_id: id, email: id + "@example.test", role: "maintainer" });
  let earlier = otherMember("first");
  let loseRemovalResponse = false;
  const shared = { id: 1, name: "Shared", team_id: null, runtime_key: "shared", state: "enabled",
    revision: 2, max_concurrency: 4, allowed_routes: [] };
  const assigned = { ...shared, revision: 3, max_concurrency: 1 };
  const choice = { provider: "openai-codex", model: "example", reasoning_efforts: ["high", "low"] };
  let dedicated = { ...shared, id: 2, name: "Dedicated", team_id: 1, runtime_key: "dedicated",
    revision: 7, allowed_routes: [choice] };
  let policy = { team_id: 1, connection: shared, connection_id: null, revision: 5, max_concurrency: 4,
    provider: null, model: null, reasoning_effort: null, effective_provider: "openai-codex",
    effective_model: "example", effective_reasoning_effort: "high" };
  const puts = [];
  const policyResponse = Promise.withResolvers();
  let logouts = 0;
  let accessRevision = 1;
  let releaseSave;
  const reasons = [];
  let refreshSettings = Promise.withResolvers();
  const settingsPage = {
    settings: { ...defaults, model_provider: "openai-codex", model: "original" },
    revision: 1, defaults_revision: "a".repeat(64), startup_loads: [], history: [],
  };
  const connection = { ...shared, accounts: [], can_configure: true, can_manage: true,
    allowed_routes: [{ provider: "openai-codex", model: "original", reasoning_efforts: ["high"] }] };
  const repository = {
    repository_id: 7, repository: "demo/payments", enabled: true, access: "available",
    revision: "a".repeat(64),
  };
  const models = [
    { provider: "openai-codex", model: "original" },
    { provider: "anthropic", model: "replacement" },
  ];
  const writes = [];
  await page.route("**/*", async route => {
    const req = route.request();
    const url = new URL(req.url());
    if (url.origin !== "http://console.test") return route.abort();
    const api = url.pathname;
    if (api.startsWith("/assets/")) return route.fulfill({ path: path.join(dist, api) });
    if (!api.startsWith("/api/")) return route.fulfill({ path: path.join(dist, "index.html") });
    if (api === "/api/auth/logout" && req.method() === "POST") logouts++;
    if (api === "/api/me" && logouts) return route.fulfill({ status: 401, json: {} });
    if (api === "/api/teams/1" && req.method() === "PATCH") {
      const patch = req.postDataJSON();
      writes.push(patch);
      Object.assign(team, { name: patch.name, description: patch.description, revision: team.revision + 1 });
    }
    if (api === "/api/teams/1/members" && req.method() === "PUT") {
      writes.push(req.postDataJSON());
      members[0] = { ...member, role: req.postDataJSON().role };
      return route.fulfill({ json: members[0] });
    }
    if (api === "/api/teams/1/members/first/remove" && req.method() === "POST") {
      earlier = null;
      return route.fulfill({ status: 204 });
    }
    if (api === "/api/teams/1/members/member/remove" && req.method() === "POST") {
      members.length = 0;
      return loseRemovalResponse ? route.abort() : route.fulfill({ status: 204 });
    }
    if (api === "/api/teams/1/model-policy" && req.method() === "PUT") {
      puts.push(req.postDataJSON());
      if (puts.length === 1) {
        dedicated = { ...dedicated, revision: 8, max_concurrency: 2,
          allowed_routes: [{ ...choice, reasoning_efforts: ["low"] }] };
        return route.fulfill({ status: 409, json: { detail: "Connection changed" } });
      }
      policy = { ...policy, revision: 6, connection: dedicated, connection_id: 2, max_concurrency: 6,
        provider: choice.provider, model: choice.model, reasoning_effort: "low", effective_reasoning_effort: "low" };
      return policyResponse.promise.then(() => route.fulfill({ json: policy }));
    }
    if (api === "/api/findings/abcdef12/decisions") {
      writes.push(req.postDataJSON());
      return route.fulfill({ json: {} });
    }
    if (api === "/api/settings" && req.method() === "PUT") {
      await releaseSave.promise;
      const { settings: saved, expected_revision, reason } = req.postDataJSON();
      assert.equal(req.postDataJSON().expected_defaults_revision, settingsPage.defaults_revision);
      reasons.push(reason);
      writes.push([saved.model_provider, saved.model, saved.repository_concurrency,
        saved.active_job_limit, expected_revision]);
      if (expected_revision !== settingsPage.revision)
        return route.fulfill({ status: 409, json: { detail: "Settings changed" } });
      settingsPage.settings = saved;
      settingsPage.revision++;
      return route.fulfill({ json: { id: settingsPage.revision, settings: saved } });
    }
    if (api === "/api/settings" && req.method() === "GET" && settingsPage.revision > 1)
      return refreshSettings.promise.then(() => route.fulfill({ json: settingsPage }));
    if (api === "/api/model-connections/1" && req.method() === "PATCH") {
      await releaseSave.promise;
      const { name, allowed_routes, expected_revision, max_concurrency } = req.postDataJSON();
      writes.push({ name, allowed_routes, expected_revision, max_concurrency });
      if (connection.revision === 2) {
        connection.revision++;
        connection.max_concurrency = 6;
        return route.fulfill({ status: 409, json: { detail: "Connection changed" } });
      }
      Object.assign(connection, { name, allowed_routes, max_concurrency });
      connection.revision++;
    }
    if (api === "/api/model-connections/1/enabled" && req.method() === "POST") {
      writes.push(req.postDataJSON());
      return route.fulfill({ status: 409, json: { detail: "Reload the connection." } });
    }
    if (api === "/api/access/repositories/7/disable" && req.method() === "POST") {
      writes.push(req.postDataJSON());
      repository.enabled = false;
      repository.revision = "b".repeat(64);
      return route.fulfill({ status: 504 });
    }
    const data = {
      "/api/access/repositories": {
        capability: { configured: true, default_profile: "standard" }, items: [repository], next_after_id: null,
      },
      "/api/access/installations": { items: [], next_after_id: null },
      "/api/settings": settingsPage,
      "/api/findings/abcdef12": { finding: { title: "Check totals", occurrence_id: 7 },
        can_decide: true, decisions: [
          { id: 2, decision: "reopen", expires_at: null },
          { id: 1, decision: "duplicate", expires_at: "2030-07-07T10:00:00Z" },
        ] },
      "/api/providers/models": { capability: { configured: true }, items: models },
      "/api/model-connections/1": connection,
      "/api/model-connections/01": connection,
      "/api/model-connections/1/pause-impact": {
        revision: 2, team_names: url.searchParams.get("team_id") === "1" ? [] : ["Payments"], has_more: false,
      },
      "/api/model-connections/1/models": models,
      "/api/me": { id: "owner", email: "owner@example.test", active: true, role: "owner", access_revision: accessRevision },
      "/api/teams": { items: [team], total: 1 }, "/api/teams/1": team,
      "/api/teams/1/members": url.searchParams.get("offset") === "50"
        ? { items: members, next_offset: null }
        : { items: [earlier ?? members[0] ?? otherMember("next")], next_offset: 50 },
      "/api/teams/1/repositories": { items: [], next_after_id: null },
      "/api/teams/1/model-policy": policy, "/api/model-connections": { items: [assigned, dedicated], next_after_id: null },
      "/api/overview": { active_requests: 0 }, "/api/version": { version: "development" },
      "/api/operations": { queues: [], workers: [] }, "/api/operations/events": { items: [], next_cursor: null },
      "/api/providers/runtime": { capability: { configured: false } },
      "/api/providers": { capability: { configured: false }, items: [] },
      "/api/access/connection": { status: "connected", issues: [] },
    };
    return route.fulfill({ json: data[api] || {} });
  });

  const btn = name => page.getByRole("button", { name, exact: true });
  const click = el => touch ? el.tap() : el.press("Enter");
  async function selectLast(field, name) {
    await click(field);
    const option = page.getByRole("option", { name });
    await option.waitFor();
    if (touch) await option.tap();
    else {
      await page.keyboard.press("End");
      await page.keyboard.press("Enter");
    }
    await option.waitFor({ state: "hidden" });
  }

  // An upgrade can replace the admin service while the tab stays open.
  const source = "b".repeat(40);
  const served = revision => route => route.fulfill({ json: { version: "v1.0.0", revision } });
  let updateChecks = 0;
  await page.route("**/api/deployment/stable", route => {
    updateChecks++;
    return route.fulfill({ json: {
      version: "v1.0.10", revision: source, checked_at: "2026-12-01T12:00:00Z",
      runtime_image: "ghcr.io/ccimen/review-agent@sha256:" + "a".repeat(64),
      admin_image: "ghcr.io/ccimen/review-agent-admin@sha256:" + "b".repeat(64),
    } });
  });
  await page.route("**/api/version", served("a".repeat(40)), { times: 1 });
  await page.goto("/operations");
  await click(btn("Version and upgrades"));
  await page.getByRole("textbox", { name: "Compare release revision" }).fill(source);
  await page.getByText(/differs from this release/).waitFor();
  await page.route("**/api/version", served(source), { times: 1 });
  await click(btn("Refresh version"));
  const match = page.getByText(/matches this release/);
  await match.waitFor();
  await page.context().setOffline(true);
  await page.waitForFunction(() => !navigator.onLine);
  await click(btn("Refresh version"));
  await page.getByText(/Refresh paused/).waitFor();
  assert.equal(await match.count(), 0);
  await page.context().setOffline(false);
  await page.getByText(/does not report a source revision/).waitFor();
  await page.route("**/api/version", route => route.fulfill({ status: 503, json: {} }), { times: 2 });
  await click(btn("Refresh version"));
  await page.getByText(/Version unavailable\. Refresh/).waitFor();
  assert.equal(await match.count(), 0);

  assert.equal(updateChecks, 0);
  await page.route("**/api/version", served("a".repeat(40)), { times: 1 });
  await page.evaluate(() => {
    Object.defineProperty(navigator, "clipboard", {
      value: {
        async writeText(text) {
          if (window.copiedImages) throw new DOMException("Denied", "NotAllowedError");
          window.copiedImages = text;
        },
      },
    });
  });
  await click(btn("Check for updates"));
  await page.getByText(/Newer upstream release v1.0.10/).waitFor();
  const copyImages = page.getByRole("button", { name: /both image lines/i });
  await click(copyImages);
  assert.equal(await page.evaluate(() => window.copiedImages),
    "REVIEW_AGENT_IMAGE=ghcr.io/ccimen/review-agent@sha256:" + "a".repeat(64) +
    "\nREVIEW_AGENT_ADMIN_IMAGE=ghcr.io/ccimen/review-agent-admin@sha256:" + "b".repeat(64));
  await click(copyImages);
  await page.getByText(/Could not copy/).waitFor();
  assert.equal(await btn("Copy both image lines").count(), 1);
  assert.equal(updateChecks, 1);
  await page.route("**/api/deployment/stable", route => route.fulfill({ status: 502, json: {} }));
  await click(btn("Check for updates"));
  await page.getByText(/Update check unavailable/).waitFor();
  assert.equal(await page.getByText(/REVIEW_AGENT_ADMIN_IMAGE=/).count(), 0);

  const pause = btn("Pause connection");
  await page.goto("/model-connections/1?team_id=1");
  await click(pause);
  await page.getByText("No teams currently assigned in this view").waitFor();
  await page.getByText("Pauses the whole connection").waitFor();
  await page.getByText(/new requests can still queue/i).waitFor();
  await click(btn("Cancel"));
  assert.equal(writes.length, 0);

  // Pausing affects dispatch. Recheck access and the connection, not the team directory.
  await page.goto("/model-connections/1");
  await click(pause);
  await page.getByText("Payments", { exact: true }).waitFor();
  const pauseRequests = [];
  const recordPause = request => pauseRequests.push(new URL(request.url()).pathname);
  page.on("request", recordPause);
  await page.route("**/api/model-connections/1/enabled", route => {
    connection.state = "disabled";
    return route.fulfill({ json: connection });
  }, { times: 1 });
  await click(pause.nth(1));
  await btn("Enable connection").waitFor();
  page.off("request", recordPause);
  assert.equal(pauseRequests.filter(path => path === "/api/model-connections/1/enabled").length, 1);
  assert(pauseRequests.includes("/api/me"));
  assert(!pauseRequests.includes("/api/teams"));
  connection.state = "enabled";

  // Hold real fetches open until their confirmation and read deadlines fire.
  await page.addInitScript(() => {
    const timeout = AbortSignal.timeout.bind(AbortSignal);
    window.expire = {};
    AbortSignal.timeout = ms => {
      if (![10_000, 15_000, 30_000].includes(ms)) return timeout(ms);
      const timer = new AbortController();
      window.expire[ms] = () => timer.abort(new DOMException("Deadline", "TimeoutError"));
      return timer.signal;
    };
  });

  // Only an outage before any conflict permits pausing without a preview.
  await page.goto("/model-connections/1");
  const outage = page.waitForRequest("**/pause-impact");
  await page.route("**/pause-impact", () => {}, { times: 1 });
  await click(pause);
  await outage;
  await page.getByText("Checking team assignments…").waitFor();
  assert(await pause.nth(1).isDisabled());
  await page.evaluate(() => window.expire[10_000]());
  await page.getByText(/pause without a preview/).waitFor();
  assert(await pause.nth(1).isEnabled());
  await click(pause.nth(1));
  await page.getByText("Reload the connection.", { exact: true }).waitFor();
  assert.deepEqual(writes.splice(0), [{ enabled: false, expected_revision: 2, reason: "Pause connection" }]);

  // A newer preview cannot authorize a pause against the older detail.
  await page.goto("/model-connections/01");
  await pause.waitFor();
  const detail = page.waitForRequest("**/api/model-connections/01", { timeout: 5000 });
  await page.route("**/api/model-connections/01", () => {}, { times: 1 });
  await page.route("**/pause-impact", r => r.fulfill({
    json: { revision: 3, team_names: ["New owner"], has_more: false },
  }), { times: 1 });
  await click(pause);
  await detail;
  await page.getByText("This connection changed. Reload it before pausing.").waitFor();
  assert.equal(await page.getByText("New owner").count(), 0);
  assert(await pause.nth(1).isDisabled());
  assert.equal(writes.length, 0);

  // A failed preview must stay blocked while access is being rechecked.
  await page.goto("/model-connections/1");
  await pause.waitFor();
  const access = Promise.withResolvers();
  await page.route("**/api/model-connections/1", async route => {
    await access.promise;
    await route.fallback();
  }, { times: 1 });
  await page.route("**/pause-impact", r => r.fulfill({ status: 403 }), { times: 1 });
  await Promise.all([
    page.waitForRequest("**/api/model-connections/1", { timeout: 5000 }),
    click(pause),
  ]);
  await page.getByText("Cannot verify access").waitFor();
  await click(btn("Cancel"));
  await page.route("**/pause-impact", r => r.fulfill({ status: 503 }), { times: 1 });
  await click(pause.first());
  await btn("Retry").waitFor();
  assert(await pause.nth(1).isDisabled());
  assert.equal(writes.length, 0);
  access.resolve();
  await click(btn("Retry"));

  // Team assignments can change without a new connection revision.
  const payment = page.getByText("Payments", { exact: true });
  await payment.waitFor();
  await page.route("**/pause-impact", r => r.fulfill({
    json: { revision: 2, has_more: true,
      team_names: ["Accounts", "Apps", "Billing", "Catalog", "Data", "Design", "Identity", "Messaging", "Orders", "Search"] },
  }), { times: 1 });
  await click(btn("Refresh list"));
  const orders = page.getByText("Orders", { exact: true });
  await orders.waitFor();
  await page.getByText("Only the first 10 teams are shown.", { exact: true }).waitFor();
  assert.equal(await payment.count(), 0);
  assert.equal(writes.length, 0);

  // A conflict invalidates the open preview even before a newer detail arrives.
  await click(pause.nth(1));
  await page.getByText("Reload the connection.", { exact: true }).waitFor();
  assert(await pause.nth(1).isDisabled());
  assert.equal(await orders.count(), 0);
  assert.deepEqual(writes.splice(0), [{ enabled: false, expected_revision: 2, reason: "Pause connection" }]);
  await click(btn("Cancel"));
  await page.route("**/pause-impact", r => r.fulfill({ status: 503 }), { times: 1 });
  await click(pause.first());
  await btn("Retry").waitFor();
  assert(await pause.nth(1).isDisabled());
  await click(btn("Retry"));
  await payment.waitFor();

  // Offline confirmations must fail immediately and never run on reconnect.
  await page.route("**/enabled", r => r.abort("internetdisconnected"), { times: 1 });
  await page.context().setOffline(true);
  await page.waitForFunction(() => !navigator.onLine);
  await click(pause.nth(1));
  await page.getByText(/Could not confirm the action/).waitFor();
  assert(await btn("Close").isEnabled());
  await page.context().setOffline(false);
  await page.waitForFunction(() => navigator.onLine);
  assert.equal(writes.length, 0);

  const approval = btn("Approve repository");
  await page.route("**/api/repository-requests?*", r => r.fulfill({ json: {
    pending: 1, items: [{ id: 8, team_id: 1, team_name: team.name, status: "pending",
      repository_name: repository.repository, submitted_at: "2026-04-04T00:00:00Z" }],
  } }));
  const repositorySection = page.getByRole("link", { name: "Repositories", exact: true });
  await page.goto("/repositories/extra");
  await page.getByRole("heading", { name: "Page not found", level: 1, exact: true }).waitFor();
  await page.getByText("All teams / Page not found", { exact: true }).waitFor();
  if (touch) await click(btn("Open navigation"));
  await repositorySection.waitFor();
  assert.equal(await page.locator('a[aria-current="page"]').count(), 0);

  await page.goto("/repository-requests");
  await approval.waitFor();
  if (touch) await click(btn("Open navigation"));
  await repositorySection.waitFor();
  assert.equal(await repositorySection.getAttribute("aria-current"), "page");
  if (touch) await page.keyboard.press("Escape");
  for (const [status, detail, refused] of [
    [504, "Upstream timed out", false],
    [503, "GitHub App credentials are not configured for approval", true],
    [502, "GitHub could not verify this repository. Check its current name and App grant", true],
  ]) {
    const headers = refused ? { "Review-Agent-Write-Status": "not-started" } : {};
    let attempts = 0;
    await page.route("**/8/approve", r => {
      attempts++;
      return r.fulfill({ status, headers, json: { detail } });
    });
    await click(approval);
    await click(approval.nth(1));
    await page.getByText(detail).waitFor();
    await page.getByText(refused ? /This attempt did not start. An earlier attempt may still complete/ : /It may still complete/).waitFor();
    if (refused) assert.equal(await page.getByText(/It may still complete/).count(), 0);
    assert(await approval.nth(1).isDisabled());
    await click(btn("Close"));
    await page.unroute("**/8/approve");
    assert.equal(attempts, 1);
  }

  let connected = false;
  await page.route("**/api/access/connection", r => r.fulfill({ json: {
    status: connected ? "connected" : "unavailable", issues: [],
  } }));
  await page.goto("/access");
  const checkApp = btn("Check connection now");
  await checkApp.waitFor();
  connected = true;
  await click(checkApp);
  await page.getByText("GitHub App · Connected", { exact: true }).waitFor();
  if (!touch) assert(await checkApp.evaluate(el => el === document.activeElement));

  // An installation can arrive after the admin returns from GitHub.
  await page.getByText("No installations", { exact: true }).waitFor();
  const installation = {
    installation_id: 73, account: "demo", status: "active", repository_selection: "selected",
    repository_activation: "explicit", updated_at: "2026-09-08T08:00:00Z",
  };
  await page.route("**/api/access/installations?*", r => r.fulfill({ json: {
    capability: { configured: true, default_profile: "standard" }, items: [installation], next_after_id: null,
  } }));
  await page.route("**/installations/73/approve", r => {
    installation.repository_activation = r.request().postDataJSON().policy;
    return r.fulfill({ json: installation });
  });
  await page.route("**/installations/73/sync", r => r.fulfill({ json: {
    installation, repositories_seen: 101, repositories_enabled: 5, repositories_removed: 3,
  } }));
  await click(btn("Refresh access"));
  await click(btn("Change activation policy"));
  await selectLast(page.getByRole("combobox").filter({ hasText: "Only explicitly enabled" }), "All accessible repositories");
  const inventory = Promise.withResolvers();
  await page.route("**/api/access/repositories?*", async r => {
    await inventory.promise;
    await r.fallback();
  }, { times: 1 });
  await click(btn("Save activation policy"));
  await page.getByText("Automatic on first authorized request", { exact: true }).waitFor();
  assert.equal(await page.getByText(/The saved policy changed/).count(), 0);
  inventory.resolve();
  const savedPolicy = page.getByText("Activation policy saved.");
  await savedPolicy.waitFor();
  await click(btn("Sync repositories"));
  await page.getByText(/Synced 101 .* 5 enabled .* 3 removed/).waitFor();
  assert.equal(await savedPolicy.count(), 0);

  // A repository outage must not prevent turning off automatic activation.
  await page.route("**/api/access/repositories?*", r => r.fulfill({ status: 403 }), { times: 1 });
  await click(btn("Refresh access"));
  await page.getByText(/Could not load repositories/).waitFor();
  assert(await btn("Sync repositories").isDisabled());
  await click(page.getByRole("combobox").filter({ hasText: "All accessible repositories" }));
  if (touch) await click(page.getByRole("option", { name: "Only explicitly enabled repositories" }));
  else {
    await page.keyboard.press("Home");
    await page.keyboard.press("Enter");
  }
  await click(btn("Save activation policy"));
  await savedPolicy.waitFor();
  assert.equal(installation.repository_activation, "explicit");

  // A fresh repository can still be disabled during an installation outage.
  await page.route("**/api/access/installations?*", r => r.fulfill({ status: 403 }), { times: 1 });
  await click(btn("Refresh access"));
  await page.getByText(/Could not load installations/).waitFor();
  const disable = btn("Disable reviews");
  await click(disable);
  // Installation and repository refreshes finish independently.
  const confirmDisable = disable.nth(1).and(page.locator(":enabled"));
  await confirmDisable.waitFor();
  await click(disable.first());
  await click(btn("Retry"));
  await btn("Retry").waitFor({ state: "hidden" });
  const stalled = page.waitForRequest("**/7/disable");
  await page.route("**/7/disable", r => touch ? undefined : r.fulfill({ status: 504 }), { times: 1 });
  await click(disable);
  const disableRefresh = Promise.withResolvers();
  await page.route("**/api/access/repositories?*", async route => {
    await disableRefresh.promise;
    await route.fallback();
  }, { times: 1 });
  await click(confirmDisable);
  await stalled;
  if (touch) {
    await btn("Saving…").waitFor();
    assert(await disable.isDisabled());
    await page.evaluate(() => window.expire[30_000]());
  }
  await page.getByText(/It may still complete/).waitFor();
  await page.getByText("Could not confirm the action.").waitFor();
  await click(btn("Close"));
  assert.equal(writes.length, 0);

  // The server applied this change even though the gateway timed out.
  await click(disable);
  assert(await disable.nth(1).isDisabled());
  disableRefresh.resolve();
  await click(confirmDisable);
  await btn("Enable reviews").waitFor();
  assert(await btn("Refresh repositories").isEnabled());
  assert.deepEqual(writes.splice(0), [{ reason: "Disable reviews", expected_revision: "a".repeat(64) }]);

  // Older list responses must never offer an unconditional write.
  const revision = repository.revision;
  delete repository.revision;
  await click(btn("Refresh repositories"));
  await page.getByText(/Access version unavailable/).waitFor();
  assert.equal(await disable.or(btn("Enable reviews")).count(), 0);
  repository.revision = revision;
  repository.profile = "latest-profile";
  await click(btn("Refresh repositories"));
  await page.getByText(/latest-profile/).waitFor();
  await click(btn("Enable reviews"));
  const profile = page.getByRole("textbox", { name: /Profile/ });
  const enable = btn("Enable reviews").nth(1);
  await profile.fill("edited");
  const compact = page.getByText(/^GitHub access available/);
  const wide = page.getByText("Provider access", { exact: true });
  await page.setViewportSize({ width: touch ? 1440 : 390, height: 850 });
  await (touch ? wide : compact).waitFor();
  assert.equal(await profile.inputValue(), "edited");
  await page.setViewportSize({ width, height: 850 });
  await (touch ? compact : wide).waitFor();
  assert.equal(await profile.inputValue(), "edited");
  const list = "**/api/access/repositories?*";
  const refresh = page.waitForRequest(list);
  let reads = 0;
  await page.route(list, route => ++reads === 1 ? undefined : route.fulfill({ status: 503 }), { times: 2 });
  await click(btn("Refresh repositories"));
  await refresh;
  await btn("Refresh repositories").and(page.locator(":disabled")).waitFor();
  assert(await enable.isDisabled());
  await page.evaluate(() => window.expire[15_000]());
  await btn("Retry").waitFor();
  assert(await enable.isDisabled());
  await click(btn("Retry"));
  await btn("Retry").waitFor({ state: "hidden" });
  await btn("Refresh repositories").and(page.locator(":enabled")).waitFor();
  assert(await enable.isEnabled());
  assert.equal(await profile.inputValue(), "edited");
  await click(btn("Cancel"));
  await click(btn("Enable reviews"));
  repository.profile = "concurrent-change";
  repository.revision = "c".repeat(64);
  await click(btn("Refresh repositories"));
  await page.getByText(/concurrent-change/).waitFor();
  assert.equal(await page.getByRole("textbox", { name: /Profile/ }).inputValue(), "latest-profile");
  assert(await btn("Enable reviews").nth(1).isDisabled());

  // An invalid profile can also return 409, without changing the grant.
  await click(btn("Cancel"));
  await click(btn("Enable reviews"));
  const profileInput = page.getByRole("textbox", { name: /Profile/ });
  await profileInput.fill("Invalid");
  const recheck = Promise.withResolvers();
  await page.route("**/api/access/repositories?*", async route => {
    await recheck.promise;
    await route.fallback();
  }, { times: 1 });
  await page.route("**/7/enable", r => r.fulfill({ status: 409, json: { detail: "Invalid profile" } }), { times: 1 });
  await click(btn("Enable reviews").nth(1));
  await page.getByText("Invalid profile", { exact: true }).waitFor();
  assert.equal(await profileInput.inputValue(), "Invalid");
  await profileInput.fill("corrected");

  // Another admin's profile can appear after a conflict or a lost response.
  await page.route("**/7/enable", r => {
    writes.push(r.request().postDataJSON());
    Object.assign(repository, { enabled: true, profile: "other-profile", revision: "d".repeat(64) });
    return r.fulfill(touch ? { status: 504 } : { status: 409, json: { detail: "Repository access changed." } });
  });
  const retry = btn("Enable reviews").nth(1);
  assert(await retry.isDisabled());
  recheck.resolve();
  await click(retry.and(page.locator(":enabled")));
  await page.getByText(/other-profile/).waitFor();
  await page.getByRole("alert").getByText(touch ? /It may still complete/ : /Cancel this confirmation/).waitFor();
  assert.equal(await profileInput.inputValue(), "corrected");
  assert(await btn("Enable reviews").nth(1).isDisabled());
  await profileInput.press("Enter");
  await click(btn(touch ? "Close" : "Cancel"));
  await disable.waitFor();
  assert.deepEqual(writes.splice(0), [
    { profile: "corrected", expected_revision: "c".repeat(64), reason: "Enable reviews" },
  ]);

  // Success must release the original action without a manual close or refresh.
  await page.route("**/7/disable", r => {
    writes.push(r.request().postDataJSON());
    Object.assign(repository, { enabled: false, revision: "e".repeat(64) });
    return r.fulfill({ json: repository });
  }, { times: 1 });
  await click(disable);
  await click(disable.nth(1).and(page.locator(":enabled")));
  await btn("Enable reviews").waitFor();
  assert.deepEqual(writes.splice(0), [{ reason: "Disable reviews", expected_revision: "d".repeat(64) }]);

  const twoPerRepository = page.getByRole("radio", { name: "Up to two", exact: true });
  const jobs = page.getByRole("spinbutton", { name: /Maximum active reviews/ });
  for (const [url, label, endpoint] of [
    ["/settings", "Save settings", "/api/settings"],
    ["/model-connections/1", "Save connection", "/api/model-connections/1"],
  ]) {
    await page.goto(url === "/settings" ? "/settings?days=30&team_id=1" : url);
    const editor = page.getByRole("button", { name: /Edit name, capacity/ });
    if (url !== "/settings") await click(editor);
    const provider = page.getByRole("combobox", { name: "Provider", exact: true });
    const model = page.getByRole("combobox", { name: /^Model\b/ });
    const submit = btn(label);
    await btn("original").waitFor();
    if (url === "/settings") {
      const one = page.getByRole("radio", { name: "One at a time (default)", exact: true });
      assert(await one.isChecked());
      await jobs.fill("");
      await click(btn("Sign out"));
      const stay = btn("Keep editing");
      await stay.waitFor();
      assert.equal(logouts, 0);
      await click(stay);
      assert(await submit.isDisabled());
      await jobs.fill(String(defaults.active_job_limit));
      if (touch) await twoPerRepository.tap();
      else await one.press("ArrowDown");
      assert(await twoPerRepository.isChecked());
    }
    await selectLast(provider, /^Anthropic$/);
    // The guard must stay visible even when the dirty editor is collapsed.
    if (url !== "/settings") await click(editor);
    await click(btn("Sign out"));
    const guard = page.getByRole("dialog", { name: /^Discard/ });
    await guard.or(btn("Sign in")).first().waitFor();
    assert.equal(logouts, 0);
    await click(guard.getByRole("button", { name: "Keep editing" }));
    await guard.waitFor({ state: "hidden" });
    if (!touch) await btn("Sign out").and(page.locator(":focus")).waitFor();
    if (url !== "/settings") await click(editor);
    assert.equal(await model.inputValue(), "");
    assert.equal(await btn("original").count(), 0);
    assert(await submit.isDisabled());
    if (touch) await model.tap();
    else await model.focus();
    const replacement = page.getByRole("option", { name: /replacement/ });
    await replacement.waitFor();
    assert.equal(await page.getByRole("option", { name: /original/ }).count(), 0);
    if (touch) await replacement.tap();
    else {
      await model.press("Enter");
      // Astryx focuses the selected model on the next frame, which can steal Enter from Save.
      await btn("replacement").and(page.locator(":focus")).waitFor();
    }
    releaseSave = Promise.withResolvers();
    const pending = page.waitForRequest(r =>
      new URL(r.url()).pathname === endpoint && ["PUT", "PATCH"].includes(r.method()));
    await click(submit);
    const request = await pending;
    const link = page.getByRole("link", { name: url === "/settings" ? "Users & roles" : "All connections" });
    await click(link);
    const saving = page.getByRole("dialog", { name: "Leave while saving?", exact: true });
    await saving.getByRole("button", { name: "Leave page" }).waitFor();
    await click(btn("Stay on page"));
    await saving.waitFor({ state: "hidden" });
    assert.equal(new URL(page.url()).pathname, url);
    releaseSave.resolve();
    await request.response();
    if (url === "/settings") {
      assert.deepEqual(writes.splice(0), [["anthropic", "replacement", 2, 100, 1]]);
      await page.getByText("Review settings saved.").waitFor();
      assert(await twoPerRepository.isChecked());

      // Another owner saved while we were typing 1000 through the current value, 100.
      await jobs.fill("");
      await jobs.pressSequentially("100");
      const previous = { id: 2, reason: "Previous limits", actor: "owner",
        settings: { ...settingsPage.settings }, created_at: new Date().toISOString() };
      settingsPage.settings.active_job_limit = 200;
      settingsPage.settings.documentation_review_enabled = true;
      settingsPage.next_before_id = 2;
      settingsPage.revision++;
      settingsPage.history = [{ ...previous, id: 3, settings: settingsPage.settings,
        reason: "Changed by another owner" }, previous];
      refreshSettings.resolve();
      await page.getByText("Changed by another owner").waitFor();
      assert.equal(await jobs.inputValue(), "100");
      assert(await page.locator("form").getByText("Revision 2", { exact: true }).isVisible());
      await jobs.press("0");
      const compare = btn("Compare revision 2");
      const comparison = page.getByRole("dialog", { name: "Compare revision 2" });
      await click(compare);
      await comparison.getByText("1000", { exact: true }).waitFor();
      await comparison.getByText("200", { exact: true }).waitFor();
      await comparison.getByText("100", { exact: true }).waitFor();
      await page.keyboard.press("Escape");
      await comparison.waitFor({ state: "hidden" });
      if (!touch) await compare.and(page.locator(":focus")).waitFor();
      assert.equal(await jobs.inputValue(), "1000");
      await click(submit);
      await btn("Discard and reload").waitFor();
      assert.deepEqual(writes.splice(0), [["anthropic", "replacement", 2, 1000, 2]]);

      // Console search normalizes parameter order but keeps the same editor.
      await click(btn("Search"));
      await click(page.getByRole("dialog").getByRole("button", { name: "Settings", exact: true }));
      await page.waitForURL("/settings?team_id=1&days=30");
      assert.equal(await jobs.inputValue(), "1000");
      const users = page.getByRole("link", { name: "Users & roles" });
      await click(users);
      const keepEditing = btn("Keep editing");
      if (touch) await keepEditing.tap();
      else {
        // Let the dialog capture its opener before confirming with the keyboard.
        await keepEditing.and(page.locator(":focus")).waitFor();
        await page.keyboard.press("Enter");
      }
      await guard.waitFor({ state: "hidden" });
      if (!touch) await users.and(page.locator(":focus")).waitFor();
      assert.equal(new URL(page.url()).pathname, "/settings");
      const prompt = page.waitForEvent("dialog");
      const reload = page.evaluate(() => location.reload());
      const dialog = await prompt;
      await dialog.dismiss();
      await reload;
      assert.equal(dialog.type(), "beforeunload");
      assert.equal(await jobs.inputValue(), "1000");
      await click(users);
      await click(btn("Discard and leave"));
      await page.waitForURL(/\/users/);
      assert.equal(writes.length, 0);

      await page.clock.install();
      await page.goto("/settings");
      await page.getByRole("spinbutton", { name: /Reviews per worker/ }).fill("7");
      await click(compare);
      await comparison.getByText("7", { exact: true }).waitFor();
      const warning = "Documentation reviews will stop";
      await comparison.getByText(warning).waitFor();
      await click(comparison.getByRole("button", { name: "Replace draft" }));
      await page.getByText(/Revision 2 loaded/).waitFor();
      assert.equal(await jobs.inputValue(), "100");
      assert.equal(writes.length, 0);
      await click(btn("Review changes before saving"));
      await page.locator("form").getByText(warning).waitFor();
      await click(submit);
      await page.getByText("Review settings saved.").waitFor();
      assert.deepEqual(writes.splice(0), [["anthropic", "replacement", 2, 100, 3]]);
      assert.equal(reasons.at(-1), "Settings restored from revision 2");

      // Only the history rows are paged. The response can carry a newer live revision.
      await page.route("**/api/settings?before_id=2", route => {
        settingsPage.settings = { ...settingsPage.settings, active_job_limit: 240 };
        settingsPage.revision = 5;
        return route.fulfill({ json: { ...settingsPage, history: [{ ...previous, id: 1 }],
          next_before_id: null } });
      }, { times: 1 });
      await click(btn("Older"));
      // Remount General while the first page still has the previous limit cached.
      await btn("Compare revision 1").waitFor();
      const general = page.getByRole("link", { name: "General", exact: true });
      const usersPage = page.getByRole("heading", { name: "Users & roles" });
      async function leaveDuringSave() {
        releaseSave = Promise.withResolvers();
        const put = page.waitForRequest(r => r.method() === "PUT" && r.url().endsWith(endpoint));
        await click(submit);
        await put;
        await click(users);
        if (!touch) await btn("Stay on page").and(page.locator(":focus")).waitFor();
        await click(btn("Leave page"));
        await usersPage.waitFor();
        return put;
      }
      await click(users);
      await usersPage.waitFor();
      await click(general);
      await click(compare);
      await comparison.getByText("240", { exact: true }).waitFor();
      await click(btn("Cancel"));
      await click(btn("Older"));
      await click(btn("Compare revision 1"));
      const older = page.getByRole("dialog", { name: "Compare revision 1" });
      await older.getByText("240", { exact: true }).waitFor();
      await click(btn("Load into editor"));
      await page.getByText(/Revision 1 loaded/).waitFor();
      assert(await submit.isEnabled());
      await click(btn("Newest"));
      refreshSettings = Promise.withResolvers();
      await jobs.fill("120");
      const docs = page.getByRole("checkbox", { name: /Enable documentation reviews/ });
      if (touch) await docs.tap();
      else await docs.press("Space");
      const backgroundSave = await leaveDuringSave();
      // Return before the save completes on touch, with both refresh attempts failing.
      if (touch) {
        await page.clock.fastForward(6000);
        await page.route("**/api/settings", r => r.fulfill({ status: 503 }), { times: 2 });
        await click(general);
        await page.getByText("The last available data is still shown below.").waitFor();
        await jobs.fill("350");
        await click(compare);
        await comparison.getByText("Saved · 5", { exact: true }).first().waitFor();
      }
      releaseSave.resolve();
      await (await backgroundSave.response()).finished();
      assert.deepEqual(writes.splice(0), [["anthropic", "replacement", 2, 120, 5]]);
      assert.equal(reasons.at(-1), "Settings edited after loading revision 1");

      // A late post-save refresh can invalidate a comparison already on screen.
      async function compareAgain() {
        await comparison.getByRole("alert").filter({ hasText: "Settings changed." }).waitFor();
        assert(await btn("Replace draft").isDisabled());
        await click(btn("Cancel"));
        assert.equal(await jobs.inputValue(), "350");
        await click(compare);
      }
      if (touch) await compareAgain();
      else {
        await click(general);
        await jobs.fill("350");
        await click(compare);
      }
      await comparison.getByText("Saved · 6", { exact: true }).first().waitFor();
      await comparison.getByText(warning).waitFor();
      await comparison.getByText("120", { exact: true }).waitFor();
      settingsPage.settings.active_job_limit = 260;
      settingsPage.revision++;
      settingsPage.startup_loads = Array.from({ length: 50 }, (_, index) => ({
        service: "worker", hostname: "worker-" + index, revision: 6,
        loaded_at: new Date(Date.now() - (index + 1) * 1000).toISOString(),
      }));
      refreshSettings.resolve();
      await compareAgain();
      for (const value of ["260", "350"]) await comparison.getByText(value, { exact: true }).waitFor();
      await click(btn("Cancel"));
      // A restart replaces the oldest of 50 observations without changing the revision.
      settingsPage.startup_loads = [{
        service: "worker", hostname: "restarted", revision: settingsPage.revision,
        loaded_at: new Date().toISOString(),
      }, ...settingsPage.startup_loads.slice(0, 49)];
      const restart = page.getByText("Current at startup", { exact: false });
      async function checkRestart() {
        await click(btn("Older"));
        await restart.waitFor();
        await click(btn("Newest"));
        await btn("Newest").and(page.locator(":disabled")).waitFor();
        assert(await restart.isVisible());
      }
      await checkRestart();
      assert.equal(await jobs.inputValue(), "350");
      assert.equal(writes.length, 0);

      // An owner's team membership changed. Keep the draft and its original revision.
      await page.route("**/api/settings", () => {}, { times: 2 });
      accessRevision++;
      const read = page.waitForRequest("**/api/settings");
      await page.clock.fastForward(10_001);
      await read;
      await Promise.all([
        page.waitForRequest("**/api/settings"),
        page.evaluate(() => window.expire[15_000]()),
      ]);
      await page.evaluate(() => window.expire[15_000]());
      await page.getByText("Review settings took too long to load.").waitFor();
      assert.equal(await jobs.inputValue(), "350");
      assert(await submit.isDisabled());
      await click(btn("Retry"));
      await restart.waitFor();
      assert.equal(await jobs.inputValue(), "350");
      assert.equal(writes.length, 0);
      await click(submit);
      await btn("Discard and reload").waitFor();
      assert.deepEqual(writes.splice(0), [["anthropic", "replacement", 2, 350, touch ? 5 : 6]]);
      await click(btn("Discard and reload"));
      await page.getByText("Saved settings loaded.").waitFor();

      // A late save belongs to the same owner even after leaving and returning.
      await jobs.fill("310");
      await leaveDuringSave();
      // The new access revision replaces the focused tab after /me has returned.
      const previousTab = await general.elementHandle();
      accessRevision++;
      await page.clock.fastForward(10_001);
      await previousTab.waitForElementState("hidden");
      await click(general);
      await jobs.waitFor();
      assert.equal(await jobs.inputValue(), "260");
      releaseSave.resolve();
      await page.locator("form").getByText("Revision 8", { exact: true }).waitFor();
      assert.equal(await jobs.inputValue(), "310");
      assert.deepEqual(writes.splice(0), [["anthropic", "replacement", 2, 310, 7]]);

      // Losing settings access on any history page also closes the editor.
      async function checkDenied() {
        await page.getByText("Settings access denied").waitFor();
        assert.equal(await jobs.count(), 0);
        assert.equal(await compare.count(), 0);
      }
      await page.route("**/api/settings?before_id=2", r => r.fulfill({ status: 403 }), { times: 1 });
      await jobs.fill("320");
      await click(btn("Older"));
      await checkDenied();
      await click(btn("Retry"));
      await jobs.waitFor();
      assert.equal(await jobs.inputValue(), "310");
      assert.equal(writes.length, 0);

      // A newer start seen on Older survives saving from Newest during a slow refresh.
      settingsPage.startup_loads[0] = { service: "worker", hostname: "new-start", revision: 8,
        loaded_at: new Date().toISOString() };
      settingsPage.defaults_revision = "b".repeat(64);
      await checkRestart();
      refreshSettings = Promise.withResolvers();
      await jobs.fill("330");
      await click(submit);
      await page.getByText("Review settings saved.").waitFor();
      assert.deepEqual(writes.splice(0), [["anthropic", "replacement", 2, 330, 8]]);
      const start = page.getByRole(touch ? "listitem" : "row").filter({ hasText: "new-start" });
      await start.getByText("Older settings loaded", { exact: false }).waitFor();
      assert(await start.getByText(touch ? /Revision 8/ : /^8$/).isVisible());
      // Saving the live settings did not refresh the cached history rows.
      await page.getByText("History uses different environment defaults").waitFor();
      assert(await compare.isDisabled());
      refreshSettings.resolve();
      await compare.and(page.locator(":enabled")).waitFor();

      // Environment defaults can change without a new revision or service start.
      await jobs.fill("340");
      await click(compare);
      await comparison.getByText("Saved · 9", { exact: true }).first().waitFor();
      settingsPage.settings.job_retry_seconds = previous.settings.job_retry_seconds = 47;
      settingsPage.defaults_revision = "c".repeat(64);
      async function reconnect() {
        await page.context().setOffline(true);
        await page.waitForFunction(() => !navigator.onLine);
        await page.clock.fastForward(6000);
        await page.context().setOffline(false);
      }
      await reconnect();
      await comparison.getByRole("alert").filter({ hasText: "Settings changed." }).waitFor();
      assert(await btn("Replace draft").isDisabled());
      await click(btn("Cancel"));
      await page.getByText("Environment defaults changed").waitFor();
      assert(await submit.isDisabled());
      assert.equal(await jobs.inputValue(), "340");
      await click(compare);
      await click(btn("Replace draft"));
      await page.getByText(/Revision 2 loaded/).waitFor();
      await click(submit);
      await page.getByText("Review settings saved.").waitFor();
      assert.equal(settingsPage.settings.job_retry_seconds, 47);
      assert.deepEqual(writes.splice(0), [["anthropic", "replacement", 2, 100, 9]]);

      // Reconnecting during an upgrade can return a newer revision from an older server.
      const methods = [];
      let legacy = true;
      await page.route("**/api/settings", route => {
        const method = route.request().method();
        methods.push(method);
        if (method === "GET") return route.fulfill({
          json: legacy ? { ...settingsPage, defaults_revision: undefined } : settingsPage,
        });
        return route.fulfill({ status: 403 });
      });
      await jobs.fill("320");
      await submit.and(page.locator(":enabled")).waitFor();
      settingsPage.revision++;
      await reconnect();
      const unavailable = page.getByText("Saving and restoring are unavailable");
      await unavailable.waitFor();
      assert.equal(await jobs.inputValue(), "320");
      assert(await submit.isDisabled());
      await jobs.evaluate(input => input.form.requestSubmit());
      legacy = false;
      await reconnect();
      await submit.and(page.locator(":enabled")).waitFor();
      assert.equal(await jobs.inputValue(), "320");
      assert.deepEqual(methods.splice(0), ["GET", "GET"]);

      // A denied PUT alone must remove the editor, even while /me still says owner.
      await click(submit);
      await checkDenied();
      assert.deepEqual(methods, ["PUT"]);

      // An older server cannot validate the environment defaults on save.
      legacy = true;
      await click(btn("Retry"));
      await unavailable.waitFor();
      await jobs.fill("320");
      await btn("Discard edits").and(page.locator(":enabled")).waitFor();
      assert(await submit.isDisabled());
      assert.equal(await compare.count(), 0);
      await jobs.evaluate(input => input.form.requestSubmit());
      await click(btn("Discard edits"));
      assert.deepEqual(methods, ["PUT", "GET"]);
    } else {
      const allowed_routes = [{ provider: "anthropic", model: "replacement", reasoning_efforts: ["high"] }];
      const keep = btn("Keep my changes");
      await keep.waitFor();
      assert(await submit.isDisabled());
      assert.deepEqual(writes.splice(0), [
        { name: "Shared", allowed_routes, expected_revision: 2, max_concurrency: 4 },
      ]);
      await click(keep);
      await keep.waitFor({ state: "hidden" });
      assert.equal(await page.getByRole("spinbutton").inputValue(), "6");
      assert(await btn("replacement").isVisible());
      assert.equal(writes.length, 0);
      await click(submit);
      await page.getByText("Connection saved.").waitFor();
      assert.deepEqual(writes.splice(0), [
        { name: "Shared", allowed_routes, expected_revision: 3, max_concurrency: 6 },
      ]);

      // Replace the first row while its picker is open, before any edit.
      await page.goto(url);
      await click(page.getByRole("button", { name: /Edit name, capacity/ }));
      await btn("replacement").waitFor();
      await click(provider);
      const codex = page.getByRole("option", { name: "OpenAI Codex" });
      await codex.waitFor();
      connection.revision++;
      connection.allowed_routes = [choice];
      await page.clock.fastForward(10_001);
      await keep.waitFor();
      assert(await btn("replacement").isVisible());
      assert(await page.getByText("example", { exact: true }).isVisible());
      if (touch) await codex.tap();
      else {
        await page.keyboard.press("Home");
        await page.keyboard.press("Enter");
      }
      await codex.waitFor({ state: "hidden" });
      assert(await submit.isDisabled());
      assert.equal(writes.length, 0);
      await click(btn("Use saved values"));
      await keep.waitFor({ state: "hidden" });

      // Passing through the original name must not accept the saved revision.
      const name = page.getByRole("textbox", { name: "Connection name" });
      await name.fill("Shared-old");
      connection.revision++;
      connection.name = "Backup";
      await page.clock.fastForward(10_001);
      await keep.waitFor();
      for (let i = 0; i < 4; i++) await name.press("Backspace");
      assert.equal(await name.inputValue(), "Shared");
      assert(await keep.isDisabled());
      await name.pressSequentially("-new");
      assert.equal(await name.inputValue(), "Shared-new");
      assert(await submit.isDisabled());
      await click(keep);
      await keep.waitFor({ state: "hidden" });
      assert.equal(await name.inputValue(), "Shared-new");
      assert(await btn("example").isVisible());

      // Returning a focused checkbox to its initial value still pins its row.
      await name.fill("Backup");
      const high = page.getByRole("checkbox", { name: "High", exact: true });
      const toggle = () => touch ? high.tap() : high.press("Space");
      await toggle();
      await toggle();
      assert(await submit.isDisabled());
      connection.revision++;
      const savedRoutes = [...allowed_routes, choice];
      connection.allowed_routes = savedRoutes;
      await page.clock.fastForward(10_001);
      await keep.waitFor();
      await toggle();
      assert(await btn("example").isVisible());
      assert(await submit.isDisabled());
      await toggle();
      assert(await keep.isDisabled());

      // Reverting High must not turn a rename into a replacement model list.
      await name.fill("Renamed");
      await click(keep);
      await keep.waitFor({ state: "hidden" });
      assert.equal(writes.length, 0);
      const revision = connection.revision;
      await click(submit);
      await page.getByText("Connection saved.").waitFor();
      assert.deepEqual(writes.splice(0), [
        { name: "Renamed", allowed_routes: savedRoutes, expected_revision: revision, max_concurrency: 6 },
      ]);

      // A newer revision can arrive between removing and replacing a suffix.
      await name.fill("Renamed-old");
      for (let i = 0; i < 4; i++) await name.press("Backspace");
      assert(await submit.isDisabled());
      connection.revision++;
      connection.name = "Latest";
      await page.clock.fastForward(10_001);
      await keep.waitFor();
      await name.pressSequentially("-new");
      assert.equal(await name.inputValue(), "Renamed-new");
      assert(await submit.isDisabled());
      await click(btn("Use saved values"));
      await keep.waitFor({ state: "hidden" });

      const limit = page.getByRole("spinbutton", { name: /Maximum concurrent jobs/ });
      await limit.fill("7");
      connection.revision++;
      connection.name = "Updated";
      await page.clock.fastForward(10_001);
      await keep.waitFor();
      assert.equal(await limit.inputValue(), "7");
      await click(keep);
      await keep.waitFor({ state: "hidden" });
      assert.equal(await name.inputValue(), "Updated");
      assert.equal(writes.length, 0);
      await click(submit);
      await page.getByText("Connection saved.").waitFor();
      assert.deepEqual(writes.splice(0), [
        { name: "Updated", allowed_routes: savedRoutes, expected_revision: revision + 3, max_concurrency: 7 },
      ]);
    }
  }

  await page.goto("/findings/abcdef12?repository=example/api&occurrence_id=7");
  const days = page.getByRole("spinbutton", { name: /Valid for/ });
  const savedDecision = page.getByText("Decision recorded.", { exact: true });
  const confirm = btn("Confirm decision");
  assert.equal(await days.inputValue(), "180");
  const expiry = page.getByText(/^Expiry · /);
  assert.equal(await expiry.count(), 1);
  assert.match(await expiry.innerText(), /2030/);
  await days.fill("3651");
  await days.press("Tab");
  assert(await confirm.isDisabled());
  await days.fill("7");
  const decisions = "**/api/findings/abcdef12/decisions";
  await page.route(decisions, r => r.abort("internetdisconnected"), { times: 1 });
  await page.context().setOffline(true);
  await page.waitForFunction(() => !navigator.onLine);
  await click(confirm);
  await page.getByText("Decision failed.", { exact: true }).waitFor();
  await page.context().setOffline(false);
  await page.waitForFunction(() => navigator.onLine);
  assert.equal(writes.length, 0);

  const decision = page.getByRole("combobox", { name: "Decision" });
  const held = Promise.withResolvers();
  await page.route(decisions, r => held.promise.then(() => r.fallback()), { times: 1 });
  const sending = page.waitForRequest(decisions);
  await click(confirm);
  await sending;
  await page.getByRole("combobox", { name: "Decision", disabled: true }).waitFor();
  assert(!(await days.isEditable()));
  await days.evaluate(input => input.form.requestSubmit());
  held.resolve();
  await savedDecision.waitFor();
  assert.equal(writes.length, 1);
  await days.fill("3651");
  await days.press("Tab");
  assert(await confirm.isDisabled());
  await selectLast(decision, /^reopen$/);
  await days.waitFor({ state: "hidden" });
  assert(await confirm.isEnabled());
  await click(confirm);
  await savedDecision.waitFor();
  assert.deepEqual(writes.map(w => w.decision), ["false_positive", "reopen"]);
  assert.equal(writes[0].expires_days, 7);
  assert(!("expires_days" in writes[1]));
  writes.length = 0;

  const limit = page.getByRole("spinbutton");
  const capacity = page.getByText("1 parallel job shared by its teams", { exact: true });
  const save = btn("Save model policy");
  const selected = page.getByRole("combobox", { name: "Assigned connection", exact: true });
  const teamUrl = "/teams/1?team_id=1&tab=models";
  async function stayWhileSaving() {
    await click(btn("Members"));
    await page.getByRole("dialog", { name: "Leave while saving?" }).waitFor();
    assert(await btn("Leave page").isVisible());
    await click(btn("Stay on page"));
    await btn("Stay on page").waitFor({ state: "hidden" });
  }
  const description = page.getByRole("textbox", { name: "Description", exact: true });
  const editPolicy = page.getByRole("button", { name: /Change the team's model policy/ });
  await page.goto(teamUrl);
  await click(btn("Edit details"));
  await description.fill("Draft");
  await click(btn("Members"));
  await click(btn("Keep editing"));
  await btn("Keep editing").waitFor({ state: "hidden" });
  assert.equal(new URL(page.url()).searchParams.get("tab"), "models");
  assert.equal(await description.inputValue(), "Draft");
  await click(btn("Members"));
  await click(btn("Discard and leave"));
  await page.getByRole("heading", { name: "Members", exact: true }).waitFor();
  assert.equal(await description.inputValue(), "API");
  assert.equal(writes.length, 0);
  await click(btn("Close details"));

  // Focus must be set before the next frame, whether the editor is closed or open.
  const memberEmail = page.getByRole("textbox", { name: /^Account email/ });
  const memberRole = page.getByRole("combobox", { name: /^Team role/ });
  await click(btn("Next"));
  await btn("Viewer").waitFor();
  if (!touch) await page.clock.pauseAt(new Date(await page.evaluate(() => Date.now() + 1000)));
  for (let i = 0; i < 2; i++) {
    await click(btn("Viewer"));
    assert.equal(await memberEmail.inputValue(), member.email);
    assert(await memberEmail.evaluate(el => el.matches(":focus")));
    assert(await btn("Save membership").isDisabled());
    if (!touch) {
      await page.keyboard.press("Enter");
      await page.keyboard.press("Tab");
      await page.clock.runFor(17);
      assert(await memberRole.evaluate(el => el.matches(":focus")));
    }
  }
  if (!touch) await page.clock.resume();
  async function saveMembership(expected) {
    await click(btn("Save membership"));
    await page.getByText("Membership saved.").waitFor();
    assert.deepEqual(writes.splice(0).map(({ email, role }) => [email, role]), [[member.email, expected]]);
  }
  await click(btn("Remove member"));
  const memberRefresh = Promise.withResolvers();
  await page.route("**/api/teams/1/members?offset=50", r => memberRefresh.promise.then(() => r.fallback()), { times: 1 });
  await click(btn("Remove member").last());
  await btn("Choose another account").waitFor({ state: "hidden" });
  assert.equal(await memberEmail.inputValue(), "");
  memberRefresh.resolve();
  await page.getByText("No members on this page").waitFor();
  async function restoreViewer() {
    await memberEmail.fill(member.email);
    assert(await btn("Save membership").isDisabled());
    await click(memberRole);
    await click(page.getByRole("option", { name: /^Viewer/ }));
    await saveMembership("viewer");
  }
  await restoreViewer();
  await click(btn("Viewer"));
  // Removing an earlier row moves the selected viewer onto page one.
  await selectLast(memberRole, /^Maintainer/);
  await click(btn("Previous"));
  if (touch) {
    member.email = "member2@example.test";
    members[0].email = member.email;
  }
  await click(btn("Remove member"));
  await click(btn("Remove member").last());
  await btn("Viewer").waitFor();
  assert.equal(await memberEmail.inputValue(), member.email);
  assert.match(await memberRole.innerText(), /Maintainer/);
  assert(await btn("Save membership").isEnabled());
  assert(await btn("Next").isEnabled());
  loseRemovalResponse = true;
  await click(btn("Remove member"));
  await click(btn("Remove member").last());
  await page.getByText("Could not confirm the action.").waitFor();
  await page.clock.fastForward(10_001);
  await page.getByText("next@example.test", { exact: true }).waitFor();
  assert(await btn("Next").isEnabled());
  assert.equal(await memberEmail.inputValue(), "");
  assert(await memberEmail.isEditable());
  await restoreViewer();
  await click(btn("Viewer"));
  await selectLast(memberRole, /^Maintainer/);
  assert.match(await memberRole.innerText(), /Maintainer/);
  assert(await btn("Save membership").isEnabled());
  assert.equal(writes.length, 0);
  await saveMembership("maintainer");
  await click(btn("Maintainer"));
  assert(!(await memberEmail.isEditable()));
  members[0].role = "viewer";
  await page.clock.fastForward(10_001);
  await btn("Viewer").waitFor();
  assert.match(await memberRole.innerText(), /Viewer/);
  assert(await btn("Save membership").isDisabled());
  await memberEmail.press("Enter");
  await click(btn("Choose another account"));
  assert(await memberEmail.evaluate(el => el.matches(":focus")));
  await memberEmail.fill("other@example.test");
  await selectLast(memberRole, /^Maintainer/);
  assert(await btn("Save membership").isEnabled());
  if (touch) await memberEmail.tap();
  await memberEmail.fill(` ${member.email.toUpperCase()} `);
  assert(await btn("Save membership").isDisabled());
  await memberEmail.press("Enter");
  assert.equal(writes.length, 0);

  await click(btn("Model and account"));
  await capacity.waitFor();
  await click(editPolicy);
  await selectLast(selected, /Dedicated/);
  await selectLast(page.getByRole("combobox", { name: "Model", exact: true }), /example/);
  if (touch) await limit.tap();
  else await limit.focus();
  await limit.fill("6");
  await limit.press("Tab");
  assert.match(await selected.innerText(), /Dedicated/);
  assert(await capacity.isVisible());
  await click(save);
  await btn("Keep my changes").waitFor();
  assert.equal(puts.length, 1);
  assert.equal(puts[0].connection_id, 2);
  assert.equal(puts[0].reasoning_effort, "high");
  assert.equal(puts[0].expected_revision, 5);
  assert.equal(puts[0].expected_connection_revision, 7);
  assert.equal(puts[0].max_concurrency, 6);
  assert(await save.isDisabled());
  assert.equal(await limit.inputValue(), "6");
  assert(await capacity.isVisible());
  assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
  await click(btn("Keep my changes"));
  await btn("Discard changes").waitFor();
  assert.equal(puts.length, 1);
  assert(await save.isDisabled());
  const effort = page.getByRole("combobox", { name: /^Reasoning/ });
  assert(await effort.evaluate(el => document.activeElement === el));
  await click(effort);
  const low = page.getByRole("option", { name: "Low", exact: true });
  await low.waitFor();
  assert.equal(await page.getByRole("option").count(), 1);
  if (touch) await low.tap();
  else await page.keyboard.press("Enter");
  await low.waitFor({ state: "hidden" });
  assert(await save.isEnabled());
  assert.equal(await limit.inputValue(), "6");
  assert.match(await selected.innerText(), /Dedicated/);
  assert(await capacity.isVisible());
  const policyRetry = page.waitForRequest(r => r.method() === "PUT" && r.url().endsWith("/api/teams/1/model-policy"));
  await click(save);
  await policyRetry;
  await stayWhileSaving();
  policyResponse.resolve();
  await page.getByText("Team model policy saved.").waitFor();
  await page.getByText("2 parallel jobs shared by its teams", { exact: true }).waitFor();
  assert.deepEqual(puts, [puts[0], { ...puts[0], expected_connection_revision: 8, reasoning_effort: "low" }]);

  if (touch) await limit.tap();
  else await limit.focus();
  await limit.fill("9");
  await limit.press("Tab");
  await click(btn("Edit details"));
  const teamName = page.getByRole("textbox", { name: /^Team name/ });
  await description.fill("API v2");
  team.name = "Payments";
  team.description = "Payments API";
  team.revision++;
  await page.clock.fastForward(10_001);
  await page.getByText("Original: “API” · Saved: “Payments API”").waitFor();
  assert.equal(await description.inputValue(), "API v2");
  await description.fill("API");
  await description.press("Space");
  assert.equal(await description.inputValue(), "API ");
  assert(await description.evaluate(el => document.activeElement === el));
  await teamName.fill("Renamed");
  assert(await btn("Save team").isDisabled());
  await click(btn("Sign out"));
  await btn("Keep editing").waitFor();
  assert.equal(await page.getByRole("dialog").count(), 1);
  assert(await page.getByRole("dialog", { name: /team details and model policy/ }).isVisible());
  await click(btn("Keep editing"));
  await click(btn("Keep my team edits"));
  assert.equal(await teamName.inputValue(), "Renamed");
  assert.equal(writes.length, 0);
  // Control only the next team write's deadline. Leave its HTTP request unanswered.
  const deadline = await page.evaluateHandle(() => {
    const timeout = AbortSignal.timeout, timer = new AbortController();
    AbortSignal.timeout = ms => {
      if (ms !== 30_000) return timeout(ms);
      AbortSignal.timeout = timeout;
      return timer.signal;
    };
    return timer;
  });
  const patch = r => r.url().endsWith("/api/teams/1") && r.method() === "PATCH";
  const hold = route => {
    if (!patch(route.request())) return route.fallback();
    writes.push(route.request().postDataJSON());
  };
  await page.route("**/api/teams/1", hold);
  const pending = page.waitForRequest(patch);
  // The deadline must start even when the browser reports a stale offline state.
  await page.evaluate(() => dispatchEvent(new Event("offline")));
  await click(btn("Save team"));
  await pending;
  await stayWhileSaving();
  assert(await btn("Discard team edits").isDisabled());
  assert(!await teamName.isEditable() && !await description.isEditable());
  await page.unroute("**/api/teams/1", hold);
  const failedRead = page.waitForResponse(r => r.url().endsWith("/api/teams/1") && r.status() === 503);
  await page.route("**/api/teams/1", r => r.fulfill({ status: 503 }), { times: 1 });
  await deadline.evaluate(timer => timer.abort(new DOMException("Deadline", "TimeoutError")));
  await page.evaluate(() => dispatchEvent(new Event("online")));
  await failedRead;
  await page.getByText("Could not confirm the team update").waitFor();
  assert.equal(await limit.inputValue(), "9");
  assert(await btn("Discard team edits").isEnabled());
  assert(await teamName.isEditable() && await description.isEditable());
  assert.equal(await description.inputValue(), "Payments API");
  const update = { name: "Renamed", description: "Payments API", expected_revision: 2, reason: "Team updated" };
  assert.deepEqual(writes.splice(0), [update]);
  // The retry must update the visible detail even if both refreshes stall.
  const selector = Promise.withResolvers();
  await page.route("**/api/teams/1", r => r.request().method() === "GET"
    ? selector.promise.then(() => r.fallback()) : r.fallback());
  const refreshing = page.waitForRequest("**/api/teams?limit=100");
  await page.route("**/api/teams?limit=100", r => selector.promise.then(() => r.fallback()));
  await click(btn("Save team"));
  await refreshing;
  await btn("Edit details").waitFor();
  await page.getByRole("heading", { name: "Renamed", exact: true }).waitFor();
  selector.resolve();
  if (!touch) assert(await btn("Edit details").evaluate(el => document.activeElement === el));
  assert.deepEqual(writes.splice(0), [update]);
  assert.equal(await limit.inputValue(), "9");

  // A later poll must win over the delayed response to our next edit.
  await click(btn("Edit details"));
  await description.fill("Delayed");
  team.name = "Renamed elsewhere";
  team.revision++;
  await page.clock.fastForward(10_001);
  await click(btn("Keep my team edits"));
  assert.equal(writes.length, 0);
  const saved = { ...team, description: "Delayed", revision: team.revision + 1 };
  const delayed = Promise.withResolvers();
  await page.route("**/api/teams/1", r => patch(r.request())
    ? delayed.promise.then(() => r.fulfill({ json: saved })) : r.fallback());
  const saving = page.waitForRequest(patch);
  await click(btn("Save team"));
  assert.deepEqual((await saving).postDataJSON(), {
    ...update, name: team.name, description: saved.description, expected_revision: team.revision,
  });
  team.name = "Latest";
  team.revision = saved.revision + 1;
  await page.clock.fastForward(10_001);
  const latest = page.getByRole("heading", { name: team.name, exact: true });
  await latest.waitFor();
  const refreshDetail = Promise.withResolvers();
  await page.route("**/api/teams/1", r => refreshDetail.promise.then(() => r.fallback()));
  delayed.resolve();
  await btn("Edit details").waitFor();
  assert(await latest.isVisible());
  await click(btn("Edit details"));
  assert.equal(await teamName.inputValue(), team.name);
  await click(btn("Close details"));
  refreshDetail.resolve();
  const dialog = page.getByRole("dialog", { name: "Discard model policy changes?" });
  await click(btn("Members"));
  await click(dialog.getByRole("button", { name: "Keep editing" }));
  await dialog.waitFor({ state: "hidden" });
  assert.equal(new URL(page.url()).searchParams.get("tab"), "models");
  assert.equal(await btn("Model and account").getAttribute("aria-current"), "true");
  assert.equal(await limit.inputValue(), "9");
  assert.equal(puts.length, 2);

  await click(btn("Sign out"));
  await dialog.or(btn("Sign in")).first().waitFor();
  assert.equal(logouts, 0);
  assert(await dialog.isVisible());
  await click(btn("Keep editing"));
  await dialog.waitFor({ state: "hidden" });
  assert.equal(logouts, 0);
  assert.equal(await limit.inputValue(), "9");
  await click(btn("Sign out"));
  await click(dialog.getByRole("button", { name: "Sign out", exact: true }));
  await btn("Sign in").waitFor();
  assert.equal(logouts, 1);
  assert.equal(puts.length, 2);

  const owner = { id: "owner", email: "owner@example.test", active: true, role: "owner", access_revision: 1 };
  await page.route("**/api/me", route => route.fulfill({ json: owner }));
  await page.goto(teamUrl);
  await click(btn("Edit details"));
  // A 409 need not mean that a newer revision exists.
  const duplicate = "A team with this name already exists";
  let attempts = 0;
  const rejectName = route => {
    if (!patch(route.request())) return route.fallback();
    attempts++;
    return route.fulfill({ status: 409, json: { detail: duplicate } });
  };
  await page.route("**/api/teams/1", rejectName);
  await teamName.fill("Taken");
  const unchanged = page.waitForResponse(r => r.url().endsWith("/api/teams/1") && r.request().method() === "GET");
  await click(btn("Save team"));
  await unchanged;
  await page.getByText(duplicate, { exact: true }).waitFor();
  assert(await teamName.isEditable() && await teamName.inputValue() === "Taken");
  await click(btn("Members"));
  await click(btn("Discard and leave"));
  await page.getByRole("heading", { name: "Members", exact: true }).waitFor();
  assert.equal(await teamName.inputValue(), team.name);
  assert.equal(await page.getByText(duplicate).count(), 0);
  assert.equal(attempts, 1);
  await page.unroute("**/api/teams/1", rejectName);

  // A rejected save must wait for both account and team revalidation.
  await click(btn("Model and account"));
  await click(editPolicy);
  await limit.fill("9");
  await limit.press("Tab");
  await teamName.fill("Rejected");
  const accessCheck = Promise.withResolvers();
  const reject = Promise.withResolvers();
  let retryAccess = false;
  if (touch) await page.route("**/api/me", async route => {
    await accessCheck.promise;
    await route.fulfill({ status: 401, json: {} });
  }, { times: 1 });
  let rejected = 0;
  const refuse = async route => {
    if (!patch(route.request())) {
      if (!touch && rejected && !retryAccess) await accessCheck.promise;
      return route.fallback();
    }
    rejected++;
    await reject.promise;
    return route.fulfill({ status: touch ? 401 : 403, json: {} });
  };
  await page.route("**/api/teams/1", refuse);
  const started = page.waitForRequest(patch);
  await click(btn("Save team"));
  await started;
  if (touch) {
    await click(btn("Members"));
    await click(btn("Leave page"));
    await page.getByRole("heading", { name: "Members", exact: true }).waitFor();
    assert(!await teamName.isEditable() && !await description.isEditable());
    await click(btn("Open navigation"));
    await click(page.getByRole("link", { name: "Teams", exact: true }));
    await click(btn("Leave page"));
    await click(page.getByRole("link", { name: team.name, exact: true }));
    await btn("Edit details").waitFor();
    assert(await btn("Edit details").isDisabled());
  }
  const checkingAccount = page.waitForRequest("**/api/me");
  reject.resolve();
  const checkMe = await checkingAccount;
  await teamName.waitFor({ state: "hidden" });
  await btn("Edit details").waitFor({ state: "hidden" });
  if (!touch) {
    await (await checkMe.response()).finished();
    await afterRender();
    team.name = "Revalidated";
    team.revision++;
  }
  assert.equal(await btn("Edit details").count(), 0);
  if (touch) {
    accessCheck.resolve();
    await btn("Sign in").waitFor();
    await page.goto(teamUrl);
    await click(editPolicy);
  } else {
    await page.clock.fastForward(10_001);
    assert.equal(await btn("Edit details").count(), 0);
    retryAccess = true;
    await click(btn("Retry access check"));
    await btn("Edit details").waitFor();
    accessCheck.resolve();
    assert(await page.getByText("Team details not saved").isVisible());
    assert.equal(await limit.inputValue(), "9");
  }
  await page.unroute("**/api/teams/1", refuse);
  assert.equal(rejected, 1);

  // Denial must survive a successful save that was already in flight.
  await save.waitFor();
  await click(btn("Edit details"));
  assert.equal(await teamName.inputValue(), team.name);
  await teamName.fill("Late");
  const late = Promise.withResolvers();
  await page.route("**/api/teams/1", r => patch(r.request())
    ? late.promise.then(() => r.fulfill({ json: { ...team, name: "Late", revision: team.revision + 1 } }))
    : r.fallback());
  const pendingEdit = page.waitForRequest(patch);
  await click(btn("Save team"));
  const editing = await pendingEdit;
  const account = Promise.withResolvers();
  await page.route("**/api/me", route => account.promise.then(() => route.fallback()));
  await page.route("**/api/teams/1", route => route.fulfill({ status: 404, json: {} }));
  await page.clock.fastForward(10_001);
  const denied = page.getByText("Team access is unavailable");
  await denied.waitFor();
  const details = page.getByRole("heading", { name: /^(Latest|Revalidated|Late)$/ }).or(editPolicy);
  assert.equal(await details.count(), 0);
  const reread = Promise.withResolvers();
  await page.route("**/api/teams/1", route => reread.promise.then(() => route.fallback()));
  const checking = page.waitForRequest(r => r.method() === "GET" && r.url().endsWith("/api/teams/1"));
  late.resolve();
  assert((await editing.response())?.ok());
  const teamRefresh = await checking;
  async function afterRender() {
    await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
  }
  async function stillDenied() {
    await afterRender();
    assert(await denied.isVisible());
    assert.equal(await details.count(), 0);
  }
  await stillDenied();
  reread.resolve();
  assert.equal((await teamRefresh.response())?.status(), 404);
  await stillDenied();
  // A failed poll cannot restore a workspace from before the denial.
  const failedPoll = page.waitForResponse(r => r.url().endsWith("/api/teams/1") && r.status() === 503);
  await page.route("**/api/teams/1", r => r.fulfill({ status: 503 }), { times: 1 });
  await page.clock.fastForward(10_001);
  await failedPoll;
  await stillDenied();
  const refreshed = page.waitForResponse("**/api/me");
  account.resolve();
  await refreshed;

  // On a fresh visit there is no cached account or team to fall back to.
  await page.addInitScript(() => {
    const timeout = AbortSignal.timeout, timer = new AbortController();
    AbortSignal.timeout = ms => ms === 15_000 ? timer.signal : timeout(ms);
    window.expireRead = () => {
      AbortSignal.timeout = timeout;
      timer.abort(new DOMException("Deadline", "TimeoutError"));
    };
  });
  const stalledReadUrl = touch ? "**/api/me" : "**/api/teams/1";
  await page.route("**/api/teams/1", route => route.fulfill({ json: team }));
  await page.route(stalledReadUrl, () => {}, { times: 1 });
  const loading = page.waitForRequest(stalledReadUrl);
  await page.goto(teamUrl);
  await loading;
  await page.evaluate(() => window.expireRead());
  await click(btn("Retry"));
  await btn("Edit details").waitFor();
  // A missing selected team refreshes the list without discarding a new draft.
  const directory = "**/api/teams?search=*";
  const missingTeam = Promise.withResolvers();
  await page.route("**/api/teams/999", r => missingTeam.promise.then(() => r.fulfill({ status: 404, json: {} })));
  await page.goto("/teams?team_id=999");
  await page.getByRole("link", { name: team.name, exact: true }).waitFor();
  await click(btn("Create team"));
  let submissions = 0;
  await page.route("**/api/teams", route => {
    if (route.request().method() !== "POST") return route.fallback();
    submissions++;
    return route.fulfill({ status: 409, json: { detail: duplicate } });
  });
  await teamName.fill("Taken");
  await description.fill("Billing");
  await page.route(directory, r => r.fulfill({ json: { items: [], total: 0 } }), { times: 1 });
  missingTeam.resolve();
  await page.getByText("No teams yet", { exact: true }).waitFor();
  await page.keyboard.type(" automation");
  assert.equal(await teamName.inputValue(), "Taken");
  assert.equal(await description.inputValue(), "Billing automation");
  assert.equal(submissions, 0);
  await click(btn("Create team"));
  await page.getByText(duplicate, { exact: true }).waitFor();
  await teamName.fill("Available");
  await page.getByText("The previous team details were rejected.", { exact: true }).waitFor();
  assert.equal(await page.getByText(duplicate, { exact: true }).count(), 0);
  assert(await btn("Create team").isEnabled());

  const teamLink = page.getByRole("link", { name: team.name, exact: true });
  const teamHeading = page.getByRole("heading", { name: team.name, level: 1, exact: true });
  const remaining = { ...team, id: 2, name: "Other workspace", role: "viewer" };
  const otherLink = page.getByRole("link", { name: remaining.name, exact: true });
  const focused = el => el.evaluate(node => node === document.activeElement);
  const teamsHeading = page.getByRole("heading", { name: "Teams", level: 1, exact: true });

  // An admin can open a row while the selected team's role is still loading.
  const loadRole = Promise.withResolvers();
  let approved = false;
  const twoTeams = r => r.fulfill({ json: {
    items: [team, { ...remaining, pending_requests: approved ? 0 : 1 }], total: 2,
  } });
  await page.route(directory, twoTeams);
  await page.route("**/api/teams/1", r => loadRole.promise.then(() => r.fulfill({ json: team })), { times: 1 });
  await page.goto("/teams?team_id=1");
  await click(teamLink);
  await page.waitForURL("/teams/1?team_id=1");
  await teamLink.waitFor({ state: "detached" });
  await page.goBack();
  await teamLink.waitFor();
  assert(await focused(teamLink));
  await page.keyboard.press("Tab");
  assert(await focused(otherLink));
  const loadedRole = page.waitForResponse("**/api/teams/1");
  loadRole.resolve();
  await (await loadedRole).finished();
  await afterRender();
  assert(await focused(otherLink));

  // Two visits to the same URL can point back to different rows.
  await page.goForward();
  await teamHeading.waitFor();
  if (touch) await click(btn("Open navigation"));
  await click(page.getByRole("link", { name: "Teams", exact: true }));
  await page.waitForURL("/teams?team_id=1");
  await page.route("**/api/teams/2", r => r.fulfill({ json: remaining }));
  await page.route("**/api/teams/2/repositories?*", r => r.fulfill({ json: { items: [] } }));
  await click(otherLink);
  await page.getByRole("heading", { name: remaining.name, level: 1, exact: true }).waitFor();
  await page.goBack();
  await otherLink.waitFor();
  assert(await focused(otherLink));
  await page.goBack();
  await teamHeading.waitFor();
  await page.goBack();
  await teamLink.waitFor();
  assert(await focused(teamLink));

  // A new trip through the queue replaces the forward trip to a team.
  await click(page.getByRole("navigation", { name: "Team administration" })
    .getByRole("link", { name: "Repository requests" }));
  await page.getByRole("heading", { name: "Repository requests", level: 1 }).waitFor();
  await page.goBack();
  await teamLink.waitFor();
  assert(!await focused(teamLink));

  // Approving another team's last request changes the admin's own revision.
  const request = { id: 8, team_id: 2, team_name: remaining.name, status: "pending",
    repository_name: repository.repository, submitted_at: "2026-04-04T00:00:00Z" };
  await page.route("**/api/repository-requests?team_id=2", r => r.fulfill({ json:
    approved ? { pending: 0, items: [] } : { pending: 1, items: [request] },
  }));
  await page.route("**/api/teams/2/documentation", r => r.fulfill({ json: { default_mode: "off", items: [] } }));
  await page.route("**/8/approve", r => {
    approved = true;
    return r.fulfill({ json: { ...request, status: "approved" } });
  });
  const requestsLink = page.getByRole("row").filter({ has: otherLink }).locator('a[href*="tab=requests"]');
  await click(requestsLink);
  await click(approval);
  const approvalAccount = Promise.withResolvers();
  await page.route("**/api/me", r => approvalAccount.promise.then(() =>
    r.fulfill({ json: { ...owner, access_revision: 2 } })));
  const checkingApproval = page.waitForRequest("**/api/me");
  await click(approval.nth(1));
  await checkingApproval;
  await page.getByText("0 pending", { exact: true }).waitFor();
  await page.goBack();
  await otherLink.waitFor();
  assert.equal(await requestsLink.count(), 0);
  assert(await focused(otherLink));
  // The new access revision replaces the list after the reader moved on.
  await page.keyboard.press("Shift+Tab");
  assert(await focused(teamLink));
  const refreshedList = page.waitForRequest(directory);
  approvalAccount.resolve();
  await refreshedList;
  await teamLink.waitFor();
  assert(await focused(teamLink));
  // A new visit through history still returns to the team that was opened.
  await page.goForward();
  await page.getByText("0 pending", { exact: true }).waitFor();
  await page.goBack();
  await otherLink.waitFor();
  assert(await focused(otherLink));

  // A later poll can remove a link even when Back found fresh data.
  await page.route(directory, r => r.fulfill({ json: { items: [team], total: 1 } }), { times: 1 });
  await page.clock.fastForward(10_001);
  await otherLink.waitFor({ state: "detached" });
  assert(await focused(teamsHeading));
  await page.unroute(directory, twoTeams);

  // A renamed team may be absent from the very first search result on Back.
  await page.route(directory, r => r.fulfill({ json: { items: [team], total: 1 } }), { times: 1 });
  await page.goto("/teams?search=" + encodeURIComponent(team.name));
  await click(teamLink);
  await teamHeading.waitFor();
  await page.route(directory, r => r.fulfill({ json: { items: [], total: 0 } }), { times: 1 });
  await page.goBack();
  await page.getByText("No matching teams", { exact: true }).waitFor();
  assert(await focused(teamsHeading));

  // Search can start before an evicted list has any row to restore.
  await page.goForward();
  await teamHeading.waitFor();
  const firstResults = Promise.withResolvers();
  await page.route(directory, r => firstResults.promise.then(() =>
    r.fulfill({ json: { items: [team], total: 1 } })), { times: 1 });
  await page.goBack();
  const findTeam = page.getByRole("combobox", { name: "Find a team", exact: true });
  await findTeam.focus();
  assert.equal(await teamLink.count(), 0);
  firstResults.resolve();
  await teamLink.waitFor();
  assert(await focused(findTeam));
  await page.keyboard.press("End");
  await page.keyboard.type("X");
  assert.equal(await findTeam.inputValue(), team.name + "X");

  // A member can start using the directory before their only workspace loads.
  const workspace = Promise.withResolvers();
  let directoryReads = 0;
  let selectorReads = 0;
  await page.route(directory, r => {
    directoryReads++;
    return r.fallback();
  });
  const reader = { ...owner, id: "reader", role: "member" };
  await page.route("**/api/me", r => r.fulfill({ json: reader }));
  await page.route("**/api/teams?limit=100", async r => {
    selectorReads++;
    await workspace.promise;
    await r.fulfill({ json: { items: [team], total: 1 } });
  });
  const demoted = { ...team, revision: team.revision + 1, role: "viewer" };
  await page.route("**/api/teams/1", r => r.fulfill({ json: demoted }));
  await page.goto("/teams");
  await teamLink.focus();
  const selectedTeam = page.waitForResponse("**/api/teams/1");
  workspace.resolve();
  await (await selectedTeam).finished();
  await page.waitForURL("/teams?team_id=1");
  await afterRender();
  assert(await focused(teamLink));
  assert.equal(directoryReads, 1);
  assert.equal(selectorReads, 1);
  await page.getByRole("row").filter({ has: teamLink }).getByText(/Viewer/).waitFor();
  await page.keyboard.press("Enter");
  await page.waitForURL("/teams/1?team_id=1");
  const kept = { items: [remaining], total: 1 };
  async function expectRevocation(path, response) {
    // Neither the regular poll nor the new list may hide a stale row for us.
    const change = Promise.withResolvers();
    const release = Promise.withResolvers();
    await page.route(path, r => change.promise.then(() => r.fulfill(response)));
    await page.route(directory, r => release.promise.then(() => r.fulfill({ json: kept })));
    const polls = Promise.all([page.waitForRequest(path), page.waitForRequest(directory)]);
    await page.clock.fastForward(10_001);
    await polls;
    const replacement = page.waitForRequest(directory);
    change.resolve();
    await replacement;
    assert.equal(await teamLink.count(), 0);
    release.resolve();
    await otherLink.waitFor();
  }
  // Back can reuse this account's list, but a denial must replace it.
  await page.route(directory, () => {});
  await page.goBack();
  await teamLink.waitFor();
  await expectRevocation("**/api/teams/1", { status: 404, json: {} });

  await page.route("**/api/teams?*", r => r.fulfill({ json: { items: [team, remaining], total: 2 } }));
  // An initial list request that outlives the selector must still time out.
  await page.route(directory, () => {}, { times: 1 });
  const stalledList = page.waitForRequest(directory);
  await page.goto("/teams");
  await stalledList;
  await page.evaluate(() => window.expireRead());
  const accessRow = page.getByRole("row").filter({ has: teamLink });
  await accessRow.getByText(/Maintainer/).waitFor();

  // Returning to all teams can reuse the list but not its superseded role.
  await page.route("**/api/teams/1", r => r.fulfill({ json: demoted }));
  await click(teamLink);
  await page.waitForURL("/teams/1?team_id=1");
  // Going Back before the detail renders can cancel the read after HTTP completion.
  await teamHeading.waitFor();
  await page.goBack();
  await accessRow.getByText(/Viewer/).waitFor();
  if (touch) {
    await accessRow.getByText("Your access", { exact: true }).waitFor();
    assert((await teamLink.boundingBox()).height >= 44);
  }
  assert(await focused(teamLink));

  async function returnToStaleList(remove = teamLink) {
    await page.clock.fastForward(6_000);
    const release = Promise.withResolvers();
    const json = remove === teamLink ? kept : { items: [team], total: 1 };
    await page.route(directory, r => release.promise.then(() => r.fulfill({ json })), { times: 1 });
    await page.goBack();
    await teamLink.waitFor();
    assert(await focused(teamLink));
    return async () => {
      release.resolve();
      await remove.waitFor({ state: "detached" });
    };
  }
  // A refresh removes the newly focused row but retains the original one.
  await page.goForward();
  await teamHeading.waitFor();
  const removeAfterTab = await returnToStaleList(otherLink);
  await page.keyboard.press("Tab");
  assert(await focused(otherLink));
  await removeAfterTab();
  assert(await focused(teamsHeading));
  // The selector catches up after the list. Adding team_id is still this visit.
  const selectorUrl = "**/api/teams?limit=100";
  const oneTeam = r => r.fulfill({ json: { items: [team], total: 1 } });
  await page.route(selectorUrl, oneTeam, { times: 1 });
  await page.route(directory, oneTeam, { times: 1 });
  await page.clock.fastForward(10_001);
  await page.waitForURL("/teams?team_id=1");
  await afterRender();
  assert(await focused(teamsHeading));

  // Forward and Back revisit the same entry. A refresh must not steal typing.
  await page.goForward();
  await teamHeading.waitFor();
  const removeWhileTyping = await returnToStaleList();
  await findTeam.focus();
  await removeWhileTyping();
  assert(await focused(findTeam));

  // A single workspace resolving on the detail page adds team_id on Back.
  const sole = Promise.withResolvers();
  await page.route(selectorUrl, r => sole.promise.then(() => oneTeam(r)), { times: 1 });
  await page.goto("/teams");
  await teamLink.waitFor();
  await click(teamLink);
  await teamHeading.waitFor();
  const resolved = page.waitForResponse(selectorUrl);
  sole.resolve();
  await (await resolved).finished();
  const removeOnReturn = await returnToStaleList();
  await page.waitForURL("/teams?team_id=1");
  await removeOnReturn();
  assert(await focused(teamsHeading));
  await page.goForward();
  await teamHeading.waitFor();
  await page.goBack();
  await page.waitForURL("/teams?team_id=1");
  await otherLink.waitFor();
  assert(await focused(teamsHeading));

  // Losing another membership changes access, not the selected workspace's role.
  const selectedOther = page.waitForResponse("**/api/teams/2");
  await page.goto("/teams?team_id=2");
  await (await selectedOther).finished();
  await teamLink.waitFor();
  await otherLink.waitFor();
  await page.route("**/api/teams?limit=100", r => r.fulfill({ json: kept }));
  await expectRevocation("**/api/me", { json: { ...reader, access_revision: reader.access_revision + 1 } });
  assert.deepEqual(errors, []);
  console.log(width, touch ? "touch" : "keyboard", "passed: provider changes, repository limit, capacity, 409 and explicit retry, focused draft, navigation, reload and logout");
  await page.close();
}

(async () => {
  const browser = await chromium.launch({ executablePath: process.env.CHROME });
  try {
    for (const width of [390, 1440]) await require("./run-controls.browser.cjs")(browser, dist, width);
    for (const width of [390, 1440]) await verify(browser, width);
    for (const width of [390, 1440]) await require("./ownership.browser.cjs")(browser, dist, width);
  } finally {
    await browser.close();
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
