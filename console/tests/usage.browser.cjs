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
    items: [{ key: "1|2", repository: "demo/payments", requester: "bob", granted_at: granted, checked_since: granted }],
  };
  const calls = [];
  page.on("request", req => {
    const url = new URL(req.url());
    if (url.pathname.startsWith("/api/usage/")) calls.push(Object.fromEntries(url.searchParams));
  });
  const link = name => page.getByRole("link", { name, exact: true });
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
  await click(link("Next page"));
  await link("First page").waitFor();
  await link("GitHub comment (opens in a new tab)").waitFor();
  assert.deepEqual(calls.at(-1), { ...scope, requester: "alice", cursor });
  assert.match(await link("Usage breakdown").getAttribute("href"), /sort=total_tokens/);
  if (!touch) assert.equal(await page.evaluate(() => document.activeElement.tagName), "H1");
  await click(link("Usage breakdown"));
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
};
