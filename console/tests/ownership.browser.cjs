const assert = require("node:assert/strict");
const path = require("node:path");

module.exports = async function verifyOwnership(browser, dist, width) {
  const touch = width < 768;
  const page = await browser.newPage({
    baseURL: "http://console.test", viewport: { width, height: 850 },
    isMobile: touch, hasTouch: touch, reducedMotion: "reduce",
  });
  page.setDefaultTimeout(10000);
  const team = { id: 7, name: "Cached team", member_count: 2, repository_count: 1, pending_requests: 0 };
  const mode = { effective_mode: "manual", configured_mode: "manual", deployment_enabled: true };
  const endpoint = "/api/repository-ownership/41";
  const writes = [], release = Promise.withResolvers();
  const transfer = "/api/repository-ownership/42", timeout = Promise.withResolvers();
  const previews = [], conflict = Promise.withResolvers();
  const teamRead = Promise.withResolvers(), filtered = Promise.withResolvers();
  let revision = 1, moved = false, owner = null, holdTeam = false, repository = "org/api";
  await page.addInitScript(() => {
    const timeout = AbortSignal.timeout.bind(AbortSignal);
    AbortSignal.timeout = ms => {
      if (ms !== 30_000) return timeout(ms);
      const controller = new AbortController();
      window.expireMove = () => controller.abort(new DOMException("Deadline", "TimeoutError"));
      return controller.signal;
    };
  });
  await page.route("**/*", async route => {
    const req = route.request(), { origin, pathname, searchParams } = new URL(req.url());
    if (origin !== "http://console.test") return route.abort();
    if (pathname.startsWith("/assets/")) return route.fulfill({ path: path.join(dist, pathname) });
    if (!pathname.startsWith("/api/")) return route.fulfill({ path: path.join(dist, "index.html") });
    if (pathname === "/api/me") return route.fulfill({ json: {
      id: "operator", email: "admin@example.test", role: "admin", active: true, access_revision: revision,
    } });
    if (pathname === "/api/teams") {
      const search = searchParams.get("search");
      const items = search === "other" ? [] : search === "Sales" ? [{ ...team, id: 8, name: "Sales" }] : [team];
      return route.fulfill({ json: { items, total: items.length } });
    }
    if (pathname === "/api/teams/1") {
      if (holdTeam) await teamRead.promise;
      return route.fulfill({ json: {
        id: 1, name: "Source", role: "maintainer", revision: 1, repository_count: moved ? 0 : 1,
      } });
    }
    if (pathname === "/api/teams/1/repositories") return route.fulfill({ json: {
      items: moved ? [] : [{ repository_id: 42, repository: "org/service", enabled: true }], next_after_id: null,
    } });
    if (pathname === transfer + "/preview") {
      previews.push([searchParams.get("team_id"), searchParams.get("destination_team_id")]);
      return route.fulfill({ json: {
        repository_id: 42, repository: moved ? "org/renamed" : "org/service",
        destination_team_id: 7, destination_team_name: "Payments", previous_team_id: !moved ? 1 : touch ? null : 7,
        before: mode, after: mode, revision: moved ? "after" : "before",
      } });
    }
    if (pathname === transfer && req.method() === "PUT") {
      writes.push(req.postDataJSON());
      return timeout.promise.then(() => touch
        ? route.fulfill({ status: 409, json: { detail: "Owner changed." } })
        : route.abort("timedout"));
    }
    if (pathname === endpoint + "/preview") return route.fulfill({ json: {
      repository_id: 41, repository, previous_team_id: owner, destination_team_id: Number(searchParams.get("destination_team_id")),
      destination_team_name: writes.length ? "Billing" : "Payments",
      before: { ...mode, source: "unassigned" }, after: { ...mode, source: "team" }, revision: writes.length ? "v2" : "v1",
    } });
    if (pathname === endpoint && req.method() === "PUT") {
      writes.push(req.postDataJSON());
      if (holdTeam) return filtered.promise.then(() => route.fulfill({ status: 204 }));
      if (moved) return conflict.promise.then(() => route.fulfill({ status: 409, json: { detail: "Owner changed." } }));
      if (writes.length === 1) return route.fulfill({ status: 409, json: { detail: "Preview changed." } });
      return release.promise.then(() => route.fulfill({ status: 204 }));
    }
    return route.fulfill({ json: {} });
  });
  const button = name => page.getByRole("button", { name, exact: true });
  const press = target => touch ? target.tap() : target.press("Enter");
  const assign = button("Assign to this team");
  const form = page.locator("form").filter({ has: assign });
  const submit = assign.and(page.locator("form button"));
  const payload = revision => ({ team_id: 7, expected_team_id: null, expected_documentation_revision: revision,
    reason: "Assign to this team" });
  await page.goto("/teams?assign_repository=41&repository_name=stale/old");
  await press(assign);
  await form.getByText("Move org/api and its history to Payments.", { exact: true }).waitFor();
  assert.equal(await page.getByText(/stale\/old/).count(), 0);
  await press(submit);
  const refresh = button("Refresh assignment preview");
  await refresh.waitFor();
  assert(await submit.isDisabled());
  repository = "org/billing";
  await press(refresh);
  await form.getByText("Move org/billing and its history to Billing.", { exact: true }).waitFor();
  await refresh.waitFor({ state: "hidden" });
  assert.deepEqual(writes, [payload("v1")]);

  // The pending assignment outlives its row when the team search changes.
  const sent = page.waitForRequest(r => r.method() === "PUT" && new URL(r.url()).pathname === endpoint);
  await press(submit);
  await sent;
  const close = page.getByRole("button", { name: "Close assignment", exact: true, disabled: true });
  await close.waitFor();
  await page.getByRole("main").getByLabel("Find a team").fill("Sales");
  await page.getByText("Sales", { exact: true }).first().waitFor();
  assert(await assign.last().isDisabled());
  owner = 7;
  if (touch) {
    await press(button("Hide preview"));
    await close.waitFor();
    release.resolve();
  } else {
    // Committed server-side, but no HTTP response while the form stays mounted.
    await page.evaluate(() => window.expireMove());
    await form.getByText("Could not confirm the assignment").waitFor();
    assert(await submit.isDisabled());
    await press(refresh);
    release.resolve();
  }
  await page.getByText("org/billing now belongs to Billing", { exact: true }).waitFor();
  assert.deepEqual([...new URL(page.url()).searchParams], [["search", "Sales"]]);
  assert.deepEqual(writes, [payload("v1"), payload("v2")]);

  // A move can change the admin's own access revision while the PUT is outstanding.
  owner = null;
  await page.clock.install();
  await page.goto("/teams/1?team_id=1");
  await press(button("Move to another team"));
  await page.getByRole("textbox", { name: "Find destination team" }).fill("Ca");
  await press(page.getByRole("combobox", { name: "Destination" }));
  const option = page.getByRole("option", { name: team.name, exact: true });
  await option.waitFor();
  if (touch) await option.tap();
  else { await page.keyboard.press("End"); await page.keyboard.press("Enter"); }
  await press(button("Preview move"));
  await page.getByText(/Move org\/service and its history to Payments/).waitFor();
  const started = page.waitForRequest(r => r.method() === "PUT");
  await press(button("Confirm move"));
  await started;
  assert(await page.getByRole("textbox", { name: "Find destination team" }).isDisabled());
  assert(await page.getByRole("combobox", { name: "Destination" }).isDisabled());
  if (touch) {
    // A non-member admin can lose the source owner without a scope change.
    moved = true;
    timeout.resolve();
    await press(refresh);
    await page.getByText("org/renamed is unassigned.", { exact: true }).waitFor();
    assert(await button("Confirm move").isDisabled());
    const recovery = page.getByRole("link", { name: "Assign to a team", exact: true });
    const target = new URL(await recovery.getAttribute("href"), page.url());
    assert.equal(target.pathname, "/teams");
    assert.equal(target.searchParams.get("assign_repository"), "42");
  } else {
    revision = 2;
    await page.clock.fastForward(10_001);
    await page.getByText(/Moving org\/service/).waitFor({ state: "hidden" });
    await button("Move to another team").waitFor();
    assert(await button("Move to another team").isDisabled());
    moved = true;
    timeout.resolve();
    await page.getByText("No repositories assigned", { exact: true }).waitFor();
    await page.getByText("org/renamed now belongs to Payments", { exact: true }).waitFor();
  }
  assert.deepEqual(previews, [[null, "7"], [null, "7"]]);
  assert.deepEqual(writes.slice(2), [{ ...payload("before"), expected_team_id: 1, reason: "Confirm move" }]);
  // A destination team member can also see a new revision before a late
  // conflict. Check the actual owner without losing the list filters.
  await page.goto("/teams?assign_repository=41&search=Billing&days=14");
  await press(assign);
  await form.getByText("Move org/billing and its history to Billing.", { exact: true }).waitFor();
  const attempted = page.waitForRequest(r => r.method() === "PUT");
  await press(submit);
  await attempted;
  await page.getByRole("main").getByRole("combobox", { name: "Find a team", exact: true }).fill("other");
  await page.clock.fastForward(300);
  await page.getByText("No matching teams", { exact: true }).waitFor();
  revision = 3;
  repository = "org/current";
  await page.clock.fastForward(10_001);
  await form.waitFor({ state: "hidden" });
  owner = 8;
  conflict.resolve();
  await page.getByText("org/current is assigned to team #8.", { exact: true }).waitFor();
  assert(new URL(page.url()).searchParams.has("assign_repository"));
  owner = 7;
  await press(refresh);
  await page.getByText("org/current now belongs to Billing", { exact: true }).waitFor();
  await page.waitForURL(url => !url.searchParams.has("assign_repository"));
  assert.equal(new URL(page.url()).search, "?search=other&days=14");
  await page.goBack();
  assert.equal(new URL(page.url()).pathname, "/teams/1");
  assert.deepEqual(writes.slice(3), [payload("v2")]);

  // The selected team's role can arrive before a 204, or still be unknown
  // after a committed PUT times out and the admin's access revision changes.
  owner = null;
  holdTeam = !touch;
  await page.goto("/teams?assign_repository=41&team_id=1");
  await press(assign);
  await form.getByText(/Move org\/current/).waitFor();
  holdTeam = true;
  const sending = page.waitForRequest(r => r.method() === "PUT");
  await press(submit);
  await sending;
  if (touch) {
    const reading = page.waitForRequest(r => new URL(r.url()).pathname === "/api/teams/1");
    revision++;
    await page.clock.fastForward(10_001);
    await reading;
  } else teamRead.resolve();
  await form.waitFor({ state: "hidden" });
  owner = 7;
  repository = "org/verified";
  if (touch) await page.evaluate(() => window.expireMove());
  else filtered.resolve();
  await page.getByText("org/verified now belongs to Billing", { exact: true }).waitFor();
  await page.waitForURL(url => !url.searchParams.has("assign_repository"));
  assert.equal(new URL(page.url()).search, "?team_id=1");
  assert.deepEqual(writes.slice(4), [payload("v2")]);
  teamRead.resolve();
  filtered.resolve();
  await page.close();
};
