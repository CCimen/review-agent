const assert = require("node:assert/strict");
const { asOwner } = require("./admin.browser.cjs");

module.exports = async function verifyUsage({ page, touch }) {
  const { click, data } = await asOwner(page, touch);
  const start = "2026-01-03T08:15:00Z";
  const end = "2026-02-02T08:15:00Z";
  const granted = "2026-01-20T09:03:00.123456Z";
  const bounds = { window_start: start, window_end: end, generated_at: end };
  const metrics = {
    requests: 1, manual_requests: 1, active_days: 1, last_request_at: granted,
    published_requests: 1, failed_requests: 0, requester_count: 1, repository_count: 1,
    started_attempts: 2, reported_attempts: 1, model_starts: 1, reported_model_starts: 1,
    total_tokens: 4072, prompt_tokens: null, completion_tokens: null,
  };
  data["/api/usage"] = {
    ...bounds, dimension: "requester", sort: "total_tokens", totals: { ...metrics, groups: 1, manual_requester_count: 1 },
    items: [{ ...metrics, key: "user:alice", label: "alice", requester: "alice" }],
  };
  const cursor = "2026-01-20T09:03:00.123456+00:00|87";
  data["/api/usage/requests"] = {
    ...bounds, next_cursor: cursor,
    items: [{
      ...metrics, id: 87, repository: "demo/payments", pr_number: 32, purpose: "code",
      started_at: granted, requester: "alice", trigger_kind: "manual", trigger_comment_id: "9007199254740993",
      run_status: "completed", promoted: false,
    }],
  };
  data["/api/usage/unmatched"] = {
    ...bounds, next_cursor: null,
    items: [
      { key: "1|2", repository: "demo/payments", requester: "bob", granted_at: granted, checked_since: granted },
      { key: "1|3", repository: "demo/payments", requester: "eve", granted_at: "2025-12-01T00:00:00Z", checked_since: start },
    ],
  };
  const calls = [];
  page.on("request", req => {
    const url = new URL(req.url());
    if (url.pathname.startsWith("/api/usage/")) calls.push(Object.fromEntries(url.searchParams));
  });
  const link = name => page.getByRole("link", { name, exact: true });
  const refresh = page.getByRole("button", { name: "Refresh", exact: true });
  const path = "/usage?team_id=1&purpose=code&repository=demo%2Fpayments&dimension=requester&sort=total_tokens";
  await page.goto(path);
  await link("alice").waitFor();
  assert.equal(calls.length, 0);
  const label = await page.getByText("Review purpose", { exact: true }).first().boundingBox();
  assert(label && label.x >= 0 && label.x + label.width <= page.viewportSize().width);
  await click(link("alice"));
  const scope = { team_id: "1", purpose: "code", repository: "demo/payments", start, end };
  assert.equal(await link("GitHub comment (opens in a new tab)").getAttribute("href"),
    "https://github.com/demo/payments/pull/32#issuecomment-9007199254740993");
  assert.deepEqual(calls.at(-1), { ...scope, requester: "alice" });
  data["/api/usage/requests"].items[0].total_tokens = 583;
  await click(refresh);
  await page.getByText("583 tokens", { exact: true }).waitFor();
  assert.deepEqual(calls.at(-1), { ...scope, requester: "alice" });
  await click(link("Next page"));
  await link("First page").waitFor();
  await link("GitHub comment (opens in a new tab)").waitFor();
  assert.deepEqual(calls.at(-1), { ...scope, requester: "alice", cursor });
  if (!touch) assert.equal(await page.evaluate(() => document.activeElement.tagName), "H1");
  const [breakdown] = await Promise.all([
    page.waitForRequest(/\/api\/usage\?/),
    click(link("Usage breakdown")),
  ]);
  const filters = new URL(breakdown.url()).searchParams;
  for (const [key, value] of Object.entries({ ...scope, requester: "alice", dimension: "repository", sort: "total_tokens" }))
    assert.equal(filters.get(key), value, key);
  const repositories = page.getByRole("tab", { name: "Repositories", selected: true });
  await repositories.waitFor();
  if (!touch) assert(await repositories.evaluate(tab => document.activeElement === tab));

  await page.goto(path);
  await click(link("Grant follow-up"));
  await link("bob").waitFor();
  assert.deepEqual(calls.at(-1), scope);
  data["/api/usage/requests"] = { ...bounds, window_start: granted, items: [], next_cursor: null };
  await click(link("bob"));
  await page.getByText("No matching starts").waitFor();
  assert.deepEqual(calls.at(-1), { ...scope, requester: "bob", start: granted });
  await page.goBack();
  data["/api/usage/requests"].window_start = start;
  await click(link("eve"));
  await page.getByText("No matching starts").waitFor();
  assert.deepEqual(calls.at(-1), { ...scope, requester: "eve" });

  // An open console may refresh against an earlier server after a rollback.
  const report = data["/api/usage"];
  report.sort = "manual_requests";
  await page.goto(path.replace("total_tokens", "manual_requests"));
  await link("Grant follow-up").waitFor();
  const grouped = /\/api\/usage\?/;
  await page.route(grouped, route => new URL(route.request().url()).searchParams.get("sort") === "manual_requests"
    ? route.fulfill({ status: 422, json: {} }) : route.fallback());
  report.sort = "requests";
  for (const row of [report.totals, ...report.items]) {
    for (const key of ["manual_requester_count", "manual_requests", "active_days", "last_request_at"])
      delete row[key];
  }
  await click(refresh);
  await link("Grant follow-up").waitFor({ state: "hidden" });
  assert.equal(await link("Request log").count(), 0);
  assert.doesNotMatch(await page.locator("body").innerText(), /NaN|Last start/);
  const fallback = new URL(await link("alice").getAttribute("href"), page.url());
  assert.equal(fallback.searchParams.get("sort"), "requests");
  assert.equal(fallback.searchParams.get("dimension"), "repository");
  assert.equal(fallback.searchParams.get("requester"), "alice");
  assert.equal(fallback.searchParams.has("view"), false);
  await page.unroute(grouped);
  report.sort = "manual_requests";
  Object.assign(report.totals, { manual_requester_count: 0, manual_requests: 0, active_days: 1 });
  Object.assign(report.items[0], { manual_requests: 0, active_days: 1, last_request_at: granted });
  await click(refresh);
  await link("Grant follow-up").waitFor();
  assert.match(await link("alice").getAttribute("href"), /view=requests/);
};

module.exports.dailyCounts = async function verifyDailyCounts({ page, touch }) {
  const { click, data } = await asOwner(page, touch);
  const counts = {
    requests: 11, published_reviews: 11, reviewed_prs: 11, failed_requests: 0,
    median_publication_seconds: 1, p95_publication_seconds: 1, total_tokens: null,
  };
  data["/api/overview"] = {
    window_start: "2026-09-01T00:00:00Z", window_end: "2026-09-07T00:00:00Z",
    window: counts, lifetime: counts, recent_failure_reasons: [],
    daily_publications: [[1, 5], [2, 2], [4, 1], [5, 1], [6, 2]].map(([day, published_reviews]) =>
      ({ date: `2026-09-0${day}`, published_reviews })),
  };
  await page.goto("/overview");
  const toggle = page.getByRole("button", { name: "Daily counts (UTC)" });
  const days = page.getByRole("list", { name: "Published reviews by UTC date" });
  await click(toggle);
  await days.waitFor();
  const rows = days.getByRole("listitem");
  assert.equal(await rows.count(), 6);
  assert.match(await rows.nth(1).innerText(), /Sep 2, 2026\s+2 reviews/);
  assert.match(await rows.nth(2).innerText(), /Sep 3, 2026\s+0 reviews/);
  await click(toggle);
  await days.waitFor({ state: "hidden" });
};
