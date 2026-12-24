const assert = require("node:assert/strict");
const path = require("node:path");

module.exports = async function verifyRunControls(browser, dist, width) {
  const touch = width < 768;
  const page = await browser.newPage({
    baseURL: "http://console.test", viewport: { width, height: 850 }, hasTouch: touch, isMobile: touch,
    locale: "en-US", timezoneId: "UTC", reducedMotion: "reduce",
  });
  page.setDefaultTimeout(10000);
  const review = touch ? "/history/024" : "/history/24";
  const detailPath = "/api" + review;
  const run = "/api/history/24";
  const delay = "2030-01-03T21:40:00Z";
  const item = {
    id: 24, repository: "org/api", pr_number: 1, purpose: "code", state: "queued", phase: "accepted",
    started_at: "2030-01-03T07:00:00Z", posted_at: null, head_sha: "a".repeat(40), base_sha: "b".repeat(40),
    is_latest: true, model_connection_paused: true, quota_wait_until: "2030-01-03T14:30:00Z",
    coverage: { state: "partial" }, usage: { total_tokens: null, prompt_tokens: null, completion_tokens: null },
  };
  const controls = {
    run: { id: 24, last_heartbeat_at: "2030-01-03T08:15:00Z" },
    job: { id: 19, status: "queued", lease_generation: 2, available_at: delay,
      last_heartbeat_at: touch ? null : "2030-01-03T09:20:00Z" },
    actions: { release_retry: { available: false }, cancel: { available: true }, mark_stalled: { available: true } },
    audit: [],
  };
  const data = {
    "/api/me": { id: "admin", email: "admin@example.test", active: true, role: "admin", access_revision: 1 },
    "/api/teams": { items: [], total: 0 }, "/api/version": { version: "development" },
    [detailPath]: { can_maintain: true, item, requests: [item], markdown: null, next_cursor: null },
    [run + "/controls"]: controls, [run + "/findings"]: { items: [], total: 0 },
  };
  const posts = [];
  await page.route("**/*", route => {
    const req = route.request(), { origin, pathname } = new URL(req.url());
    if (origin !== "http://console.test") return route.abort();
    if (pathname.startsWith("/assets/")) return route.fulfill({ path: path.join(dist, pathname) });
    if (!pathname.startsWith("/api/")) return route.fulfill({ path: path.join(dist, "index.html") });
    if (pathname === run + "/actions" && req.method() === "POST") {
      posts.push(req.postDataJSON());
      if (posts.length > 1) return; // Hold the next action until its own deadline.
      controls.actions.release_retry.available = false;
      item.model_connection_paused = false;
      item.quota_wait_until = "2030-01-03T17:35:00Z";
      return route.fulfill({ status: 409, json: { detail: "The review job changed." } });
    }
    return route.fulfill({ json: data[pathname] || {} });
  });
  const dialog = page.getByRole("dialog");
  const press = name => {
    const button = page.getByRole("button", { name, exact: true, disabled: false });
    return touch ? button.tap() : button.press("Enter");
  };
  const firstControls = page.waitForResponse("**" + run + "/controls");
  await page.goto(review);
  await firstControls;
  await page.getByText("The model connection is paused.", { exact: true }).filter({ visible: true }).first().waitFor();
  function interceptDeadline(duration) {
    return page.evaluateHandle(duration => {
      const timeout = AbortSignal.timeout, timer = new AbortController();
      AbortSignal.timeout = ms => {
        if (ms !== duration) return timeout(ms);
        AbortSignal.timeout = timeout;
        return timer.signal;
      };
      return timer;
    }, duration);
  }
  const expire = handle => handle.evaluate(timer => timer.abort(new DOMException("Deadline", "TimeoutError")));
  const stale = dialog.getByText(/connection is paused|next quota check/);

  // The controls recover, but the cached pause is still unsafe to display.
  const readDeadline = await interceptDeadline(15_000);
  const unavailable = route => route.fulfill({ status: 503, json: {} });
  await page.route("**" + detailPath, unavailable);
  await page.route("**" + run + "/controls", unavailable, { times: 1 });
  await page.route("**" + run + "/controls", () => {}, { times: 1 });
  await Promise.all([page.waitForRequest("**" + run + "/controls"), press("Review actions")]);
  await dialog.getByRole("button", { name: "Cancel review", disabled: true }).waitFor();
  await Promise.all([
    page.waitForResponse(r => r.url().endsWith(run + "/controls") && r.status() === 503, { timeout: 5000 }),
    expire(readDeadline),
  ]);
  await press("Try again");
  const failed = dialog.getByText("Could not refresh the waiting reason.");
  await failed.waitFor();
  assert.equal(await stale.count(), 0);
  await press("Cancel review");
  await dialog.getByRole("button", { name: "Go back" }).waitFor();
  assert(await failed.isVisible());
  assert.equal(await stale.count(), 0);
  await press("Go back");
  await press("Close");
  await dialog.waitFor({ state: "hidden" });
  assert.equal(posts.length, 0);

  await page.unroute("**" + detailPath, unavailable);
  // Controls finish first. The cached pause and quota must disappear in both views.
  let detail = Promise.withResolvers();
  await page.route("**" + detailPath, route => detail.promise.then(() => route.fallback()));
  item.model_connection_paused = false;
  item.quota_wait_until = null;
  controls.actions.release_retry.available = true;
  await Promise.all([
    page.waitForResponse("**" + run + "/controls", { timeout: 5000 }),
    press("Review actions"),
  ]);
  const checking = dialog.getByText("Checking the waiting reason…");
  await checking.waitFor();
  assert.equal(await stale.count(), 0);
  await press("Remove retry delay");
  await dialog.getByText(/does not bypass a pause, quota limit or the worker queue/).waitFor();
  assert(await checking.isVisible());
  assert.equal(await stale.count(), 0);
  detail.resolve();
  await checking.waitFor({ state: "hidden" });
  assert.equal(await stale.count(), 0);
  await press("Go back");
  await press("Advanced actions");
  await press("Mark as stalled");
  await dialog.getByText(/Last review heartbeat:.*8:15/).waitFor();
  assert(await dialog.getByRole("button", { name: "Mark review as failed" }).isEnabled());
  await press("Go back");
  const original = controls.job;
  await press("Remove retry delay");
  await dialog.getByRole("heading", { name: "Remove retry delay" }).waitFor();
  await page.context().setOffline(true);
  await dialog.getByText(/You’re offline/).waitFor();
  assert(await dialog.getByRole("button", { name: "Remove retry delay" }).isDisabled());
  item.model_connection_paused = true;
  item.quota_wait_until = "2030-01-03T14:30:00Z";
  controls.job = { ...original, id: 20, lease_generation: 3, available_at: "2030-01-03T22:15:00Z" };
  const reconnect = page.waitForResponse("**" + run + "/controls");
  await page.context().setOffline(false);
  await reconnect;
  await dialog.getByText(/connection is paused/).waitFor();
  assert.doesNotMatch(await dialog.innerText(), /next quota check/);
  assert.equal(posts.length, 0);
  detail = Promise.withResolvers();
  const afterWrite = page.waitForRequest(
    req => posts.length === 1 && new URL(req.url()).pathname === detailPath,
    { timeout: 5000 },
  );
  await press("Remove retry delay");
  await afterWrite;
  await dialog.getByText("The review job changed.").waitFor();
  assert(await dialog.evaluate(el => el.contains(document.activeElement)));
  await checking.waitFor();
  assert.equal(await stale.count(), 0);
  detail.resolve();
  await dialog.getByText(/next quota check is due.*5:35/).waitFor();
  await dialog.getByRole("button", { name: "Remove retry delay" }).waitFor({ state: "hidden" });
  assert.doesNotMatch(await dialog.innerText(), /connection is paused/);
  assert.equal(posts.length, 1);
  assert.equal(posts[0].action, "release_retry");
  assert.equal(posts[0].expected_available_at, original.available_at);
  assert.equal(posts[0].expected_job_id, original.id);
  assert.equal(posts[0].expected_lease_generation, original.lease_generation);
  assert.equal(posts[0].expected_status, original.status);

  await press("Cancel review");
  const actionDeadline = await interceptDeadline(30_000);
  const pending = page.waitForRequest("**" + run + "/actions");
  await press("Cancel review");
  await pending;
  await dialog.getByRole("button", { name: "Saving…", disabled: true }).waitFor();
  assert(await dialog.getByRole("button", { name: "Go back" }).isDisabled());
  await Promise.all([
    page.waitForResponse("**" + run + "/controls", { timeout: 5000 }),
    page.waitForResponse("**" + detailPath, { timeout: 5000 }),
    expire(actionDeadline),
  ]);
  await dialog.getByText(/Could not confirm the action. It may have succeeded/).waitFor();
  await press("Close");
  await dialog.waitFor({ state: "hidden" });
  assert.deepEqual(posts.map(post => post.action), ["release_retry", "cancel"]);
  await page.close();
};
