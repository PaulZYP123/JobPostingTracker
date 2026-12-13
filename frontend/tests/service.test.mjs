import test from "node:test";
import assert from "node:assert/strict";
import { mock as api } from "../src/services/mock.ts";
import { Expired, validUrl } from "../src/services/types.ts";
const storage = new Map();
Object.defineProperty(globalThis, "localStorage", {
  value: {
    getItem: (key) => storage.get(key),
    setItem: (key, value) => storage.set(key, value),
  },
});
test.beforeEach(async () => {
  storage.clear();
  await api.google();
});
const search = (q) => api.search(q, new AbortController().signal);
test("authentication, session expiration and persisted subscriptions", async () => {
  await api.subscribe("apple");
  await api.logout();
  assert.equal(await api.current(), null);
  await assert.rejects(api.unsubscribe("apple"), Expired);
  await api.google();
  assert.ok((await api.subscriptions()).some((c) => c.id === "apple"));
});
test("substring search, subscription exclusion, idempotence and cancellation", async () => {
  for (const q of ["  APple ", "app", "ppl", "ple"])
    assert.equal((await search(q))[0].id, "apple");
  await api.subscribe("apple");
  await api.subscribe("apple");
  assert.equal((await api.subscriptions()).length, 4);
  assert.equal((await search("apple")).length, 0);
  assert.ok(!(await api.discover()).some((c) => c.id === "apple"));
  await api.unsubscribe("apple");
  assert.equal((await search("apple")).length, 1);
  const ctl = new AbortController(),
    pending = api.search("a", ctl.signal);
  ctl.abort();
  await assert.rejects(pending, { name: "AbortError" });
});
test("new and duplicate discovery, failures, expiration, and stalled task", async () => {
  const jobs = await Promise.all(
    ["New Co", "Apple", "Fail", "Expired", "Timeout", "Manual"].map((name) =>
      api.submit(
        name,
        name === "Manual" ? "https://example.org/jobs" : undefined,
      ),
    ),
  );
  const [fresh, match, fail, expired, timeout, manual] = jobs.map((j) => j.id);
  await assert.rejects(api.confirm(fresh), /pending/);
  await new Promise((r) => setTimeout(r, 2000));
  assert.equal((await api.result(match)).existingId, "apple");
  assert.equal((await api.confirm(match)).id, "apple");
  assert.equal((await search("New Co")).length, 0);
  const c = await api.confirm(fresh);
  assert.equal((await api.confirm(fresh)).id, c.id);
  assert.equal(await api.status(fresh), "Completed");
  assert.equal((await api.result(manual)).url, "https://example.org/jobs");
  await assert.rejects(api.confirm(fail), /failed/);
  await assert.rejects(api.status(expired), /expired/);
  assert.equal(await api.status(timeout), "Processing");
  assert.equal(validUrl("javascript:alert(1)"), false);
});
