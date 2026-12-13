import assert from "node:assert/strict"
import test from "node:test"
import { attentionReason, coverageRows } from "../src/lib/review-coverage.ts"

test("coverage flags and status use the same rule", () => {
  for (const [field, reason] of [
    ["unread", "Partial"],
    ["unverified", "Partial"],
    ["critique_timeouts_or_errors", "Missed critique"],
    ["degraded", "Degraded"],
    ["degraded_system", "Degraded"],
    ["total_signals", "Missed signal"],
  ]) {
    const row = { pr_number: 4, diagnostics: { [field]: 1 } }
    assert.equal(attentionReason(row), reason)
    assert.deepEqual(coverageRows([row], true), { count: 1, visible: [row] })
  }
  assert.equal(attentionReason({ error: "provider failed" }), "provider failed")
  assert.equal(attentionReason({ skipped_reason: "budget" }), "budget")
  assert.equal(attentionReason({ blocked_writes: 1 }), "Write blocked")
})

test("both variants stay visible and each PR is counted once", () => {
  const rows = [
    {
      pr_number: 1,
      variant: "A",
      diagnostics: { total_signals: 2, detected_signals: 2 },
    },
    {
      pr_number: 1,
      variant: "B",
      diagnostics: { total_signals: 2, detected_signals: 1 },
    },
    { pr_number: 2, variant: "A", error: "error" },
    { pr_number: 2, variant: "B", skipped_reason: "skipped" },
    { pr_number: 3, variant: "A" },
    { pr_number: 4, variant: "A", diagnostics: {} },
  ]
  assert.deepEqual(coverageRows(rows, true), {
    count: 2,
    visible: rows.slice(0, 4),
  })
  assert.deepEqual(coverageRows(rows, false), { count: 2, visible: rows })
  assert.deepEqual(coverageRows([], true), { count: 0, visible: [] })
})
