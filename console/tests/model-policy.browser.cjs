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
  const refreshSettings = Promise.withResolvers();
  const settingsPage = {
    settings: { ...defaults, model_provider: "openai-codex", model: "original" },
    revision: 1, startup_loads: [], history: [],
  };
  const connection = { ...shared, accounts: [], can_configure: true,
    allowed_routes: [{ provider: "openai-codex", model: "original", reasoning_efforts: ["high"] }] };
  const models = [
    { provider: "openai-codex", model: "original" },
    { provider: "anthropic", model: "replacement" },
  ];
  const writes = [];
  await page.route("**/*", route => {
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
    if (api === "/api/settings" && req.method() === "PUT") {
      const { settings: saved, expected_revision } = req.postDataJSON();
      writes.push([saved.model_provider, saved.model, saved.repository_concurrency,
        saved.active_job_limit, expected_revision]);
      if (expected_revision !== settingsPage.revision)
        return route.fulfill({ status: 409, json: { detail: "Settings changed" } });
      settingsPage.settings = saved;
      settingsPage.revision++;
      return route.fulfill({ json: { id: settingsPage.revision, settings: saved } });
    }
    if (api === "/api/settings" && req.method() === "GET" && settingsPage.revision === 2)
      return refreshSettings.promise.then(() => route.fulfill({ json: settingsPage }));
    if (api === "/api/model-connections/1" && req.method() === "PATCH") {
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
    const data = {
      "/api/settings": settingsPage,
      "/api/providers/models": { capability: { configured: true }, items: models },
      "/api/model-connections/1": connection,
      "/api/model-connections/1/models": models,
      "/api/me": { id: "owner", email: "owner@example.test", active: true, role: "owner", access_revision: 1 },
      "/api/teams": { items: [team], total: 1 }, "/api/teams/1": team,
      "/api/teams/1/members": { items: [], total: 0 },
      "/api/teams/1/repositories": { items: [], next_after_id: null },
      "/api/teams/1/model-policy": policy, "/api/model-connections": { items: [assigned, dedicated], next_after_id: null },
      "/api/overview": { active_requests: 0 }, "/api/version": { version: "development" },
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
    const result = page.waitForResponse(r =>
      new URL(r.url()).pathname === endpoint && ["PUT", "PATCH"].includes(r.request().method()));
    await click(submit);
    await result;
    if (url === "/settings") {
      assert.deepEqual(writes.splice(0), [["anthropic", "replacement", 2, 100, 1]]);
      await page.getByText("Review settings saved.").waitFor();
      assert(await twoPerRepository.isChecked());

      // Another owner saved while we were typing 1000 through the current value, 100.
      await jobs.fill("");
      await jobs.pressSequentially("100");
      settingsPage.settings.active_job_limit = 200;
      settingsPage.revision++;
      settingsPage.history = [{ id: 3, reason: "Changed by another owner", created_at: new Date().toISOString() }];
      refreshSettings.resolve();
      await page.getByText("Changed by another owner").waitFor();
      assert.equal(await jobs.inputValue(), "100");
      assert(await page.getByText("Revision 2", { exact: true }).isVisible());
      await jobs.press("0");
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
      await page.clock.install();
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
    }
  }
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
  await page.goto("/teams");
  await click(btn("Create team"));
  await page.route("**/api/teams", route => route.request().method() === "POST"
    ? route.fulfill({ status: 409, json: { detail: duplicate } }) : route.fallback());
  await teamName.fill("Taken");
  await click(btn("Create team"));
  await page.getByText(duplicate, { exact: true }).waitFor();
  await teamName.fill("Available");
  await page.getByText("The previous team details were rejected.", { exact: true }).waitFor();
  assert.equal(await page.getByText(duplicate, { exact: true }).count(), 0);
  assert(await btn("Create team").isEnabled());
  assert.deepEqual(errors, []);
  console.log(width, touch ? "touch" : "keyboard", "passed: provider changes, repository limit, capacity, 409 and explicit retry, focused draft, navigation, reload and logout");
  await page.close();
}

(async () => {
  const browser = await chromium.launch({ executablePath: process.env.CHROME });
  try {
    for (const width of [390, 1440]) await verify(browser, width);
  } finally {
    await browser.close();
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
