const assert = require("node:assert/strict");
const { asOwner, controlDeadlines } = require("./admin.browser.cjs");

const member = { user_id: "peer", email: "peer@example.test", role: "viewer", active: true };
const members = "/api/teams/1/members";
const selector = "**/api/teams?limit=100";

async function openMembers(page, touch, role) {
  const ui = await asOwner(page, touch);
  ui.owner.role = role;
  ui.data[members] = { items: [member], next_offset: null };
  await page.goto("/teams/1?team_id=1&tab=members");
  await ui.btn("Viewer").waitFor();
  return ui;
}

async function denyAndReturnToDirectory({ page, click, data, afterRender }, access) {
  data["/api/teams"] = { items: [], total: 0 };
  const refresh = page.waitForResponse(selector, { timeout: 4000 });
  access.resolve();
  await page.getByText("Team access is unavailable", { exact: true }).waitFor();
  assert.equal(await page.title(), "Review Agent · Team access is unavailable");
  await click(page.getByRole("link", { name: "Choose an available team" }));
  await (await refresh).finished();
  await page.getByText("No teams yet", { exact: true }).waitFor();
  await afterRender();
  assert.equal(new URL(page.url()).searchParams.has("team_id"), false);
}

// An access denial must take effect before the next periodic refresh.
exports.revocation = async function verifyMembershipRevocation({ page, touch }) {
  const ui = await openMembers(page, touch, "member");
  const { btn, click, selectLast } = ui;
  if (touch) {
    await click(btn("Remove member"));
  } else {
    await click(btn("Viewer"));
    await selectLast(page.getByRole("combobox", { name: /^Team role/ }), /^Maintainer/);
  }
  const access = Promise.withResolvers();
  await page.route("**/api/teams/1", route => access.promise.then(() =>
    route.fulfill({ status: 404, json: {} })));
  const target = touch ? members + "/peer/remove" : members;
  await page.route(url => url.pathname === target, route =>
    route.request().method() === (touch ? "POST" : "PUT")
      ? route.fulfill({ status: 404, json: {} })
      : route.fallback());
  await click(touch ? btn("Remove member").last() : btn("Save membership"));
  await page.getByText("Checking team access…").waitFor();
  assert.equal(await btn("Remove member").count(), 0);
  assert(!(await page.locator("body").innerText()).includes(member.email));
  await denyAndReturnToDirectory(ui, access);
};

// A viewer can still read the list. That response alone cannot authorize editing.
exports.demotion = async function verifyDemotion({ page, touch }) {
  await page.clock.install();
  const { btn, click, data, owner, selectLast, team } = await openMembers(page, touch, "member");
  await click(btn("Viewer"));
  await selectLast(page.getByRole("combobox", { name: /^Team role/ }), /^Maintainer/);
  const access = Promise.withResolvers();
  let unavailable = true;
  await page.route(/\/api\/(me|teams\/1)$/, async route => {
    await access.promise;
    return unavailable ? route.fulfill({ status: 503, json: {} }) : route.fallback();
  });
  await page.route(members, route => route.fulfill({ status: 403, json: {} }));
  const list = page.waitForResponse("**/api/teams/1/members?*");
  await click(btn("Save membership"));
  const refreshed = await list;
  assert.equal(refreshed.status(), 200);
  await refreshed.finished();
  const checking = page.getByText("Checking team access…");
  await checking.waitFor();
  await click(btn("Repositories"));
  await checking.waitFor({ state: "detached" });
  await click(btn("Members"));
  await checking.or(btn("Add or change a member")).waitFor();
  const controls = btn("Remove member").or(btn("Add or change a member")).or(btn("Viewer"));
  assert.equal(await controls.count(), 0);
  assert(await checking.isVisible());

  access.resolve();
  const retry = btn("Retry access check");
  await retry.waitFor();
  async function expectRetryOnly() {
    await retry.or(btn("Add or change a member")).waitFor();
    assert.equal(await controls.count(), 0);
    assert(await retry.isVisible());
  }

  // Back can restore the old team role while both access reads still fail.
  const other = { ...team, id: 2, name: "Other workspace" };
  data["/api/teams"] = { items: [team, other], total: 2 };
  data["/api/teams/2"] = other;
  data["/api/teams/2/repositories"] = { items: [], next_after_id: null };
  if (touch) await click(btn("Open navigation"));
  await click(page.getByRole("link", { name: "Teams", exact: true }));
  const link = page.getByRole("link", { name: other.name, exact: true });
  await click(link);
  await page.getByRole("heading", { name: other.name, level: 1 }).waitFor();
  await page.goBack();
  await link.waitFor();
  await page.goBack();
  await expectRetryOnly();

  // The team role stays cached even after five minutes on another tab.
  await click(btn("Repositories"));
  await retry.waitFor({ state: "detached" });
  await page.clock.fastForward(301_000);
  await click(btn("Members"));
  await expectRetryOnly();

  team.role = "viewer";
  owner.access_revision++;
  unavailable = false;
  await click(retry);
  await page.getByText(member.email, { exact: true }).waitFor();
  assert.equal(await controls.count(), 0);
};

// Let the selector load before the requested history scope is denied.
async function openHistory({ page, owner }, teamId) {
  owner.role = "member";
  const denial = Promise.withResolvers();
  await page.route("**/api/teams/" + teamId, route => denial.promise.then(() =>
    route.fulfill({ status: 404, json: {} })));
  const initial = page.waitForResponse(selector);
  await page.goto("/history?team_id=" + teamId);
  await (await initial).finished();
  return denial;
}

exports.deniedHistory = async function verifyDeniedHistory({ page, touch }) {
  const ui = await asOwner(page, touch);
  const denial = await openHistory(ui, 1);
  await denyAndReturnToDirectory(ui, denial);
};

exports.stalledSelector = async function verifySelectorRetry({ page, touch }) {
  const ui = await asOwner(page, touch);
  const { btn, click, data, team } = ui;
  const counts = { requests: 0, published_reviews: 0, reviewed_prs: 0, failed_requests: 0,
    median_publication_seconds: null, p95_publication_seconds: null, total_tokens: null };
  data["/api/overview"] = { window_start: "2026-09-01T00:00:00Z", window_end: "2026-09-02T00:00:00Z",
    window: counts, lifetime: counts, daily_publications: [], recent_failure_reasons: [] };
  await controlDeadlines(page);
  const denial = await openHistory(ui, 999);
  await page.route(selector, () => {}, { times: 1 });
  const stalled = page.waitForRequest(selector);
  denial.resolve();
  await stalled;
  // Later team reads have their own deadline. Keep the selector's timer.
  const expire = await page.evaluateHandle(() => window.expire[15_000]);
  await click(page.getByRole("link", { name: "Choose an available team" }));
  await click(page.getByRole("link", { name: team.name, exact: true }));
  await click(page.getByRole("link", { name: "Statistics", exact: true }));
  await page.waitForURL("/overview?team_id=1");
  await expire.evaluate(abort => abort());
  await btn("Retry").waitFor({ timeout: 4000 });
  await click(btn("Retry"));
  await page.getByRole("heading", { name: "Statistics", exact: true }).waitFor();
  await page.getByText("Why requests failed", { exact: true }).waitFor();
};

// A platform admin can still edit without a team role, but only after /me succeeds.
exports.adminAccess = async function verifyAdminAccess({ page, touch }) {
  const { btn, click, team, owner, selectLast } = await openMembers(page, touch, "admin");
  await click(btn("Add or change a member"));
  await page.getByRole("textbox", { name: /^Account email/ }).fill("unknown@example.test");
  await selectLast(page.getByRole("combobox", { name: /^Team role/ }), /^Maintainer/);
  const account = Promise.withResolvers();
  let offline = true;
  await page.route("/api/me", route => offline
    ? route.fulfill({ status: 503, json: {} })
    : account.promise.then(() => route.fallback()));
  await page.route(members, route => {
    team.role = touch ? null : "viewer";
    return route.fulfill({ status: 404, json: {} });
  });
  const detail = page.waitForResponse("/api/teams/1");
  await click(btn("Save membership"));
  await (await detail).finished();
  const retry = btn("Retry access check");
  await retry.waitFor({ timeout: 4000 });
  const controls = btn("Remove member").or(btn("Add or change a member"));
  assert.equal(await controls.count(), 0);
  offline = false;
  owner.access_revision++;
  const confirming = page.waitForRequest("/api/me");
  await click(retry);
  await confirming;
  await page.getByText("Checking team access…").waitFor();
  assert.equal(await controls.count(), 0);
  account.resolve();
  await btn("Remove member").waitFor();
};

// A missing account rejects the PUT without revoking access or discarding edits.
exports.missingTarget = async function verifyMissingTarget({ page, touch }) {
  if (touch) await controlDeadlines(page);
  const { btn, click, data, selectLast } = await openMembers(page, touch, "owner");
  await click(btn("Edit details"));
  const description = page.getByRole("textbox", { name: "Description", exact: true });
  await description.fill("Unsaved team description");
  await click(btn("Add or change a member"));
  const email = page.getByRole("textbox", { name: /^Account email/ });
  const role = page.getByRole("combobox", { name: /^Team role/ });
  const unknown = "unknown@example.test";
  const detail = "This resource is unavailable in your current scope";
  await email.fill(unknown);
  await selectLast(role, /^Maintainer/);

  // A concurrent departure makes a stale list visible if the refresh is skipped.
  data[members].items = [];
  const writes = [];
  // Isolate the account and list failures. Neither read is optional.
  let offline = true;
  if (!touch) await page.route("/api/me", route =>
    offline ? route.fulfill({ status: 503, json: {} }) : route.fallback());
  await page.route(url => url.pathname === members, route => {
    const request = route.request();
    if (request.method() !== "PUT") return touch && offline ? route.abort() : route.fallback();
    const update = request.postDataJSON();
    writes.push([update.email, update.role]);
    if (update.email === unknown) return route.fulfill({ status: 404, json: { detail } });
    const saved = { ...member, role: update.role };
    data[members].items = [saved];
    return route.fulfill({ json: saved });
  });
  const save = btn("Save membership");
  if (touch) {
    // Let the account and team finish. Only the list should time out.
    const list = "**/api/teams/1/members?*";
    await page.route(list, () => {}, { times: 1 });
    await Promise.all([
      page.waitForRequest(list),
      page.waitForResponse("/api/me").then(response => response.finished()),
      page.waitForResponse("/api/teams/1").then(response => response.finished()),
      click(save),
    ]);
    await page.getByText("Checking team access…").waitFor();
    await page.evaluate(() => window.expire[15_000]());
  } else {
    await click(save);
  }
  await btn("Retry access check").waitFor({ timeout: 4000 });
  assert.equal(await btn("Remove member").or(btn("Add or change a member")).count(), 0);
  offline = false;
  await click(btn("Retry access check"));
  await page.getByText("No members yet", { exact: true }).waitFor({ timeout: 4000 });
  await page.getByRole("alert").filter({ hasText: detail }).waitFor();
  assert.equal(await email.inputValue(), unknown);
  assert.match(await role.innerText(), /Maintainer/);
  assert.equal(await description.inputValue(), "Unsaved team description");
  assert.equal(writes.length, 1);
  await email.fill(member.email);
  await selectLast(role, /^Maintainer/);
  await click(btn("Save membership"));
  await page.getByText("Membership saved.").waitFor();
  assert.deepEqual(writes, [[unknown, "maintainer"], [member.email, "maintainer"]]);
  assert.equal(await page.getByRole("alert").count(), 0);
};

exports.pendingWrites = async function verifyPendingWrites({ page, touch }) {
  if (!touch) await controlDeadlines(page);
  const { btn, click, selectLast, afterRender } = await openMembers(page, touch, "owner");
  await click(btn("Viewer"));
  await selectLast(page.getByRole("combobox", { name: /^Team role/ }), /^Maintainer/);
  await click(btn("Remove member"));
  const save = btn("Save membership");
  const confirm = btn("Remove member").nth(1);
  assert(await save.isEnabled() && await confirm.isEnabled());

  const held = Promise.withResolvers();
  const target = touch ? members + "/peer/remove" : members;
  let attempts = 0;
  await page.route(target, async route => {
    attempts++;
    await held.promise;
    await route.fulfill({ status: 503, json: {} });
  });
  const sending = page.waitForRequest(target);
  await click(touch ? confirm : save);
  assert.equal((await sending).method(), touch ? "POST" : "PUT");
  await afterRender();
  assert(await (touch ? save : confirm).isDisabled());
  if (touch) {
    held.resolve();
    await page.getByText("Could not confirm the action.").waitFor();
  } else {
    await page.evaluate(() => window.expire[30_000]());
    await page.getByText("Could not confirm the membership change").waitFor();
    assert.match(await page.getByRole("combobox", { name: /^Team role/ }).innerText(), /Maintainer/);
    held.resolve();
  }
  assert(await save.isEnabled());
  assert.equal(attempts, 1);
};

exports.afterRemoval = async function verifyAfterRemoval({ page, touch }) {
  const { btn, click, data, selectLast, team, afterRender } = await asOwner(page, touch);
  data[members] = { items: [member], next_offset: 50 };
  await page.goto("/teams/1?team_id=1&tab=members");
  await click(btn("Add or change a member"));
  await page.getByRole("textbox", { name: /^Account email/ }).fill("draft@example.test");
  await selectLast(page.getByRole("combobox", { name: /^Team role/ }), /^Maintainer/);
  const save = btn("Save membership"), next = btn("Next");
  assert(await save.isEnabled() && await next.isEnabled());
  await click(btn("Remove member"));

  const replacement = { ...member, user_id: "other", email: "other@example.test" };
  await page.route(members + "/peer/remove", route => {
    data[members].items = [replacement];
    team.description = "Updated description";
    return route.fulfill({ status: 204 });
  });
  // Each layout holds one required read. Statistics stay pending throughout.
  const held = Promise.withResolvers();
  await page.route(touch ? "/api/teams/1" : members + "?offset=0",
    route => held.promise.then(() => route.fallback()));
  await page.route("**/api/overview?*", () => {});
  const overview = page.waitForRequest("**/api/overview?*");
  await click(btn("Remove member").last());
  await overview;
  await page.getByText(touch ? replacement.email : team.description, { exact: true }).waitFor();
  await afterRender();
  assert(await save.isDisabled() && await next.isDisabled());
  held.resolve();
  await page.getByText(touch ? team.description : replacement.email, { exact: true }).waitFor();
  await page.getByRole("button", { name: "Next", exact: true, disabled: false }).waitFor({ timeout: 3000 });
  assert(await save.isEnabled());
};
