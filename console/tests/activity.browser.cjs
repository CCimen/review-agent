const assert = require("node:assert/strict");
const { asOwner } = require("./admin.browser.cjs");

module.exports = async function verifyActivity({ page, width, touch }) {
  const { data } = await asOwner(page, touch);
  const start = "2026-01-03T08:15:00Z";
  data["/api/overview"] = { active_requests: 2, window: { published_reviews: 0, failed_requests: 0 } };
  data["/api/history"] = {
    items: [2, 1].map(id => ({
      id, repository: "org/api", pr_number: id, purpose: "code", state: "running",
      phase: "reviewing", head_sha: "a".repeat(40), started_at: start, last_heartbeat_at: start,
      posted_at: null, attempt_count: 2, max_attempts: 3,
      usage: { started_attempts: 2, reported_attempts: 0, total_tokens: null },
    })),
    total: 2, next_cursor: null,
  };
  await page.goto("/");
  const table = page.getByRole("table", { name: "Review requests" });
  const list = page.getByRole("list", { name: "Review requests" });
  const request = page.getByRole("link", { name: "org/api #1" });
  await (touch ? list : table).waitFor();
  await request.focus();
  await page.setViewportSize({ width: 1280, height: 800 });
  await table.getByRole("row").filter({ has: request }).getByText("Reviewing code").waitFor();
  assert(await request.evaluate(el => el === document.activeElement));
  assert(await table.evaluate(el => el.getBoundingClientRect().right <= innerWidth));

  await page.setViewportSize({ width: 390, height: 844 });
  await list.getByText(/Job attempts: 2 of 3/).first().waitFor();
  assert(await request.evaluate(el => el === document.activeElement));
  const field = page.getByPlaceholder("owner/repository");
  await field.focus();
  await page.setViewportSize({ width: touch ? 1280 : width, height: 850 });
  await table.waitFor();
  assert(await field.evaluate(el => el === document.activeElement));

  const latest = {
    ...data["/api/history"].items[0], purpose: "documentation",
    usage: { started_attempts: 1, reported_attempts: 1, total_tokens: 100 },
  };
  data["/api/pull-requests"] = {
    items: [{ pull_request_id: 1, latest, matching_requests: 2, total_requests: 3 }],
    total: 1, next_cursor: null,
  };
  await page.goto("/history");
  const history = page.getByRole("table", { name: "Pull requests" });
  await history.getByRole("columnheader", { name: "Tokens · latest match" }).waitFor();
  await history.getByText("100 tokens", { exact: true }).waitFor();
  await page.setViewportSize({ width: 390, height: 844 });
  await history.getByRole("columnheader", { name: "Tokens · latest match" }).waitFor({ state: "hidden" });
  await history.getByText(/Documentation review ·/).waitFor();
  assert.equal(await history.getByText("100 tokens", { exact: true }).count(), 1);
  assert(await history.evaluate(el => el.getBoundingClientRect().right <= innerWidth));
};
