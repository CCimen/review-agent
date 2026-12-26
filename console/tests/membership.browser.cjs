const assert = require("node:assert/strict");
const { asOwner } = require("./admin.browser.cjs");

const member = { user_id: "peer", email: "peer@example.test", role: "viewer", active: true };

// An access denial must take effect before the next periodic refresh.
exports.revocation = async function verifyMembershipRevocation({ page, touch }) {
  const { btn, click, data, owner, selectLast, team } = await asOwner(page, touch);
  owner.role = "member";
  data["/api/teams/1/members"] = { items: [member], next_offset: null };
  await page.goto("/teams/1?team_id=1&tab=members");
  await btn("Viewer").waitFor();
  if (touch) {
    await click(btn("Remove member"));
  } else {
    await click(btn("Viewer"));
    await selectLast(page.getByRole("combobox", { name: /^Team role/ }), /^Maintainer/);
  }
  const access = Promise.withResolvers();
  await page.route("**/api/teams/1", route => access.promise.then(() =>
    route.fulfill({ status: 404, json: {} })));
  const target = touch ? "/api/teams/1/members/peer/remove" : "/api/teams/1/members";
  await page.route(url => url.pathname === target, route =>
    route.request().method() === (touch ? "POST" : "PUT")
      ? route.fulfill({ status: 404, json: {} })
      : route.fallback());
  await click(touch ? btn("Remove member").last() : btn("Save membership"));
  await page.getByText("Checking team access…").waitFor();
  assert.equal(await btn("Remove member").count(), 0);
  assert(!(await page.locator("body").innerText()).includes(member.email));
  data["/api/teams"] = { items: [], total: 0 };
  access.resolve();
  await page.getByText("Team access is unavailable", { exact: true }).waitFor();
  assert(!(await page.title()).includes(team.name));
  await returnToDirectory(page, click);
};

async function returnToDirectory(page, click) {
  await click(page.getByRole("link", { name: "Choose an available team" }));
  await page.getByRole("heading", { name: "Teams", exact: true }).waitFor();
  assert.equal(new URL(page.url()).searchParams.has("team_id"), false);
}

// Outside a team detail page the selection comes from the query string.
exports.deniedHistory = async function verifyDeniedHistory({ page, touch }) {
  const { click, data, owner } = await asOwner(page, touch);
  owner.role = "member";
  const loaded = Promise.withResolvers();
  await page.route("**/api/teams/1", route => loaded.promise.then(() =>
    route.fulfill({ status: 404, json: {} })));
  const selector = page.waitForResponse("**/api/teams?limit=100");
  await page.goto("/history?team_id=1");
  await selector;
  data["/api/teams"] = { items: [], total: 0 };
  loaded.resolve();
  await returnToDirectory(page, click);
};

// A rejected removal can mean the target disappeared while the actor still has access.
exports.missingTarget = async function verifyMissingTarget({ page, touch }) {
  const { btn, click, data, selectLast } = await asOwner(page, touch);
  const members = "/api/teams/1/members";
  data[members] = { items: [member], next_offset: null };
  await page.goto("/teams/1?team_id=1&tab=members");
  await click(btn("Edit details"));
  const description = page.getByRole("textbox", { name: "Description", exact: true });
  await description.fill("Unsaved team description");
  await click(btn("Viewer"));
  await click(btn("Remove member"));

  let writes = 0;
  let offline = touch;
  await page.route(members + "/peer/remove", route => {
    writes++;
    data[members].items = [];
    return route.fulfill({ status: 404, json: {} });
  });
  await page.route(url => url.pathname === members, route =>
    offline ? route.abort() : route.fallback());
  await click(btn("Remove member").last());
  if (touch) {
    await btn("Retry access check").waitFor({ timeout: 4000 });
    assert.equal(await btn("Remove member").count(), 0);
    offline = false;
    await click(btn("Retry access check"));
  }
  await page.getByText("No members yet", { exact: true }).waitFor({ timeout: 4000 });
  assert.equal(await btn("Remove member").count(), 0);
  assert.equal(await page.getByRole("textbox", { name: /^Account email/ }).inputValue(), "");
  assert.equal(await description.inputValue(), "Unsaved team description");
  assert.equal(writes, 1);
  await page.getByRole("textbox", { name: /^Account email/ }).fill(member.email);
  await selectLast(page.getByRole("combobox", { name: /^Team role/ }), /^Maintainer/);
  await click(btn("Save membership"));
  await page.getByText("Membership saved.").waitFor();
  assert.equal(await page.getByRole("alert").count(), 0);
};
