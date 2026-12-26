const assert = require("node:assert/strict");
const { asOwner, setTeamModels } = require("./admin.browser.cjs");

module.exports = async function verifyTeamPolicy({ page, touch }) {
  const { btn, click, selectLast, afterRender, owner, session, team, data } = await asOwner(page, touch);
  await page.clock.install();
  const member = { user_id: "member", email: "member@example.test", role: "viewer", active: true };
  const members = [member];
  const otherMember = id => ({ ...member, user_id: id, email: id + "@example.test", role: "maintainer" });
  let earlier = otherMember("first");
  let loseRemovalResponse = false;
  const { choice, dedicated, policy } = setTeamModels(data);
  const puts = [];
  const policyResponse = Promise.withResolvers();
  const writes = [];
  await page.route("/api/**", route => {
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
    return route.fallback();
  });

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
  if (!touch) {
    await btn("Viewer").focus();
    await page.keyboard.press("Tab");
    assert(await btn("Remove member").evaluate(el => el === document.activeElement));
    const desktop = page.viewportSize();
    await page.keyboard.press("Enter");
    const row = page.getByRole("row").filter({ hasText: member.email });
    const cancel = row.getByRole("button", { name: "Cancel", exact: true });
    await cancel.focus();
    for (const viewport of [{ width: 390, height: 844 }, desktop]) {
      await page.setViewportSize(viewport);
      await afterRender();
      assert(await cancel.evaluate(el => el === document.activeElement));
    }
    await page.keyboard.press("Enter");
    assert(await btn("Remove member").evaluate(el => el === document.activeElement));
    await page.clock.pauseAt(new Date(await page.evaluate(() => Date.now() + 1000)));
  }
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
  await page.getByText("No identity recorded", { exact: true }).waitFor();
  await click(editPolicy);
  if (touch) await limit.tap();
  else await limit.focus();
  await limit.fill("6");
  await limit.press("Tab");
  // The first shared review records an identity without bumping either revision.
  // Policy and list polls can see that change in either order.
  const shared = data["/api/model-connections"].items[0];
  policy.connection = { ...shared };
  const verifiedSource = touch ? policy.connection : shared;
  verifiedSource.accounts = [{ ...shared.accounts[0], verified: true }];
  await page.clock.fastForward(10_001);
  await page.getByText("Identity recorded", { exact: true }).waitFor();
  await page.getByText("Recorded account for OpenAI Codex · Identity recorded", { exact: true }).waitFor();
  assert.equal(await limit.inputValue(), "6");
  assert(await save.isEnabled());
  await selectLast(selected, /Dedicated/);
  const preview = page.getByText("Recorded account for OpenAI Codex · Build reviews", { exact: true });
  await preview.waitFor();
  const model = page.getByRole("combobox", { name: "Model", exact: true });
  await click(model);
  const alternate = page.getByRole("option", { name: /Anthropic · alternate/ });
  await alternate.waitFor();
  if (touch) await alternate.tap();
  else {
    await page.keyboard.press("Home");
    await page.keyboard.press("ArrowDown");
    await page.keyboard.press("Enter");
  }
  await page.getByText("Recorded account for Anthropic · Identity recorded", { exact: true }).waitFor();
  await selectLast(model, /example/);
  await preview.waitFor();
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
  await page.getByText("2 parallel jobs for this team", { exact: true }).waitFor();
  await page.getByText("Build reviews", { exact: true }).waitFor();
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
