const test = require("node:test");
const assert = require("node:assert");
const say = require("../../build/uploadarr/static/upload-messages.js");

test("the app's own reason is shown as is", () => {
  assert.strictEqual(say.explainStatus(422, { ok: false, error: "This is not a valid media file." }),
    "This is not a valid media file.");
  assert.strictEqual(say.explainStatus(413, { error: "The file is larger than the limit." }),
    "The file is larger than the limit.");
});

test("a dropped connection names sign-in expiry and the server restarting", () => {
  const text = say.explainStatus(0, null);
  assert.match(text, /connection dropped/);
  assert.match(text, /sign-in may have expired/);
  assert.match(text, /reload the page/i);
});

test("401 says the sign-in expired", () => {
  assert.match(say.explainStatus(401, {}), /sign-in has expired/);
});

test("a 403 with no body from the proxy asks about access", () => {
  assert.match(say.explainStatus(403, null), /access was denied/);
});

test("a success status without the app's JSON means a login page answered", () => {
  assert.match(say.explainStatus(200, {}), /did not come from Uploadarr/);
});

test("413 without a body blames the size limit, 502 to 504 the server being down", () => {
  assert.match(say.explainStatus(413, null), /too large/);
  for (const status of [502, 503, 504]) assert.match(say.explainStatus(status, null), /unavailable, or restarting/);
});

test("other statuses are named and never blank", () => {
  assert.match(say.explainStatus(500, null), /server hit an error \(500\)/);
  assert.match(say.explainStatus(418, null), /status 418/);
  for (const status of [0, 200, 400, 401, 403, 404, 413, 418, 500, 502, 504]) {
    assert.ok(say.explainStatus(status, null).length > 10, String(status));
  }
});

test("each session state has its own message", () => {
  assert.match(say.explainSession("expired"), /sign in again/);
  assert.match(say.explainSession("forbidden"), /users group/);
  assert.match(say.explainSession("server"), /restarting/);
  assert.match(say.explainSession("unreachable"), /VPN or network/);
  assert.strictEqual(say.explainSession("ok"), "");
});
