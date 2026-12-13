import assert from "node:assert/strict";
import { test } from "node:test";
import { DAY, HOUR, quota } from "./quota.mjs";

test("three pauses, a restricted day, then full quota", () => {
  const state = {};
  let time = 1000;
  for (let block = 0; block < 3; block++) {
    for (let download = 0; download < 5; download++) assert.equal(quota(state, time++, true), 0);
    assert.equal(quota(state, time), time - 1 + HOUR);
    time += HOUR - 1;
  }
  assert.equal(quota(state, time, true), 0);
  assert.equal(quota(state, time + 1), time + HOUR);
  assert.equal(quota(state, time + DAY, true), 0);
  assert.equal(state.blocks, 0);
});

test("incomplete sequence expires and old starts leave the rolling window", () => {
  const state = {};
  for (let i = 0; i < 5; i++) quota(state, 100 + i, true);
  quota(state, 104 + DAY, true);
  assert.equal(state.blocks, 0);
  quota(state, 104 + DAY + HOUR, true);
  assert.equal(state.starts.length, 1);
});
