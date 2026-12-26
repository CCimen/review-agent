const assert = require("node:assert/strict");
const { asOwner, controlDeadlines, editableConnection } = require("./admin.browser.cjs");

const { properties } = require("../openapi.json").components.schemas.DeploymentSettings;
const defaults = Object.fromEntries(Object.entries(properties).map(([k, v]) => [k, v.default]));
const secondaryReset = 1_700_604_800;

// Both editors guard a dirty provider change while navigating and saving.
async function changeProvider(admin, url, releaseSave) {
  const { page, touch, btn, click, selectLast, session } = admin;
  const settings = url === "/settings";
  const endpoint = "/api" + url;
  const twoPerRepository = page.getByRole("radio", { name: "Up to two", exact: true });
  const jobs = page.getByRole("spinbutton", { name: /Maximum active reviews/ });
  await page.goto(settings ? "/settings?days=30&team_id=1" : url);
  const editor = page.getByRole("button", { name: /Edit name, capacity/ });
  if (!settings) {
    await editor.waitFor();
    const quota = page.getByRole("table", { name: "Provider quota windows" });
    await quota.getByText("37% used").waitFor();
    await quota.getByRole("columnheader", { name: touch ? "Quota by window" : "Remaining" }).waitFor();
    const extra = "AdditionalDevelopmentCapacityForTeamReviews";
    const unreported = quota.getByRole("row").filter({ hasText: extra });
    assert.match(await unreported.innerText(), /Status unknown/);
    assert.doesNotMatch(await unreported.innerText(), /%/);
    const reset = await page.evaluate(seconds =>
      new Date(seconds * 1000).toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" }),
      secondaryReset);
    for (const [label, used, remaining, resets] of [
      ["5 hours · Primary", "37% used", "63%", "Unknown"],
      ["7 days · Secondary", "100% used", "0%", reset],
    ]) {
      const row = quota.getByRole("row").filter({ hasText: label });
      const values = touch ? [`Remaining · ${remaining}`, `Resets · ${resets}`] : [remaining, resets];
      for (const text of ["Codex", used, ...values]) {
        assert(await row.getByText(text, { exact: true }).isVisible(), `${label}: ${text}`);
      }
      assert.match(await row.innerText(), /Usage allowed/);
    }
    if (touch) {
      await unreported.getByText("Remaining · Unknown", { exact: true }).waitFor();
    } else {
      const buckets = quota.getByRole("rowheader");
      assert.deepEqual(await buckets.allTextContents(), ["Codex", "Codex", extra]);
      assert.equal(await unreported.getByRole("cell").nth(1).innerText(), "Unknown");
      assert(await buckets.last().evaluate(cell => cell.scrollWidth <= cell.clientWidth));
    }
    assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
    await admin.afterRender();
    await page.route(url => url.pathname === endpoint + "/quota/openai-codex" &&
      url.searchParams.get("refresh") === "true", route => route.fulfill({ status: 503, json: {} }));
    await click(btn("Refresh quota"));
    // A provider can pause both windows without changing their percentages.
    const [codex, other] = admin.data[endpoint + "/quota/openai-codex"].snapshot.buckets;
    codex.allowed = false;
    other.limit_reached = true;
    await click(btn("Retry quota"));
    for (const used of ["37% used", "100% used"]) {
      await quota.getByRole("row").filter({ hasText: used }).getByText(/Usage paused/).waitFor();
    }
    assert.match(await unreported.innerText(), /Limit reached/);
    assert.equal(await quota.getByText(/Usage allowed/).count(), 0);
    const suggestions = "**/api/model-connections/1/models";
    assert.equal((await page.requests()).some(r => r.url().endsWith(endpoint + "/models")), false);
    await Promise.all([page.waitForRequest(suggestions), click(editor)]);
  }
  const provider = page.getByRole("combobox", { name: "Provider", exact: true });
  const model = page.getByRole("combobox", { name: /^Model\b/ });
  const submit = btn(settings ? "Save settings" : "Save connection");
  await btn("original").waitFor();
  if (settings) {
    const one = page.getByRole("radio", { name: "One at a time (default)", exact: true });
    assert(await one.isChecked());
    await jobs.fill("");
    await click(btn("Sign out"));
    const stay = btn("Keep editing");
    await stay.waitFor();
    assert.equal(session.logouts, 0);
    await click(stay);
    assert(await submit.isDisabled());
    await jobs.fill(String(defaults.active_job_limit));
    if (touch) await twoPerRepository.tap();
    else await one.press("ArrowDown");
    assert(await twoPerRepository.isChecked());
  }
  await selectLast(provider, /^Anthropic$/);
  // The guard must stay visible even when the dirty editor is collapsed.
  if (!settings) await click(editor);
  await click(btn("Sign out"));
  const guard = page.getByRole("dialog", { name: /^Discard/ });
  await guard.or(btn("Sign in")).first().waitFor();
  assert.equal(session.logouts, 0);
  await click(guard.getByRole("button", { name: "Keep editing" }));
  await guard.waitFor({ state: "hidden" });
  if (!touch) await btn("Sign out").and(page.locator(":focus")).waitFor();
  if (!settings) await click(editor);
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
  const pending = page.waitForRequest(r =>
    new URL(r.url()).pathname === endpoint && ["PUT", "PATCH"].includes(r.method()));
  await click(submit);
  const request = await pending;
  const link = page.getByRole("link", { name: settings ? "Users & roles" : "All connections" });
  await click(link);
  const saving = page.getByRole("dialog", { name: "Leave while saving?", exact: true });
  await saving.getByRole("button", { name: "Leave page" }).waitFor();
  await click(btn("Stay on page"));
  await saving.waitFor({ state: "hidden" });
  assert.equal(new URL(page.url()).pathname, url);
  releaseSave.resolve();
  await request.response();
  return { submit, provider, guard, jobs, twoPerRepository };
}

exports.settings = async function verifySettings({ page, touch }) {
  const admin = await asOwner(page, touch);
  const { btn, click, owner } = admin;
  await controlDeadlines(page);
  const endpoint = "/api/settings";
  const writes = [];
  let releaseSave = Promise.withResolvers();
  const reasons = [];
  let refreshSettings = Promise.withResolvers();
  const settingsPage = {
    settings: { ...defaults, model_provider: "openai-codex", model: "original" },
    revision: 1, defaults_revision: "a".repeat(64), startup_loads: [], history: [],
  };
  await page.route(url => url.pathname === endpoint, async route => {
    const req = route.request();
    if (req.method() === "PUT") {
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
    if (req.method() === "GET" && settingsPage.revision > 1) await refreshSettings.promise;
    return route.fulfill({ json: settingsPage });
  });
  const { submit, guard, jobs, twoPerRepository } = await changeProvider(admin, "/settings", releaseSave);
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
  owner.access_revision++;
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
  owner.access_revision++;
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
};

exports.connection = async function verifyConnection({ page, touch }) {
  const admin = await asOwner(page, touch);
  const { btn, click } = admin;
  await page.clock.install();
  const url = "/model-connections/1";
  const endpoint = "/api/model-connections/1";
  const writes = [];
  const releaseSave = Promise.withResolvers();
  const choice = { provider: "openai-codex", model: "example", reasoning_efforts: ["high", "low"] };
  const connection = editableConnection();
  connection.accounts = [{ provider: "openai-codex", verified: true, revision: 1 }];
  admin.data[endpoint + "/quota/openai-codex"] = {
    provider: "openai-codex", stale: false, refreshing: false, next_refresh_at: null,
    snapshot: { fetched_at: 1700000000, reset_credits_available: null, buckets: [
      { id: "codex", allowed: true, windows: [
        { kind: "primary", used_percent: 37, duration_seconds: 18000, resets_at: null },
        { kind: "secondary", used_percent: 100, duration_seconds: 604800, resets_at: secondaryReset },
      ] },
      { id: "extra", name: "AdditionalDevelopmentCapacityForTeamReviews", allowed: null, windows: [] },
    ] },
  };
  await page.route("**" + endpoint, async route => {
    const req = route.request();
    if (req.method() === "PATCH") {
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
    return route.fulfill({ json: connection });
  });
  const { submit, provider } = await changeProvider(admin, url, releaseSave);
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
  // Saving refreshes the same account. A failed refresh retains its old list.
  const catalog = endpoint + "/models";
  await page.route(catalog, route => route.fulfill({ status: 503, json: {} }));
  await click(submit);
  await page.getByText("Connection saved.").waitFor();
  assert.deepEqual(writes.splice(0), [
    { name: "Shared", allowed_routes, expected_revision: 3, max_concurrency: 6 },
  ]);

  const editor = page.getByRole("main");
  await editor.getByText("Suggestions may be outdated.").waitFor();
  await click(btn("Add a model choice"));
  const added = page.getByRole("group", { name: "Model 2", exact: true });
  const model = added.getByRole("combobox", { name: /^Model\b/ });
  if (touch) await model.tap();
  else await model.focus();
  await page.getByRole("option", { name: "replacement", exact: true }).waitFor();
  await added.getByText("Suggestions may be outdated.").waitFor();
  await page.unroute(catalog);

  // A successful runtime response may still require manual model names.
  admin.data[endpoint + "/runtime"] = { configured: false, accounts: [] };
  let lookups = 0;
  page.on("request", request => {
    if (new URL(request.url()).pathname === endpoint + "/models") lookups++;
  });
  await page.goto(url);
  await page.getByText("Control not configured", { exact: true }).waitFor();
  await click(page.getByRole("button", { name: /Edit name, capacity/ }));
  await btn("replacement").waitFor();
  await admin.afterRender();
  assert.equal(lookups, 0);
  await page.getByRole("main").getByText("No suggestions for this provider.").waitFor();

  // Replace the first row while its picker is open, before any edit.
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
};

// The first choice can become visible before the runtime check finishes.
async function focusBeforeModelsArrive({ page, touch }) {
  const { btn, click, data, afterRender } = await asOwner(page, touch);
  const path = "/api/model-connections/1";
  const provider = "openai-codex";
  data[path] = { ...editableConnection(), allowed_routes: [], accounts: [{ provider, verified: false }] };
  data[path + "/runtime"].accounts = [{ provider, availability: "disconnected" }];
  const response = Promise.withResolvers();
  await page.route(path + (touch ? "/runtime" : "/models"), route =>
    response.promise.then(() => route.fallback()));
  const lookupCount = async () => (await page.requests()).filter(
    request => new URL(request.url()).pathname === path + "/models",
  ).length;
  await page.goto("/model-connections/1");
  if (!touch) await page.getByText("No credential found", { exact: true }).waitFor();
  await click(page.getByRole("button", { name: /Edit name, capacity/ }));
  await afterRender();
  assert.equal(await lookupCount(), 0);
  await click(btn("Add a model choice"));
  const loading = page.getByText("Loading model suggestions…");
  await loading.waitFor();
  if (touch) assert.equal(await lookupCount(), 0);
  const model = page.getByRole("combobox", { name: /^Model\b/ });
  if (touch) await model.tap();
  else await model.focus();
  assert(await model.evaluate(el => el === document.activeElement));
  return async () => {
    response.resolve();
    await loading.waitFor({ state: "hidden" });
    await afterRender();
    assert.equal(await lookupCount(), 1);
  };
}

exports.firstChoice = async function verifyFirstChoice({ page, touch }) {
  const deliver = await focusBeforeModelsArrive({ page, touch });
  const model = page.getByRole("combobox", { name: /^Model\b/ });
  // Leave the input at the lower edge while its suggestions are loading.
  await model.evaluate(el => el.scrollIntoView({ block: "end" }));
  await deliver();
  await page.getByRole("option", { name: /original/ }).waitFor();
  assert(await model.evaluate(el => {
    const rect = el.getBoundingClientRect();
    return el === document.activeElement && rect.top >= 0 && rect.bottom <= innerHeight + 1;
  }));
};

exports.typedChoice = async function verifyTypedChoice({ page, touch }) {
  const deliver = await focusBeforeModelsArrive({ page, touch });
  const model = page.getByRole("combobox", { name: /^Model\b/ });
  await model.fill("orig");
  await page.getByRole("option", { name: "Use “orig”", exact: true }).waitFor();
  await deliver();
  await page.keyboard.press("Enter");
  await page.getByRole("button", { name: "orig", exact: true }).waitFor();
};

exports.dismissedChoice = async function verifyDismissedChoice({ page, touch }) {
  const deliver = await focusBeforeModelsArrive({ page, touch });
  const model = page.getByRole("combobox", { name: /^Model\b/ });
  if (touch) await page.getByRole("heading", { name: "Allowed team choices" }).tap();
  else await page.keyboard.press("Escape");
  await deliver();
  assert.equal(await model.getAttribute("aria-expanded"), "false");
  if (touch) await model.tap();
  else await page.keyboard.press("ArrowDown");
  await page.getByRole("option", { name: /original/ }).waitFor();
};
