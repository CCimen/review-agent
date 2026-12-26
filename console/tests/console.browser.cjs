const assert = require("node:assert/strict");
const path = require("node:path");
const { before, after, test } = require("node:test");
const { chromium } = require("playwright-core");

const dist = path.resolve(__dirname, "../dist");
let browser;

before(async () => {
  browser = await chromium.launch({ executablePath: process.env.CHROME });
});
after(() => browser?.close());

// Top-level tests run sequentially. Every case gets its own storage, clock and routes.
for (const [name, verify, options] of [
  ["usage drilldown and grant periods", require("./usage.browser.cjs")],
  ["daily publication counts", require("./usage.browser.cjs").dailyCounts, { locale: "en-US", timezoneId: "America/Los_Angeles" }],
  ["run controls", require("./run-controls.browser.cjs"), { locale: "en-US", timezoneId: "UTC" }],
  ["version and upgrades", require("./upgrades.browser.cjs")],
  ["activity comparison and focus", require("./activity.browser.cjs")],
  ["pause preview and conflict recovery", require("./pause-connection.browser.cjs")],
  ["repository requests", require("./access.browser.cjs").requests],
  ["installation and repository access", require("./access.browser.cjs").activation],
  ["first model choice", require("./model-editors.browser.cjs").firstChoice],
  ["type before model suggestions arrive", require("./model-editors.browser.cjs").typedChoice],
  ["dismiss a pending model menu", require("./model-editors.browser.cjs").dismissedChoice],
  ["review settings and history", require("./model-editors.browser.cjs").settings],
  ["connection configuration", require("./model-editors.browser.cjs").connection],
  ["finding decisions", require("./findings.browser.cjs")],
  ["denied history workspace", require("./membership.browser.cjs").deniedHistory],
  ["membership selector timeout and retry", require("./membership.browser.cjs").stalledSelector],
  ["membership demotion across tabs", require("./membership.browser.cjs").demotion],
  ["membership check across admin team role changes", require("./membership.browser.cjs").adminAccess],
  ["membership removal and dashboard refresh", require("./membership.browser.cjs").afterRemoval],
  ["pending membership changes", require("./membership.browser.cjs").pendingWrites],
  ["membership revocation", require("./membership.browser.cjs").revocation],
  ["membership refresh after a missing target", require("./membership.browser.cjs").missingTarget],
  ["team membership, policy drafts and access", require("./model-policy.browser.cjs")],
  ["team directory and navigation", require("./team-directory.browser.cjs")],
  ["repository ownership", require("./ownership.browser.cjs")],
]) {
  for (const width of [390, 1440]) {
    const touch = width < 768;
    test(`${name} (${width}px, ${touch ? "touch" : "keyboard"})`, async t => {
      const context = await browser.newContext({
        baseURL: "http://console.test", viewport: { width, height: 850 },
        hasTouch: touch, isMobile: touch, reducedMotion: "reduce", ...options,
      });
      t.after(() => context.close());
      const page = await context.newPage();
      page.setDefaultTimeout(10000);
      const errors = [];
      page.on("pageerror", e => errors.push(e.message));
      await context.route("**/*", route => {
        const { origin, pathname } = new URL(route.request().url());
        if (origin !== "http://console.test") return route.abort();
        if (pathname.startsWith("/api/")) return route.abort();
        const file = pathname.startsWith("/assets/") ? pathname : "index.html";
        return route.fulfill({ path: path.join(dist, file) });
      });
      await verify({ page, width, touch });
      assert.deepEqual(errors, []);
    });
  }
}
