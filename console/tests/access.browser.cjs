const assert = require("node:assert/strict");
const { asOwner, controlDeadlines } = require("./admin.browser.cjs");

exports.requests = async function verifyRequests({ page, touch }) {
  const { btn, click } = await asOwner(page, touch);
  const approval = btn("Approve repository");
  const repositorySection = page.getByRole("link", { name: "Repositories", exact: true });
  await page.goto("/repositories/extra");
  await page.getByRole("heading", { name: "Page not found", level: 1, exact: true }).waitFor();
  await page.getByText("All teams / Page not found", { exact: true }).waitFor();
  if (touch) await click(btn("Open navigation"));
  await repositorySection.waitFor();
  assert.equal(await page.locator('a[aria-current="page"]').count(), 0);

  await page.goto("/repository-requests");
  await approval.waitFor();
  if (touch) await click(btn("Open navigation"));
  await repositorySection.waitFor();
  assert.equal(await repositorySection.getAttribute("aria-current"), "page");
  if (touch) await page.keyboard.press("Escape");
  for (const [status, detail, refused] of [
    [504, "Upstream timed out", false],
    [503, "GitHub App credentials are not configured for approval", true],
    [502, "GitHub could not verify this repository. Check its current name and App grant", true],
  ]) {
    const headers = refused ? { "Review-Agent-Write-Status": "not-started" } : {};
    let attempts = 0;
    await page.route("**/8/approve", r => {
      attempts++;
      return r.fulfill({ status, headers, json: { detail } });
    });
    await click(approval);
    await click(approval.nth(1));
    await page.getByText(detail).waitFor();
    await page.getByText(refused ? /This attempt did not start. An earlier attempt may still complete/ : /It may still complete/).waitFor();
    if (refused) assert.equal(await page.getByText(/It may still complete/).count(), 0);
    assert(await approval.nth(1).isDisabled());
    await click(btn("Close"));
    await page.unroute("**/8/approve");
    assert.equal(attempts, 1);
  }
};

exports.activation = async function verifyActivation({ page, width, touch }) {
  const { btn, click, selectLast, data } = await asOwner(page, touch);
  await controlDeadlines(page);
  const repository = {
    repository_id: 7, repository: "demo/payments", enabled: true, access: "available",
    revision: "a".repeat(64),
  };
  const writes = [];
  data["/api/access/installations"] = { items: [], next_after_id: null };
  data["/api/access/repositories"] = {
    capability: { configured: true, default_profile: "standard" }, items: [repository], next_after_id: null,
  };
  await page.route("**/api/access/repositories/7/disable", route => {
    if (route.request().method() !== "POST") return route.fallback();
    writes.push(route.request().postDataJSON());
    repository.enabled = false;
    repository.revision = "b".repeat(64);
    return route.fulfill({ status: 504 });
  });

  let connected = false;
  await page.route("**/api/access/connection", r => r.fulfill({ json: {
    status: connected ? "connected" : "unavailable", issues: [],
  } }));
  await page.goto("/access");
  const checkApp = btn("Check connection now");
  await checkApp.waitFor();
  connected = true;
  await click(checkApp);
  await page.getByText("GitHub App · Connected", { exact: true }).waitFor();
  if (!touch) assert(await checkApp.evaluate(el => el === document.activeElement));

  // An installation can arrive after the admin returns from GitHub.
  await page.getByText("No installations", { exact: true }).waitFor();
  const installation = {
    installation_id: 73, account: "demo", status: "active", repository_selection: "selected",
    repository_activation: "explicit", updated_at: "2026-09-08T08:00:00Z",
  };
  await page.route("**/api/access/installations?*", r => r.fulfill({ json: {
    capability: { configured: true, default_profile: "standard" }, items: [installation], next_after_id: null,
  } }));
  await page.route("**/installations/73/approve", r => {
    installation.repository_activation = r.request().postDataJSON().policy;
    return r.fulfill({ json: installation });
  });
  await page.route("**/installations/73/sync", r => r.fulfill({ json: {
    installation, repositories_seen: 101, repositories_enabled: 5, repositories_removed: 3,
  } }));
  await click(btn("Refresh access"));
  await click(btn("Change activation policy"));
  await selectLast(page.getByRole("combobox").filter({ hasText: "Only explicitly enabled" }), "All accessible repositories");
  const inventory = Promise.withResolvers();
  await page.route("**/api/access/repositories?*", async r => {
    await inventory.promise;
    await r.fallback();
  }, { times: 1 });
  await click(btn("Save activation policy"));
  await page.getByText("Automatic on first authorized request", { exact: true }).waitFor();
  assert.equal(await page.getByText(/The saved policy changed/).count(), 0);
  inventory.resolve();
  const savedPolicy = page.getByText("Activation policy saved.");
  await savedPolicy.waitFor();
  await click(btn("Sync repositories"));
  await page.getByText(/Synced 101 .* 5 enabled .* 3 removed/).waitFor();
  assert.equal(await savedPolicy.count(), 0);

  // A repository outage must not prevent turning off automatic activation.
  await page.route("**/api/access/repositories?*", r => r.fulfill({ status: 403 }), { times: 1 });
  await click(btn("Refresh access"));
  await page.getByText(/Could not load repositories/).waitFor();
  assert(await btn("Sync repositories").isDisabled());
  await click(page.getByRole("combobox").filter({ hasText: "All accessible repositories" }));
  if (touch) await click(page.getByRole("option", { name: "Only explicitly enabled repositories" }));
  else {
    await page.keyboard.press("Home");
    await page.keyboard.press("Enter");
  }
  await click(btn("Save activation policy"));
  await savedPolicy.waitFor();
  assert.equal(installation.repository_activation, "explicit");

  // A fresh repository can still be disabled during an installation outage.
  await page.route("**/api/access/installations?*", r => r.fulfill({ status: 403 }), { times: 1 });
  await click(btn("Refresh access"));
  await page.getByText(/Could not load installations/).waitFor();
  const disable = btn("Disable reviews");
  await click(disable);
  // Installation and repository refreshes finish independently.
  const confirmDisable = disable.nth(1).and(page.locator(":enabled"));
  await confirmDisable.waitFor();
  await click(disable.first());
  await click(btn("Retry"));
  await btn("Retry").waitFor({ state: "hidden" });
  const stalled = page.waitForRequest("**/7/disable");
  await page.route("**/7/disable", r => touch ? undefined : r.fulfill({ status: 504 }), { times: 1 });
  await click(disable);
  const disableRefresh = Promise.withResolvers();
  await page.route("**/api/access/repositories?*", async route => {
    await disableRefresh.promise;
    await route.fallback();
  }, { times: 1 });
  await click(confirmDisable);
  await stalled;
  if (touch) {
    await btn("Saving…").waitFor();
    assert(await disable.isDisabled());
    await page.evaluate(() => window.expire[30_000]());
  }
  await page.getByText(/It may still complete/).waitFor();
  await page.getByText("Could not confirm the action.").waitFor();
  await click(btn("Close"));
  assert.equal(writes.length, 0);

  // The server applied this change even though the gateway timed out.
  await click(disable);
  assert(await disable.nth(1).isDisabled());
  disableRefresh.resolve();
  await click(confirmDisable);
  await btn("Enable reviews").waitFor();
  assert(await btn("Refresh repositories").isEnabled());
  assert.deepEqual(writes.splice(0), [{ reason: "Disable reviews", expected_revision: "a".repeat(64) }]);

  // Older list responses must never offer an unconditional write.
  const revision = repository.revision;
  delete repository.revision;
  await click(btn("Refresh repositories"));
  await page.getByText(/Access version unavailable/).waitFor();
  assert.equal(await disable.or(btn("Enable reviews")).count(), 0);
  repository.revision = revision;
  repository.profile = "latest-profile";
  await click(btn("Refresh repositories"));
  await page.getByText(/latest-profile/).waitFor();
  await click(btn("Enable reviews"));
  const profile = page.getByRole("textbox", { name: /Profile/ });
  const enable = btn("Enable reviews").nth(1);
  await profile.fill("edited");
  const compact = page.getByText(/^GitHub access available/);
  const wide = page.getByText("Provider access", { exact: true });
  await page.setViewportSize({ width: touch ? 1440 : 390, height: 850 });
  await (touch ? wide : compact).waitFor();
  assert.equal(await profile.inputValue(), "edited");
  await page.setViewportSize({ width, height: 850 });
  await (touch ? compact : wide).waitFor();
  assert.equal(await profile.inputValue(), "edited");
  const list = "**/api/access/repositories?*";
  const refresh = page.waitForRequest(list);
  let reads = 0;
  await page.route(list, route => ++reads === 1 ? undefined : route.fulfill({ status: 503 }), { times: 2 });
  await click(btn("Refresh repositories"));
  await refresh;
  await btn("Refresh repositories").and(page.locator(":disabled")).waitFor();
  assert(await enable.isDisabled());
  await page.evaluate(() => window.expire[15_000]());
  await btn("Retry").waitFor();
  assert(await enable.isDisabled());
  await click(btn("Retry"));
  await btn("Retry").waitFor({ state: "hidden" });
  await btn("Refresh repositories").and(page.locator(":enabled")).waitFor();
  assert(await enable.isEnabled());
  assert.equal(await profile.inputValue(), "edited");
  await click(btn("Cancel"));
  await click(btn("Enable reviews"));
  repository.profile = "concurrent-change";
  repository.revision = "c".repeat(64);
  await click(btn("Refresh repositories"));
  await page.getByText(/concurrent-change/).waitFor();
  assert.equal(await page.getByRole("textbox", { name: /Profile/ }).inputValue(), "latest-profile");
  assert(await btn("Enable reviews").nth(1).isDisabled());

  // An invalid profile can also return 409, without changing the grant.
  await click(btn("Cancel"));
  await click(btn("Enable reviews"));
  const profileInput = page.getByRole("textbox", { name: /Profile/ });
  await profileInput.fill("Invalid");
  const recheck = Promise.withResolvers();
  await page.route("**/api/access/repositories?*", async route => {
    await recheck.promise;
    await route.fallback();
  }, { times: 1 });
  await page.route("**/7/enable", r => r.fulfill({ status: 409, json: { detail: "Invalid profile" } }), { times: 1 });
  await click(btn("Enable reviews").nth(1));
  await page.getByText("Invalid profile", { exact: true }).waitFor();
  assert.equal(await profileInput.inputValue(), "Invalid");
  await profileInput.fill("corrected");

  // Another admin's profile can appear after a conflict or a lost response.
  await page.route("**/7/enable", r => {
    writes.push(r.request().postDataJSON());
    Object.assign(repository, { enabled: true, profile: "other-profile", revision: "d".repeat(64) });
    return r.fulfill(touch ? { status: 504 } : { status: 409, json: { detail: "Repository access changed." } });
  });
  const retry = btn("Enable reviews").nth(1);
  assert(await retry.isDisabled());
  recheck.resolve();
  await click(retry.and(page.locator(":enabled")));
  await page.getByText(/other-profile/).waitFor();
  await page.getByRole("alert").getByText(touch ? /It may still complete/ : /Cancel this confirmation/).waitFor();
  assert.equal(await profileInput.inputValue(), "corrected");
  assert(await btn("Enable reviews").nth(1).isDisabled());
  await profileInput.press("Enter");
  await click(btn(touch ? "Close" : "Cancel"));
  await disable.waitFor();
  assert.deepEqual(writes.splice(0), [
    { profile: "corrected", expected_revision: "c".repeat(64), reason: "Enable reviews" },
  ]);

  // Success must release the original action without a manual close or refresh.
  await page.route("**/7/disable", r => {
    writes.push(r.request().postDataJSON());
    Object.assign(repository, { enabled: false, revision: "e".repeat(64) });
    return r.fulfill({ json: repository });
  }, { times: 1 });
  await click(disable);
  await click(disable.nth(1).and(page.locator(":enabled")));
  await btn("Enable reviews").waitFor();
  assert.deepEqual(writes.splice(0), [{ reason: "Disable reviews", expected_revision: "d".repeat(64) }]);
};
