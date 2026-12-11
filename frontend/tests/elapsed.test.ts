import assert from "node:assert/strict";
import test from "node:test";
import { elapsedAt, elapsedSampledAt, formatDuration, isElapsedRunning, rememberElapsedSamples } from "../src/elapsed.ts";

test("active elapsed time advances without a new SSE event or API snapshot", () => {
  assert.equal(elapsedAt(152.3, true, 1000, 6000), 157.3);
});

test("background tab catches up from monotonic time instead of interval count", () => {
  assert.equal(elapsedAt(10, true, 1000, 121000), 130);
});

test("completed, blocked, paused and waiting approval timers stay frozen", () => {
  for (const status of ["SUCCEEDED", "BLOCKED", "FAILED", "CANCELLED", "PAUSED", "WAITING_APPROVAL"]) {
    assert.equal(elapsedAt(15, isElapsedRunning({ status }), 1000, 9000), 15);
  }
});

test("missing start does not fabricate a duration and refreshed snapshot is authoritative", () => {
  assert.equal(elapsedAt(null, true, 1000, 9000), null);
  assert.equal(elapsedAt(16, false, 9000, 20000), 16);
  assert.equal(elapsedAt(30, true, 20000, 19000), 30);
});

test("minute rounding never renders 1m60s", () => {
  assert.equal(formatDuration(119.9), "2m0s");
  assert.equal(formatDuration(null), "-");
});

test("opening a panel later preserves API receipt time for tasks and nested attempts", () => {
  const attempt = { elapsed_seconds: 10 };
  const task = { elapsed_seconds: 10, nodes: [{ attempts: [attempt] }] };
  rememberElapsedSamples([task], 1000);
  assert.equal(elapsedAt(task.elapsed_seconds, true, elapsedSampledAt(task), 7000), 16);
  assert.equal(elapsedAt(attempt.elapsed_seconds, true, elapsedSampledAt(attempt), 7000), 16);
});
