const assert = require("node:assert/strict");
const { asOwner, setTeamModels } = require("./admin.browser.cjs");

module.exports = async function verifyDirectory({ page, touch }) {
  const { btn, click, afterRender, owner, team, data } = await asOwner(page, touch);
  setTeamModels(data);
  await page.clock.install();
  const teamUrl = "/teams/1?team_id=1&tab=models";
  const description = page.getByRole("textbox", { name: "Description", exact: true });
  const teamName = page.getByRole("textbox", { name: /^Team name/ });
  const duplicate = "A team with this name already exists";
  const approval = btn("Approve repository");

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
    repository_name: "demo/payments", submitted_at: "2026-04-04T00:00:00Z" };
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
};
