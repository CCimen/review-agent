const assert = require("node:assert/strict");
const { asOwner, controlDeadlines, editableConnection } = require("./admin.browser.cjs");

module.exports = async function verifyPause({ page, touch }) {
  const { btn, click, data, afterRender } = await asOwner(page, touch);
  const connection = editableConnection();
  const writes = [];
  data["/api/model-connections/1"] = connection;
  data["/api/model-connections/01"] = connection;
  await page.route("**/api/model-connections/1/pause-impact*", route => {
    const url = new URL(route.request().url());
    return route.fulfill({ json: {
      revision: 2, team_names: url.searchParams.get("team_id") === "1" ? [] : ["Payments"], has_more: false,
    } });
  });
  await page.route(url => url.pathname === "/api/model-connections/1/enabled", route => {
    if (route.request().method() !== "POST") return route.fallback();
    writes.push(route.request().postDataJSON());
    return route.fulfill({ status: 409, json: { detail: "Reload the connection." } });
  });

  const pause = btn("Pause connection");
  await page.goto("/model-connections/1?team_id=1");
  await click(pause);
  await page.getByText("No teams currently assigned in this view").waitFor();
  await page.getByText("Pauses the whole connection").waitFor();
  await page.getByText(/new requests can still queue/i).waitFor();
  const splitReview = page.getByText(/final job of a split review/);
  await splitReview.waitFor();
  await click(btn("Cancel"));
  await afterRender();
  assert.equal(writes.length, 0);

  // Pausing affects dispatch. Recheck access and the connection, not the team directory.
  await page.goto("/model-connections/1");
  await click(pause);
  await page.getByText("Payments", { exact: true }).waitFor();
  const pauseRequests = [];
  const recordPause = request => pauseRequests.push(new URL(request.url()).pathname);
  page.on("request", recordPause);
  await page.route("**/api/model-connections/1/enabled", route => {
    connection.state = "disabled";
    return route.fulfill({ json: connection });
  }, { times: 1 });
  await click(pause.nth(1));
  await btn("Enable connection").waitFor();
  await splitReview.waitFor();
  page.off("request", recordPause);
  assert.equal(pauseRequests.filter(path => path === "/api/model-connections/1/enabled").length, 1);
  assert(pauseRequests.includes("/api/me"));
  assert(!pauseRequests.includes("/api/teams"));
  connection.state = "enabled";

  await controlDeadlines(page);

  // Only an outage before any conflict permits pausing without a preview.
  await page.goto("/model-connections/1");
  const outage = page.waitForRequest("**/pause-impact");
  await page.route("**/pause-impact", () => {}, { times: 1 });
  await click(pause);
  await outage;
  await page.getByText("Checking team assignments…").waitFor();
  assert(await pause.nth(1).isDisabled());
  await page.evaluate(() => window.expire[10_000]());
  await page.getByText(/pause without a preview/).waitFor();
  assert(await pause.nth(1).isEnabled());
  await click(pause.nth(1));
  await page.getByText("Reload the connection.", { exact: true }).waitFor();
  assert.deepEqual(writes.splice(0), [{ enabled: false, expected_revision: 2, reason: "Pause connection" }]);

  // A newer preview cannot authorize a pause against the older detail.
  await page.goto("/model-connections/01");
  await pause.waitFor();
  const detail = page.waitForRequest("**/api/model-connections/01", { timeout: 5000 });
  await page.route("**/api/model-connections/01", () => {}, { times: 1 });
  await page.route("**/pause-impact", r => r.fulfill({
    json: { revision: 3, team_names: ["New owner"], has_more: false },
  }), { times: 1 });
  await click(pause);
  await detail;
  await page.getByText("This connection changed. Reload it before pausing.").waitFor();
  assert.equal(await page.getByText("New owner").count(), 0);
  assert(await pause.nth(1).isDisabled());
  assert.equal(writes.length, 0);

  // A failed preview must stay blocked while access is being rechecked.
  await page.goto("/model-connections/1");
  await pause.waitFor();
  const access = Promise.withResolvers();
  await page.route("**/api/model-connections/1", async route => {
    await access.promise;
    await route.fallback();
  }, { times: 1 });
  await page.route("**/pause-impact", r => r.fulfill({ status: 403 }), { times: 1 });
  await Promise.all([
    page.waitForRequest("**/api/model-connections/1", { timeout: 5000 }),
    click(pause),
  ]);
  await page.getByText("Cannot verify access").waitFor();
  await click(btn("Cancel"));
  await page.route("**/pause-impact", r => r.fulfill({ status: 503 }), { times: 1 });
  await click(pause.first());
  await btn("Retry").waitFor();
  assert(await pause.nth(1).isDisabled());
  assert.equal(writes.length, 0);
  access.resolve();
  await click(btn("Retry"));

  // Team assignments can change without a new connection revision.
  const payment = page.getByText("Payments", { exact: true });
  await payment.waitFor();
  await page.route("**/pause-impact", r => r.fulfill({
    json: { revision: 2, has_more: true,
      team_names: ["Accounts", "Apps", "Billing", "Catalog", "Data", "Design", "Identity", "Messaging", "Orders", "Search"] },
  }), { times: 1 });
  await click(btn("Refresh list"));
  const orders = page.getByText("Orders", { exact: true });
  await orders.waitFor();
  await page.getByText("Only the first 10 teams are shown.", { exact: true }).waitFor();
  assert.equal(await payment.count(), 0);
  assert.equal(writes.length, 0);

  // A conflict invalidates the open preview even before a newer detail arrives.
  await click(pause.nth(1));
  await page.getByText("Reload the connection.", { exact: true }).waitFor();
  assert(await pause.nth(1).isDisabled());
  assert.equal(await orders.count(), 0);
  assert.deepEqual(writes.splice(0), [{ enabled: false, expected_revision: 2, reason: "Pause connection" }]);
  await click(btn("Cancel"));
  await page.route("**/pause-impact", r => r.fulfill({ status: 503 }), { times: 1 });
  await click(pause.first());
  await btn("Retry").waitFor();
  assert(await pause.nth(1).isDisabled());
  await click(btn("Retry"));
  await payment.waitFor();

  // Offline confirmations must fail immediately and never run on reconnect.
  await page.route("**/enabled", r => r.abort("internetdisconnected"), { times: 1 });
  await page.context().setOffline(true);
  await page.waitForFunction(() => !navigator.onLine);
  await click(pause.nth(1));
  await page.getByText(/Could not confirm the action/).waitFor();
  assert(await btn("Close").isEnabled());
  await page.context().setOffline(false);
  await page.waitForFunction(() => navigator.onLine);
  assert.equal(writes.length, 0);
};
