const assert = require("node:assert/strict");
const { asOwner } = require("./admin.browser.cjs");

module.exports = async function verifyFindings({ page, touch }) {
  const { btn, click, selectLast, data } = await asOwner(page, touch);
  const writes = [];
  data["/api/findings/abcdef12"] = {
    finding: { title: "Check totals", occurrence_id: 7 }, can_decide: true, decisions: [
      { id: 2, decision: "reopen", expires_at: null },
      { id: 1, decision: "duplicate", expires_at: "2030-07-07T10:00:00Z" },
    ],
  };
  const decisions = "**/api/findings/abcdef12/decisions";
  await page.route(decisions, route => {
    writes.push(route.request().postDataJSON());
    return route.fulfill({ json: {} });
  });

  await page.goto("/findings/abcdef12?repository=example/api&occurrence_id=7");
  const days = page.getByRole("spinbutton", { name: /Valid for/ });
  const savedDecision = page.getByText("Decision recorded.", { exact: true });
  const confirm = btn("Confirm decision");
  assert.equal(await days.inputValue(), "180");
  const expiry = page.getByText(/^Expiry · /);
  assert.equal(await expiry.count(), 1);
  assert.match(await expiry.innerText(), /2030/);
  await days.fill("3651");
  await days.press("Tab");
  assert(await confirm.isDisabled());
  await days.fill("7");
  await page.route(decisions, r => r.abort("internetdisconnected"), { times: 1 });
  await page.context().setOffline(true);
  await page.waitForFunction(() => !navigator.onLine);
  await click(confirm);
  await page.getByText("Decision failed.", { exact: true }).waitFor();
  await page.context().setOffline(false);
  await page.waitForFunction(() => navigator.onLine);
  assert.equal(writes.length, 0);

  const decision = page.getByRole("combobox", { name: "Decision" });
  const held = Promise.withResolvers();
  await page.route(decisions, r => held.promise.then(() => r.fallback()), { times: 1 });
  const sending = page.waitForRequest(decisions);
  await click(confirm);
  await sending;
  await page.getByRole("combobox", { name: "Decision", disabled: true }).waitFor();
  assert(!(await days.isEditable()));
  await days.evaluate(input => input.form.requestSubmit());
  held.resolve();
  await savedDecision.waitFor();
  assert.equal(writes.length, 1);
  await days.fill("3651");
  await days.press("Tab");
  assert(await confirm.isDisabled());
  await selectLast(decision, /^reopen$/);
  await days.waitFor({ state: "hidden" });
  assert(await confirm.isEnabled());
  await click(confirm);
  await savedDecision.waitFor();
  assert.deepEqual(writes.map(w => w.decision), ["false_positive", "reopen"]);
  assert.equal(writes[0].expires_days, 7);
  assert(!("expires_days" in writes[1]));
};
