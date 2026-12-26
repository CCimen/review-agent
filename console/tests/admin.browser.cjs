// Shared shell responses are recreated for every owner session.
async function asOwner(page, touch) {
  await page.addInitScript(theme => localStorage.setItem("review-agent.theme", theme), touch ? "dark" : "light");
  const team = { id: 1, name: "Platform", description: "API", role: "maintainer", revision: 1, repository_count: 1 };
  const owner = { id: "owner", email: "owner@example.test", active: true, role: "owner", access_revision: 1 };
  const models = [
    { provider: "openai-codex", model: "original" },
    { provider: "anthropic", model: "replacement" },
  ];
  const data = {
    "/api/overview": { active_requests: 0 },
    "/api/providers/models": { capability: { configured: true }, items: models },
    "/api/model-connections/1/runtime": { configured: true, accounts: [] },
    "/api/model-connections/1/models": models,
    "/api/me": owner, "/api/version": { version: "development" },
    "/api/teams": { items: [team], total: 1 }, "/api/teams/1": team,
    "/api/repository-requests": {
      pending: 1, items: [{ id: 8, team_id: 1, team_name: team.name, status: "pending",
        repository_name: "demo/payments", submitted_at: "2026-04-04T00:00:00Z" }],
    },
    "/api/teams/1/repositories": { items: [], next_after_id: null },
    "/api/providers/runtime": { capability: { configured: false } },
    "/api/providers": { capability: { configured: false }, items: [] },
    "/api/access/connection": { status: "connected", issues: [] },
  };
  const session = { logouts: 0 };
  await page.route("/api/**", route => {
    const req = route.request();
    const api = new URL(req.url()).pathname;
    if (api === "/api/auth/logout" && req.method() === "POST") session.logouts++;
    if (api === "/api/me" && session.logouts) return route.fulfill({ status: 401, json: {} });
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
  async function afterRender() {
    await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
  }
  return { page, touch, data, session, owner, team, btn, click, selectLast, afterRender };
}

async function controlDeadlines(page) {
  // Hold real fetches open until their confirmation and read deadlines fire.
  await page.addInitScript(() => {
    const timeout = AbortSignal.timeout.bind(AbortSignal);
    const timers = new Map();
    window.expire = {};
    AbortSignal.timeout = ms => {
      if (![10_000, 15_000, 30_000].includes(ms)) return timeout(ms);
      const timer = new AbortController();
      const group = timers.get(ms) ?? [];
      timers.set(ms, group);
      // A captured deadline includes concurrent reads, never a later retry.
      const count = group.push(timer);
      window.expire[ms] = () => {
        for (const active of group.slice(0, count)) {
          active.abort(new DOMException("Deadline", "TimeoutError"));
        }
      };
      return timer.signal;
    };
  });
}

function sharedConnection() {
  return { id: 1, name: "Shared", team_id: null, runtime_key: "shared", state: "enabled",
    revision: 2, max_concurrency: 4, allowed_routes: [], accounts: [] };
}

function editableConnection() {
  return { ...sharedConnection(), can_configure: true, can_manage: true,
    allowed_routes: [{ provider: "openai-codex", model: "original", reasoning_efforts: ["high"] }] };
}

function setTeamModels(data) {
  const shared = sharedConnection();
  shared.accounts = [{ provider: "openai-codex", revision: 1, verified: false, label: "" }];
  const assigned = { ...shared, revision: 3, max_concurrency: 1 };
  const choice = { provider: "openai-codex", model: "example", reasoning_efforts: ["high", "low"] };
  const dedicated = { ...shared, id: 2, name: "Dedicated", team_id: 1, runtime_key: "dedicated",
    revision: 7, allowed_routes: [
      { provider: "anthropic", model: "alternate", reasoning_efforts: ["high"] },
      choice,
    ], accounts: [
      { provider: "anthropic", verified: true, label: "" },
      { provider: "openai-codex", verified: true, label: "Build reviews" },
    ] };
  const policy = { team_id: 1, connection: shared, connection_id: null, revision: 5, max_concurrency: 4,
    provider: null, model: null, reasoning_effort: null, effective_provider: "openai-codex",
    effective_model: "example", effective_reasoning_effort: "high" };
  data["/api/teams/1/model-policy"] = policy;
  data["/api/model-connections"] = { items: [assigned, dedicated], next_after_id: null };
  return { choice, dedicated, policy };
}

module.exports = { asOwner, controlDeadlines, editableConnection, setTeamModels };
