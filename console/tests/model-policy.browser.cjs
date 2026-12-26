const assert = require("node:assert/strict");
const { asOwner, controlDeadlines, editableConnection, setTeamModels } = require("./admin.browser.cjs");

const { properties } = require("../openapi.json").components.schemas.DeploymentSettings;
const defaults = Object.fromEntries(Object.entries(properties).map(([k, v]) => [k, v.default]));

module.exports = async function verifyModelPolicy({ page, touch }) {
  const { btn, click, selectLast, afterRender, owner, session, team, data } = await asOwner(page, touch);
  await controlDeadlines(page);
  const member = { user_id: "member", email: "member@example.test", role: "viewer", active: true };
  const members = [member];
  const otherMember = id => ({ ...member, user_id: id, email: id + "@example.test", role: "maintainer" });
  let earlier = otherMember("first");
  let loseRemovalResponse = false;
  const { choice, dedicated, policy } = setTeamModels(data);
  const puts = [];
  const policyResponse = Promise.withResolvers();
  let releaseSave;
  const reasons = [];
  let refreshSettings = Promise.withResolvers();
  const settingsPage = {
    settings: { ...defaults, model_provider: "openai-codex", model: "original" },
    revision: 1, defaults_revision: "a".repeat(64), startup_loads: [], history: [],
  };
  const connection = editableConnection();
  data["/api/model-connections/1"] = connection;
  data["/api/settings"] = settingsPage;
  const writes = [];
  await page.route("/api/**", async route => {
    const req = route.request();
    const url = new URL(req.url());
    const api = url.pathname;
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
        Object.assign(dedicated, { revision: 8, max_concurrency: 2,
          allowed_routes: [{ ...choice, reasoning_efforts: ["low"] }] });
        return route.fulfill({ status: 409, json: { detail: "Connection changed" } });
      }
      Object.assign(policy, { revision: 6, connection: dedicated, connection_id: 2, max_concurrency: 6,
        provider: choice.provider, model: choice.model, reasoning_effort: "low", effective_reasoning_effort: "low" });
      return policyResponse.promise.then(() => route.fulfill({ json: policy }));
    }
    if (api === "/api/teams/1/members") {
      const json = url.searchParams.get("offset") === "50"
        ? { items: members, next_offset: null }
        : { items: [earlier ?? members[0] ?? otherMember("next")], next_offset: 50 };
      return route.fulfill({ json });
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
    return route.fallback();
  });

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
    if (url !== "/settings") await click(editor);
    await click(btn("Sign out"));
    const guard = page.getByRole("dialog", { name: /^Discard/ });
    await guard.or(btn("Sign in")).first().waitFor();
    assert.equal(session.logouts, 0);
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
  assert.equal(session.logouts, 0);
  assert(await dialog.isVisible());
  await click(btn("Keep editing"));
  await dialog.waitFor({ state: "hidden" });
  assert.equal(session.logouts, 0);
  assert.equal(await limit.inputValue(), "9");
  await click(btn("Sign out"));
  await click(dialog.getByRole("button", { name: "Sign out", exact: true }));
  await btn("Sign in").waitFor();
  assert.equal(session.logouts, 1);
  assert.equal(puts.length, 2);

  owner.access_revision = 1;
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
};
