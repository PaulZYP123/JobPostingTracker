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

test("gateway scopes lists, checks session, CSRF, idempotency, deletes by subscription ID", async (t) => {
  const api = createBackend("/gateway/api/v1", "test-client-id");
  let uid = "u1";
  const writes = [];
  const idemKeys = [];
  t.mock.method(globalThis, "fetch", async (url, init) => {
    const path = url.pathname.replace("/gateway/api/v1", "");
    if (init.method) {
      assert.equal(init.headers["X-CSRFToken"], "token");
      assert.ok(init.headers["X-Idempotency-Key"]);
      idemKeys.push(init.headers["X-Idempotency-Key"]);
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
    if (path === "/auth/csrf")
      return Response.json({ csrf_token: "token", nonce: "nonce-1" });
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
  assert.notEqual(idemKeys[0], idemKeys[1]);
});

test("google sign-in, retryable write idempotency, and discovery workflow", async (t) => {
  const api = createBackend("/api/v1", "google-client-id");
  let authed = false;
  let postAttempts = 0;
  const seenKeys = [];
  t.mock.method(globalThis, "fetch", async (url, init) => {
    const path = url.pathname.replace("/api/v1", "");
    if (path === "/auth/csrf")
      return Response.json({ csrf_token: "csrf-1", nonce: "nonce-1" });
    if (path === "/auth/session" && init.method === "POST") {
      assert.equal(init.headers["X-CSRFToken"], "csrf-1");
      assert.deepEqual(JSON.parse(init.body), { credential: "google-id-jwt" });
      authed = true;
      return Response.json({
        authenticated: true,
        user_id: "u1",
        email: "user@example.org",
      });
    }
    if (path === "/auth/session" && !init.method) {
      return Response.json(
        authed
          ? { authenticated: true, user_id: "u1", email: "user@example.org" }
          : { authenticated: false, user_id: null, email: null },
      );
    }
    if (path === "/discovery/tasks" && init.method === "POST") {
      seenKeys.push(init.headers["X-Idempotency-Key"]);
      postAttempts += 1;
      if (postAttempts === 1) {
        return new Response(
          JSON.stringify({
            detail: "Redis unavailable",
            error_code: "stream_broker_unavailable",
            retryable: true,
          }),
          {
            status: 503,
            headers: {
              "content-type": "application/json",
              "X-Retryable": "true",
              "Retry-After": "0",
            },
          },
        );
      }
      return Response.json(
        { id: "disc_1", name: "Northwind", status: "Queued" },
        { status: 202 },
      );
    }
    if (path === "/discovery/tasks/disc_1" && !init.method) {
      return Response.json({
        id: "disc_1",
        name: "Northwind",
        status: "Awaiting confirmation",
        review: {
          name: "Northwind",
          url: "https://northwind.example.org/careers",
          existing_id: null,
        },
      });
    }
    if (path === "/discovery/tasks/disc_1/confirm" && init.method === "POST") {
      return Response.json({
        id: "northwind",
        name: "Northwind",
        career_url: "https://northwind.example.org/careers",
        is_active: true,
      });
    }
    if (path === "/subscriptions") return Response.json([]);
    throw Error("Unexpected path: " + path);
  });

  const challenge = await api.authChallenge();
  assert.deepEqual(challenge, { csrfToken: "csrf-1", nonce: "nonce-1" });
  await api.google("google-id-jwt");
  assert.equal((await api.current())?.id, "u1");

  const task = await api.submit("Northwind");
  assert.equal(task.id, "disc_1");
  assert.equal(postAttempts, 2);
  assert.equal(seenKeys[0], seenKeys[1]);

  assert.equal(await api.status("disc_1"), "Awaiting confirmation");
  const review = await api.result("disc_1");
  assert.equal(review.url, "https://northwind.example.org/careers");
  const confirmed = await api.confirm("disc_1");
  assert.equal(confirmed.id, "northwind");
});

test("restore shows the account before subscriptions and filters a fast catalog", async (t) => {
  const api = createBackend("/api/v1");
  const paths = [];
  const pending = Promise.withResolvers();
  const shown = Promise.withResolvers();
  t.mock.method(globalThis, "fetch", async (url) => {
    paths.push(url.pathname);
    if (url.pathname.endsWith("/companies")) return Response.json([company]);
    if (url.pathname.endsWith("/subscriptions")) return pending.promise;
    return Response.json({ authenticated: true, user_id: "u1", email: "a@example.org" });
  });
  const result = api.restore(shown.resolve);
  assert.deepEqual(paths, ["/api/v1/auth/session", "/api/v1/companies"]);
  assert.equal((await shown.promise).id, "u1");
  pending.resolve(Response.json([subscription]));
  const lists = await result;
  assert.equal(lists.mine.length, 1);
  assert.deepEqual(lists.others, []);
  assert.equal(paths.length, 3);
});

test("email alert preferences use the signed-in profile and protected PATCH", async (t) => {
  const api = createBackend("/gateway/api/v1");
  let enabled = true;
  t.mock.method(globalThis, "fetch", async (url, init) => {
    if (url.pathname.endsWith("/auth/session"))
      return Response.json({ authenticated: true, user_id: "u1", email: "a@example.org" });
    if (url.pathname.endsWith("/auth/csrf")) return Response.json({ csrf_token: "csrf" });
    assert.equal(url.pathname, "/gateway/api/v1/users/u1");
    if (init.method) {
      assert.equal(init.method, "PATCH");
      assert.equal(init.headers["X-CSRFToken"], "csrf");
      enabled = JSON.parse(init.body).notification_turned_on;
    }
    return Response.json({ notification_turned_on: enabled });
  });
  await api.current();
  assert.equal(await api.alerts(), true);
  assert.equal(await api.alerts(false), false);
  assert.equal(await api.alerts(true), true);
});
