import assert from "node:assert/strict";
import { test } from "node:test";
import { LEASE, transition } from "./account.mjs";
import { DAY } from "./quota.mjs";

function fixture(entries = []) {
  const map = new Map(entries);
  const storage = { get: key => map.get(key), put: (key, value) => map.set(key, value), delete: key => map.delete(key) };
  return { map, run: (now, action, id, token, options) => transition(storage, now, action, id, token, options) };
}

test("completing a second transfer preserves the first receipt and does not recount its resume", () => {
  const { map, run } = fixture();
  run(1, "reserve", "a", "one");
  run(2, "start", "a", "one", { etag: '"a"' });
  run(3, "release", "a", "one");
  run(4, "reserve", "b", "two");
  run(5, "start", "b", "two", { etag: '"b"' });
  run(6, "finish", "b", "two", { offset: 0, length: 100, size: 100, closed: true });
  assert.deepEqual(run(7, "reserve", "b", "three", { resume: true }), { error: 404 });
  assert.deepEqual(run(7, "reserve", "a", "three", { resume: true, etag: '"changed"' }), { error: 404 });
  assert.deepEqual(run(7, "reserve", "a", "three", { resume: true, etag: '"a"' }), { ok: true });
  run(8, "start", "a", "three", { etag: '"a"' });
  assert.deepEqual(map.get("quota").starts, [2, 5]);
  assert.equal(map.get("receipts").a.until, DAY + 2);
});

test("an expired lease cannot resume sending or release a newer transfer", () => {
  const { map, run } = fixture();
  assert.deepEqual(run(1, "reserve", "a", "one"), { ok: true });
  assert.deepEqual(run(2, "reserve", "b", "two"), { retry: 1 + LEASE });
  assert.deepEqual(run(1 + LEASE, "reserve", "b", "two"), { ok: true });
  assert.deepEqual(run(2 + LEASE, "renew", "a", "one"), { error: 409 });
  assert.deepEqual(run(2 + LEASE, "release", "a", "one"), { error: 409 });
  assert.equal(map.get("active").id, "b");
  run(3 + LEASE, "start", "b", "two");
  run(4 + LEASE, "start", "b", "two");
  assert.equal(map.get("quota").starts.length, 1);
});

test("existing receipts survive migration and expired ones are pruned", () => {
  const legacy = { id: "old", until: 500, complete: false };
  const { map, run } = fixture([["receipt", legacy]]);
  assert.deepEqual(run(100, "reserve", "old", "one", true), { ok: true });
  run(101, "start", "old", "one");
  run(102, "release", "old", "one");
  assert.equal(map.get("receipt"), undefined);
  assert.equal(map.get("receipts").old.until, 500);
  run(501, "reserve", "new", "two");
  run(502, "start", "new", "two");
  assert.equal(map.get("receipts").old, undefined);
});

test("a transfer stays resumable until its byte ranges cover the whole ZIP", () => {
  const { map, run } = fixture();
  run(1, "reserve", "a", "one");
  run(2, "start", "a", "one");
  run(3, "finish", "a", "one", { offset: 80, length: 20, size: 100, closed: true });
  assert.deepEqual(run(4, "reserve", "a", "two", { resume: true, offset: 0 }), { ok: true });
  run(5, "start", "a", "two");
  run(6, "finish", "a", "two", { offset: 0, length: 30, size: 100, closed: false });
  assert.deepEqual(run(7, "reserve", "a", "three", { resume: true, offset: 30 }), { ok: true });
  run(8, "start", "a", "three");
  run(9, "finish", "a", "three", { offset: 30, length: 50, size: 100, closed: true });
  assert.deepEqual(run(10, "reserve", "a", "four", { resume: true, offset: 30 }), { error: 404 });
  assert.deepEqual(map.get("quota").starts, [2]);
});
