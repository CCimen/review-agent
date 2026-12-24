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
  const firstPreview = Promise.withResolvers();
  const rename = Promise.withResolvers();
  const teamRead = Promise.withResolvers(), filtered = Promise.withResolvers(), sourceRead = Promise.withResolvers();
  let stallPreview = false, dropRemoval = false, dropAssignment = false, renamed = false;
  let rejectedRetry;
  let nextOwner = touch ? null : 7;
  let revision = 1, moved = false, owner = null, holdTeam = false, repository;
  await page.addInitScript(() => {
    const timeout = AbortSignal.timeout.bind(AbortSignal);
    AbortSignal.timeout = ms => {
      if (ms !== 30_000 && ms !== 15_000) return timeout(ms);
      const controller = new AbortController();
      const expire = () => controller.abort(new DOMException("Deadline", "TimeoutError"));
      if (ms === 30_000) window.expireMove = expire;
      else window.expireRead = expire;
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
      if (revision === 2) await sourceRead.promise;
      if (holdTeam) await teamRead.promise;
      return route.fulfill({ json: {
        id: 1, name: "Source", role: dropRemoval ? null : "maintainer", revision: 1,
        repository_count: moved ? 0 : owner === 1 ? 2 : 1,
      } });
    }
    if (pathname === "/api/teams/1/members") {
      return route.fulfill({ json: { items: [], next_offset: null } });
    }
    if (pathname === "/api/teams/1/repositories") {
      const items = moved ? [] : [{
        repository_id: 42, repository: "org/service", enabled: true, access: "available", profile: "service-review",
      }];
      if (owner === 1) items.push({ repository_id: 41, repository: "org/listed", enabled: true });
      return route.fulfill({ json: { items, next_after_id: null } });
    }
    if (pathname === "/api/teams/1/repositories/42/remove" && req.method() === "POST") {
      moved = true;
      nextOwner = null;
      return dropRemoval ? route.abort("failed") : route.fulfill({ status: 204 });
    }
    if (pathname === transfer + "/preview") {
      previews.push([searchParams.get("team_id"), searchParams.get("destination_team_id")]);
      const json = {
        repository_id: 42, repository: moved ? "org/renamed" : "org/service",
        destination_team_id: 7, destination_team_name: renamed ? "Billing" : "Payments",
        previous_team_id: moved ? nextOwner : 1,
        before: mode, after: mode, revision: moved || renamed ? "after" : "before",
      };
      if (touch && !moved) await firstPreview.promise;
      return route.fulfill({ json });
    }
    if (pathname === transfer && req.method() === "PUT") {
      writes.push(req.postDataJSON());
      if (owner === 1) {
        if (touch) await rename.promise;
        renamed = true;
        return route.fulfill({ status: 409, json: { detail: "Destination changed." } });
      }
      return timeout.promise.then(() => touch
        ? route.fulfill({ status: 409, json: { detail: "Owner changed." } })
        : route.abort("timedout"));
    }
    if (pathname === endpoint + "/preview" && stallPreview) return;
    if (pathname === endpoint + "/preview") return route.fulfill({ json: {
      repository_id: 41, repository, previous_team_id: owner, destination_team_id: Number(searchParams.get("destination_team_id")),
      destination_team_name: writes.length ? "Billing" : "Payments",
      before: { ...mode, source: owner === null ? "unassigned" : "team" },
      after: { ...mode, source: "team" }, revision: writes.length ? "v2" : "v1",
    } });
    if (pathname === endpoint && req.method() === "PUT") {
      writes.push(req.postDataJSON());
      if (rejectedRetry) return route.fulfill(rejectedRetry);
      if (dropAssignment) return;
      if (owner === 1) {
        owner = 7;
        return route.fulfill({ status: 204 });
      }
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
  // An older API can return matching IDs and a revision without a repository name.
  await form.getByText(/Cannot verify the repository or destination team/).waitFor();
  assert(await submit.isDisabled());
  assert.equal(writes.length, 0);
  await press(button("Hide preview"));
  repository = "org/api";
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
  if (touch) {
    owner = 7;
    await press(button("Hide preview"));
    await close.waitFor();
    release.resolve();
  } else {
    // The PUT may still be queued when the first ownership check completes.
    await page.evaluate(() => window.expireMove());
    await form.getByText("Could not confirm the assignment").waitFor();
    assert(await submit.isDisabled());
    await press(refresh);
    await form.getByText(/The earlier request may still complete/).waitFor();
    assert(await submit.isEnabled());
    assert.equal(writes.length, 2);
    // Switching to Sales cannot settle the queued assignment to Billing.
    await press(assign.last());
    await page.getByText("org/billing is unassigned.", { exact: true }).waitFor();
    await page.getByText("The earlier move to Billing may still complete.").waitFor();
    assert.equal(await submit.count(), 0);
    owner = 7;
    release.resolve();
    await press(refresh);
  }
  await page.getByText("org/billing now belongs to Billing", { exact: true }).waitFor();
  assert.deepEqual([...new URL(page.url()).searchParams], [["search", "Sales"]]);
  assert.deepEqual(writes, [payload("v1"), payload("v2")]);

  // A move can change the admin's own access revision while the PUT is outstanding.
  owner = null;
  await page.clock.install();
  const confirm = button("Confirm move");
  async function openMove(samePage = false) {
    if (!samePage) await page.goto("/teams/1?team_id=1");
    await press(button("Move to team").first());
    await page.getByRole("textbox", { name: "Find destination team" }).fill("Ca");
    await press(page.getByRole("combobox", { name: "Destination" }));
    const option = page.getByRole("option", { name: team.name, exact: true });
    await option.waitFor();
    if (touch) await option.tap();
    else { await page.keyboard.press("End"); await page.keyboard.press("Enter"); }
    await press(button("Preview move"));
  }
  async function removeRepository() {
    const remove = button("Remove repository");
    if (!touch) {
      // Reflow must preserve the keyboard target and the open confirmation.
      const link = page.getByRole("link", { name: "Documentation settings", exact: true });
      await link.focus();
      await page.setViewportSize({ width: 390, height: 850 });
      await page.getByRole("columnheader", { name: "Profile" }).waitFor({ state: "hidden" });
      assert(await link.evaluate(el => el === document.activeElement));
    }
    const metadata = page.getByRole("row").filter({ hasText: "org/service" }).locator("dl");
    await metadata.waitFor();
    assert.deepEqual(await metadata.locator("dt, dd").allInnerTexts(), [
      "Review Agent", "Enabled", "GitHub access", "available", "Profile", "service-review",
    ]);
    assert(await metadata.evaluate(el => [...el.querySelectorAll("dd")].every(value => {
      const { left, right } = value.getBoundingClientRect();
      return left >= 0 && right <= innerWidth && value.scrollWidth <= value.clientWidth;
    })));
    await press(remove);
    if (!touch) {
      await page.setViewportSize({ width, height: 850 });
      await page.getByRole("columnheader", { name: "Profile" }).waitFor();
      await press(button("Cancel"));
      assert(await remove.evaluate(el => el === document.activeElement));
      await press(remove);
    }
    const lost = dropRemoval && page.waitForEvent("requestfailed", r => r.method() === "POST");
    await press(remove.and(page.locator("form button")));
    if (lost) await lost;
    await page.getByText("No repositories assigned", { exact: true }).waitFor();
    // Release the pre-removal snapshot only after the row has disappeared.
    firstPreview.resolve();
    await page.getByText("org/renamed is unassigned.", { exact: true }).waitFor();
    assert(await confirm.isDisabled());
  }
  const readingPreview = page.waitForRequest(r => new URL(r.url()).pathname === transfer + "/preview");
  await openMove();
  await readingPreview;
  if (touch) {
    await removeRepository();
    assert.equal(writes.length, 2);
    assert.deepEqual(previews.splice(0), [[null, "7"], [null, "7"]]);
    moved = false;
    await openMove();
  }
  await page.getByText(/Move org\/service and its history to Payments/).waitFor();
  const started = page.waitForRequest(r => r.method() === "PUT");
  await press(confirm);
  await started;
  assert(await page.getByRole("textbox", { name: "Find destination team" }).isDisabled());
  assert(await page.getByRole("combobox", { name: "Destination" }).isDisabled());
  if (touch) {
    // A non-member admin can lose the source owner without a scope change.
    moved = true;
    timeout.resolve();
    await press(refresh);
    await page.getByText("org/renamed is unassigned.", { exact: true }).waitFor();
    assert(await confirm.isDisabled());
    const recovery = page.getByRole("link", { name: "Assign to a team", exact: true });
    const target = new URL(await recovery.getAttribute("href"), page.url());
    assert.equal(target.pathname, "/teams");
    assert.equal(target.searchParams.get("assign_repository"), "42");
  } else {
    revision = 2;
    await page.clock.fastForward(10_001);
    await page.getByText(/Moving org\/service/).waitFor({ state: "hidden" });
    await page.getByText("Saving assignment for repository #42…").waitFor();
    moved = true;
    await page.evaluate(() => window.expireMove());
    await page.getByText("org/renamed now belongs to Payments", { exact: true }).waitFor();
    sourceRead.resolve();
    timeout.resolve();
    await page.getByText("No repositories assigned", { exact: true }).waitFor();
    await page.getByText("org/renamed now belongs to Payments", { exact: true }).waitFor();
  }
  assert.deepEqual(previews, Array(touch ? 2 : 3).fill([null, "7"]));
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
  const request = await sending;
  assert.equal(new URL(request.url()).searchParams.get("team_id"), null);
  if (touch) {
    const reading = page.waitForRequest(r => new URL(r.url()).pathname === "/api/teams/1");
    revision++;
    await page.clock.fastForward(10_001);
    await reading;
  } else teamRead.resolve();
  await form.waitFor({ state: "hidden" });
  owner = 7;
  repository = "org/verified";
  if (touch) {
    // The ownership read itself can stall after a lost write response.
    stallPreview = true;
    const reading = page.waitForRequest(r => new URL(r.url()).pathname === endpoint + "/preview");
    await page.evaluate(() => window.expireMove());
    await reading;
    await page.evaluate(() => window.expireRead());
    await refresh.waitFor();
    stallPreview = false;
    await press(refresh);
  } else filtered.resolve();
  await page.getByText("org/verified now belongs to Billing", { exact: true }).waitFor();
  await page.waitForURL(url => !url.searchParams.has("assign_repository"));
  assert.equal(new URL(page.url()).search, "?team_id=1");
  assert.deepEqual(writes.slice(4), [payload("v2")]);
  teamRead.resolve();
  filtered.resolve();

  // Resolve a rename conflict for #42, then move #41 without leaving the page.
  moved = false;
  owner = 1;
  if (touch) await page.goto("/teams/1?team_id=1&tab=");
  await openMove(touch);
  await page.getByText(/Move org\/service and its history to Payments/).waitFor();
  const rejected = page.waitForResponse(r => r.request().method() === "PUT" && r.status() === 409);
  await press(confirm);
  if (touch) {
    // A blank tab is still the repositories view after Back.
    await press(button("Members"));
    await page.getByRole("heading", { name: "Members", exact: true }).waitFor();
    rename.resolve();
    await rejected;
    await page.goBack();
    await page.getByText("org/service is assigned to team #1.", { exact: true }).waitFor();
    assert.equal(await button("Repositories").getAttribute("aria-current"), "true");
    await press(button("Dismiss Could not confirm the assignment for repository #42"));
    await openMove(true);
  } else {
    await rejected;
    await press(refresh);
  }
  await page.getByText(/Move org\/service and its history to Billing/).waitFor();
  await refresh.waitFor({ state: "hidden" });
  const secondRow = page.getByRole("link", { name: "org/listed" });
  await secondRow.waitFor();
  await openMove(true);
  await page.getByText(/Move org\/verified and its history to Billing/).waitFor();
  await press(confirm);
  // The 204 arrives before any scope change. Use the confirmed names, not the list labels.
  await page.getByText("org/verified now belongs to Billing", { exact: true }).waitFor();
  await confirm.waitFor({ state: "hidden" });
  await secondRow.waitFor({ state: "hidden" });
  assert.deepEqual(writes.slice(5), ["before", "v2"].map(version => ({
    ...payload(version), expected_team_id: 1, reason: "Confirm move",
  })));
  previews.length = 0;
  repository = "org/updated";
  revision++;
  await page.clock.fastForward(10_001);
  await page.getByText("org/updated now belongs to Billing", { exact: true }).waitFor();
  assert.deepEqual(previews, []); // Only #41 needs a recheck, never the resolved #42.
  assert.equal(await page.getByText(/Could not confirm the assignment/).count(), 0);

  // Losing the removal reply must invalidate an already visible confirmation.
  renamed = false;
  dropRemoval = true;
  await openMove();
  await page.getByText(/Move org\/service and its history to Payments/).waitFor();
  assert(await confirm.isEnabled());
  await removeRepository();
  assert.equal(writes.length, 7);

  // Another admin moves the only repository without changing our access.
  moved = false;
  previews.length = 0;
  await openMove();
  await page.getByText(/Move org\/service and its history to Payments/).waitFor();
  assert(await confirm.isEnabled());
  nextOwner = 8;
  moved = true;
  await page.clock.fastForward(10_001);
  await page.getByText("No repositories assigned", { exact: true }).waitFor();
  await page.getByText("org/renamed is assigned to team #8.", { exact: true }).waitFor();
  assert(await confirm.isDisabled());
  await page.clock.fastForward(10_001);
  assert.deepEqual(previews, [[null, "7"], [null, "7"]]);
  assert.equal(writes.length, 7);

  // A rejected retry cannot settle the original assignment.
  owner = null;
  dropAssignment = true;
  await page.route("**/api/teams?search=&after_id=0", route => route.fulfill({ json: {
    items: [{ ...team, name: "Billing", repository_count: owner === 7 ? 1 : 0 },
      { ...team, id: 8, name: "Sales", repository_count: 0 }], total: 2,
  } }));
  await page.goto("/teams?assign_repository=41");
  const empty = page.getByText("No team owns a repository yet");
  await empty.waitFor();
  await press(assign.first());
  await form.getByText(/Move org\/updated and its history to Billing/).waitFor();
  const pending = page.waitForRequest(r => r.method() === "PUT");
  await press(submit);
  await pending;
  await page.evaluate(() => window.expireMove());
  await press(refresh);
  await form.getByText(/The earlier request may still complete/).waitFor();
  rejectedRetry = touch
    ? { status: 401, json: { detail: "Sign in to continue" } }
    : { status: 403, json: { detail: "Administrator access required" } };
  await press(submit);
  await form.getByText(rejectedRetry.json.detail).waitFor();
  assert(await submit.isDisabled());
  assert(await form.getByText("Could not confirm the assignment").isVisible());
  await form.evaluate(node => node.requestSubmit());
  if (touch) {
    await press(assign.last());
    await page.getByText("The earlier move to Billing may still complete.").waitFor();
  }
  owner = 7;
  repository = "org/confirmed";
  await press(refresh);
  await page.getByText("org/confirmed now belongs to Billing", { exact: true }).waitFor();
  await form.waitFor({ state: "hidden" });
  await page.waitForURL(url => !url.searchParams.has("assign_repository"));
  const billing = page.getByRole("row").filter({ hasText: "Billing" });
  // The receipt must refresh counts before the ten-second poll.
  await billing.getByText(touch ? /1 repository/ : /^1$/).waitFor({ timeout: 3000 });
  assert(!(await empty.isVisible()));
  assert.deepEqual(writes.slice(7), [payload("v2"), payload("v2")]);
  await page.close();
};
