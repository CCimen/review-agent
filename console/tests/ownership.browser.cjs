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
  await page.route("**/*", route => {
    const req = route.request(), { origin, pathname, searchParams } = new URL(req.url());
    if (origin !== "http://console.test") return route.abort();
    if (pathname.startsWith("/assets/")) return route.fulfill({ path: path.join(dist, pathname) });
    if (!pathname.startsWith("/api/")) return route.fulfill({ path: path.join(dist, "index.html") });
    if (pathname === "/api/me") return route.fulfill({ json: {
      id: "operator", email: "admin@example.test", role: "admin", active: true, access_revision: 1,
    } });
    if (pathname === "/api/teams") return route.fulfill({ json: searchParams.get("search")
      ? { items: [], total: 0 } : { items: [team], total: 1 } });
    if (pathname === endpoint + "/preview") return route.fulfill({ json: {
      repository_id: 41, previous_team_id: null, destination_team_id: Number(searchParams.get("destination_team_id")),
      repository: writes.length ? "org/billing" : "org/api", destination_team_name: writes.length ? "Billing" : "Payments",
      before: { ...mode, source: "unassigned" }, after: { ...mode, source: "team" }, revision: writes.length ? "v2" : "v1",
    } });
    if (pathname === endpoint && req.method() === "PUT") {
      writes.push(req.postDataJSON());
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
  await press(refresh);
  await form.getByText("Move org/billing and its history to Billing.", { exact: true }).waitFor();
  await refresh.waitFor({ state: "hidden" });
  assert.deepEqual(writes, [payload("v1")]);

  // The pending assignment outlives its row when the team search changes.
  const sent = page.waitForRequest(r => r.method() === "PUT" && new URL(r.url()).pathname === endpoint);
  await press(submit);
  await sent;
  await page.getByRole("main").getByLabel("Find a team").fill("other");
  await page.getByText("No matching teams", { exact: true }).waitFor();
  release.resolve();
  await page.getByText("org/billing now belongs to Billing", { exact: true }).waitFor();
  assert.deepEqual([...new URL(page.url()).searchParams], [["search", "other"]]);
  assert.deepEqual(writes, [payload("v1"), payload("v2")]);
  await page.close();
};
