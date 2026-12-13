import test from "node:test";
import assert from "node:assert/strict";
import { createBackend } from "../src/services/backend.ts";
import { Expired } from "../src/services/types.ts";

globalThis.location = { origin: "https://example.test" };
const company = {
  id: "abc",
  name: "ABC",
  career_url: "https://example.org/jobs",
  is_active: true,
};
const subscription = {
  ...company,
  id: "sub-2",
  company_id: "abc",
  company_name: "ABC",
  user_id: "u1",
};

test("catalog mode only reads active companies and encodes searches", async (t) => {
  const api = createBackend();
  t.mock.method(globalThis, "fetch", async (url, init) => {
    assert.equal(url.pathname, "/api/v1/companies");
    assert.equal(url.searchParams.get("q"), "a & b");
    assert.equal(init.method, undefined);
    return Response.json([
      company,
      { ...company, career_url: "javascript:alert(1)" },
    ]);
  });
  assert.equal(await api.current(), null);
  assert.equal((await api.search("a & b")).length, 1);
  await assert.rejects(api.subscribe("abc"), /unavailable/);
});

test("gateway scopes lists, checks session and CSRF, deletes by subscription ID", async (t) => {
  const api = createBackend("/gateway/api/v1");
  let uid = "u1";
  const writes = [];
  t.mock.method(globalThis, "fetch", async (url, init) => {
    const path = url.pathname.replace("/gateway/api/v1", "");
    if (init.method) {
      assert.equal(init.headers["X-CSRFToken"], "token");
      writes.push([init.method, path]);
      if (init.body)
        assert.deepEqual(JSON.parse(init.body), {
          user_id: "u1",
          company_id: "abc",
        });
      return Response.json(subscription);
    }
    if (path === "/auth/session")
      return Response.json({
        authenticated: true,
        user_id: uid,
        email: "a@example.org",
      });
    if (path === "/auth/csrf") return Response.json({ csrf_token: "token" });
    if (path === "/companies") return Response.json([company]);
    assert.equal(url.searchParams.get("user_id"), uid);
    return Response.json([subscription, { ...subscription, user_id: "other" }]);
  });
  await api.current();
  assert.equal((await api.subscriptions()).length, 1);
  assert.deepEqual(await api.discover(), []);
  await api.unsubscribe("abc");
  assert.equal((await api.discover()).length, 1);
  await api.subscribe("abc");
  uid = "u2";
  await assert.rejects(api.unsubscribe("abc"), Expired);
  assert.deepEqual(writes, [
    ["DELETE", "/subscriptions/sub-2"],
    ["POST", "/subscriptions"],
  ]);
});
