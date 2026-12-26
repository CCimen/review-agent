const assert = require("node:assert/strict");
const { asOwner } = require("./admin.browser.cjs");

module.exports = async function verifyUpgrades({ page, touch }) {
  const { btn, click, data } = await asOwner(page, touch);
  data["/api/operations"] = { queues: [], workers: [] };
  data["/api/operations/events"] = { items: [], next_cursor: null };

  // An upgrade can replace the admin service while the tab stays open.
  const source = "b".repeat(40);
  const served = revision => route => route.fulfill({ json: { version: "v1.0.0", revision } });
  let updateChecks = 0;
  await page.route("**/api/deployment/stable", route => {
    updateChecks++;
    return route.fulfill({ json: {
      version: "v1.0.10", revision: source, checked_at: "2026-12-01T12:00:00Z",
      runtime_image: "ghcr.io/ccimen/review-agent@sha256:" + "a".repeat(64),
      admin_image: "ghcr.io/ccimen/review-agent-admin@sha256:" + "b".repeat(64),
    } });
  });
  await page.route("**/api/version", served("a".repeat(40)), { times: 1 });
  await page.goto("/operations");
  await click(btn("Version and upgrades"));
  await page.getByRole("textbox", { name: "Compare release revision" }).fill(source);
  await page.getByText(/differs from this release/).waitFor();
  await page.route("**/api/version", served(source), { times: 1 });
  await click(btn("Refresh version"));
  const match = page.getByText(/matches this release/);
  await match.waitFor();
  await page.context().setOffline(true);
  await page.waitForFunction(() => !navigator.onLine);
  await click(btn("Refresh version"));
  await page.getByText(/Refresh paused/).waitFor();
  assert.equal(await match.count(), 0);
  await page.context().setOffline(false);
  await page.getByText(/does not report a source revision/).waitFor();
  await page.route("**/api/version", route => route.fulfill({ status: 503, json: {} }), { times: 2 });
  await click(btn("Refresh version"));
  await page.getByText(/Version unavailable\. Refresh/).waitFor();
  assert.equal(await match.count(), 0);

  assert.equal(updateChecks, 0);
  await page.route("**/api/version", served("a".repeat(40)), { times: 1 });
  await page.evaluate(() => {
    Object.defineProperty(navigator, "clipboard", {
      value: {
        async writeText(text) {
          if (window.copiedImages) throw new DOMException("Denied", "NotAllowedError");
          window.copiedImages = text;
        },
      },
    });
  });
  await click(btn("Check for updates"));
  await page.getByText(/Newer upstream release v1.0.10/).waitFor();
  const copyImages = page.getByRole("button", { name: /both image lines/i });
  await click(copyImages);
  assert.equal(await page.evaluate(() => window.copiedImages),
    "REVIEW_AGENT_IMAGE=ghcr.io/ccimen/review-agent@sha256:" + "a".repeat(64) +
    "\nREVIEW_AGENT_ADMIN_IMAGE=ghcr.io/ccimen/review-agent-admin@sha256:" + "b".repeat(64));
  await click(copyImages);
  await page.getByText(/Could not copy/).waitFor();
  assert.equal(await btn("Copy both image lines").count(), 1);
  assert.equal(updateChecks, 1);
  await page.route("**/api/deployment/stable", route => route.fulfill({ status: 502, json: {} }));
  await click(btn("Check for updates"));
  await page.getByText(/Update check unavailable/).waitFor();
  assert.equal(await page.getByText(/REVIEW_AGENT_ADMIN_IMAGE=/).count(), 0);
};
