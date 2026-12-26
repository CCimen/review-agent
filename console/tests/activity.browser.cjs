const assert = require("node:assert/strict");
const { asOwner } = require("./admin.browser.cjs");

module.exports = async function verifyActivity({ page, width, touch }) {
  const { data, click, btn } = await asOwner(page, touch);
  await page.clock.install();
  const start = "2026-01-03T08:15:00Z";
  const heartbeat = "2026-01-03T08:18:00Z";
  data["/api/overview"] = { active_requests: 2, window: { published_reviews: 0, failed_requests: 0 } };
  data["/api/history"] = {
    items: [2, 1].map(id => ({
      id, repository: "org/api", pr_number: 37, purpose: id === 1 ? "code" : "documentation", state: "running",
      phase: "reviewing", head_sha: "a".repeat(40), started_at: start, last_heartbeat_at: id === 1 ? heartbeat : start,
      posted_at: null, attempt_count: id === 1 ? 2 : 1, max_attempts: 3,
      usage: { started_attempts: id === 1 ? 4 : 1, reported_attempts: 0, total_tokens: null },
    })),
    total: 2, next_cursor: null,
  };
  await page.goto("/");
  const table = page.getByRole("table", { name: "Review requests" });
  const list = page.getByRole("list", { name: "Review requests" });
  // Both starts share a PR label. Track the older request through layout changes.
  const request = page.getByRole("link", { name: "org/api #37", exact: true })
    .and(page.locator('a[href="/history/1"], a[href^="/history/1?"]'));
  await (touch ? list : table).waitFor();
  await request.focus();
  await page.setViewportSize({ width: 1280, height: 800 });
  const row = table.getByRole("row").filter({ has: request });
  await row.getByText("Reviewing code").waitFor();
  assert.equal(await row.getByText("2 of 3", { exact: true }).count(), 1);
  assert.equal(await row.locator("time").getAttribute("datetime"), heartbeat);
  assert(await request.evaluate(el => el === document.activeElement));
  assert(await table.evaluate(el => el.getBoundingClientRect().right <= innerWidth));

  await page.setViewportSize({ width: 390, height: 844 });
  const item = list.getByRole("listitem").filter({ has: request });
  await item.getByText(/Job attempts: 2 of 3/).waitFor();
  assert.equal(await item.locator("time").getAttribute("datetime"), heartbeat);
  assert(await request.evaluate(el => el === document.activeElement));
  // Deliberately leaving a link must cancel restoration even if no input gets focus.
  await request.blur();
  const bodyFocused = () => page.evaluate(() => document.activeElement === document.body);
  assert(await bodyFocused());
  await page.setViewportSize({ width: 1280, height: 800 });
  await row.waitFor();
  assert(await bodyFocused());
  await page.setViewportSize({ width: 390, height: 844 });
  await item.waitFor();
  await request.focus();
  const field = page.getByPlaceholder("owner/repository");
  await field.focus();
  await page.setViewportSize({ width: touch ? 1280 : width, height: 850 });
  await table.waitFor();
  assert(await field.evaluate(el => el === document.activeElement));

  const latest = {
    ...data["/api/history"].items[0],
    usage: { started_attempts: 1, reported_attempts: 1, total_tokens: 100 },
  };
  // A poll can remove the focused row without firing blur. Its later return
  // outside the active filter must not revive the abandoned focus target.
  await page.goto("/?status=active");
  await request.focus();
  const older = data["/api/history"].items[1];
  data["/api/history"] = { items: [], total: 0, next_cursor: null };
  await page.clock.fastForward(10_001);
  await page.getByText("No matching requests", { exact: true }).waitFor();
  data["/api/history"] = { items: [{ ...older, state: "failed" }], total: 1, next_cursor: null };
  await click(btn("Clear filters"));
  await row.waitFor();
  assert(await field.evaluate(el => el === document.activeElement));
  await field.blur();
  await page.setViewportSize({ width: 390, height: 844 });
  await item.waitFor();
  assert(await bodyFocused());

  data["/api/pull-requests"] = {
    items: [{ pull_request_id: 1, latest, matching_requests: 2, total_requests: 3 }],
    total: 1, next_cursor: null,
  };
  await page.setViewportSize({ width: 1280, height: 800 });
  await page.goto("/history");
  const history = page.getByRole("table", { name: "Pull requests" });
  await history.getByRole("columnheader", { name: "Tokens · latest match" }).waitFor();
  await history.getByText("100 tokens", { exact: true }).waitFor();
  await history.getByText(/Documentation review ·/).waitFor();
  await page.setViewportSize({ width: 390, height: 844 });
  await history.getByRole("columnheader", { name: "Tokens · latest match" }).waitFor({ state: "hidden" });
  await history.getByText(/Documentation review ·/).waitFor();
  assert.equal(await history.getByText("100 tokens", { exact: true }).count(), 1);
  assert(await history.evaluate(el => el.getBoundingClientRect().right <= innerWidth));
};
