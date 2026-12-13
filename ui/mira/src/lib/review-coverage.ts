import type { BacktestResult } from "./api/quality"

export function attentionReason(r: BacktestResult) {
  const d = r.diagnostics
  if (r.error || r.skipped_reason) return r.error || r.skipped_reason
  if (r.blocked_writes) return "Write blocked"
  if (d?.unread || d?.unverified) return "Partial"
  if (d?.critique_timeouts_or_errors) return "Missed critique"
  if (d?.degraded || d?.degraded_system) return "Degraded"
  if ((d?.detected_signals ?? 0) < (d?.total_signals ?? 0))
    return "Missed signal"
  return ""
}

export function coverageRows(
  results: BacktestResult[],
  attentionOnly: boolean
) {
  const flagged = new Set(
    results.filter(attentionReason).map((r) => r.pr_number)
  )
  // Keep both variants visible if either side merits inspection.
  return {
    count: flagged.size,
    visible: attentionOnly
      ? results.filter((r) => flagged.has(r.pr_number))
      : results,
  }
}
