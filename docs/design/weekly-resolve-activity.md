# Weekly public MCP resolve activity

Accepted in [#568](https://github.com/lbliii/orrery/issues/568) for [#550](https://github.com/lbliii/orrery/issues/550) under [#545](https://github.com/lbliii/orrery/issues/545).

Planet diameter can show how often this host resolved a public Star on its advertised
MCP endpoint. A cool halo can show a rise over the preceding week. Resolve is the
event the host can observe. Publisher-direct calls and receipt-backed usage are
separate signals, and anonymous MCP traffic provides no basis for counting unique
callers. Activity is independent of discovery ranking, pricing, trust, and promotion.
See [ADR 0004](../adr/0004-publisher-direct-call.md), [ADR 0005](../adr/0005-discovery-and-dual-trust.md),
and [ADR 0012](../adr/0012-opt-in-listing.md).

## Eligible event and public history

- Count one successful `resolve_name` completion on the advertised `/mcp` transport
  with status `resolved`, `kind=star`, and current public catalog eligibility under
  [#554](https://github.com/lbliii/orrery/issues/554). Use the returned canonical name.
  Supported pins and bare names count toward the same record. A pin mismatch remains a miss.
- Exclude denied and authorized private results, missing names, constellations,
  pending or rejected records, `/mcp/dogfood`, startup smoke checks, HTTP resolve,
  previews, Gaze, browsing, publisher calls, and receipt verification. Scope the hook
  to the advertised transport even though the demo uses the same resolver.
- Check eligibility and publication identity at write and at projection. A continuous
  public listing has one publication generation. Delisting, changing to private,
  renaming, or reusing a qualified name ends its generation. Invalidate outstanding
  writes for that generation, omit activity immediately, and purge its name and
  counters from both stores. A relisted or renamed Star starts a fresh generation at
  publication. A routine digest update during continuous publication keeps its history.
  Activity-bearing responses use `Cache-Control: no-store`. Recheck the live catalog
  on each response and fetch it again when restoring a view from browser history.

## UTC windows and coverage

- Let `D` be the current UTC date. Recent covers `[D−7, D)`. Previous covers
  `[D−14, D−7)`. Bucket by successful handler completion on the host's UTC clock.
  Current-day events stay out until the day closes and is certified.
- A day counts only when the deployment can establish continuous reporting.
  Track the period each worker served traffic and its last completed minute
  in the shared store. Record a minute as complete only when
  all increments through that minute have succeeded. A graceful shutdown
  flushes the final interval. A restart can preserve coverage if both serving
  intervals are accounted for.
- Allow five minutes after midnight for final writes. Missing workers, gaps in
  serving coverage, failed or uncertain writes, lost counters or clock resets
  invalidate the affected day. Mark an uncertain interval as soon as it is
  detected and never revise closed days. A deployment without a reliable list
  of serving workers leaves activity disabled.
- A complete day with continuous public eligibility for the entire day and a
  certified empty counter means zero. Insufficient public or measurement history means
  unknown. A failed or missing day inside expected history means a coverage gap.
  Represent these states explicitly and calculate the comparison only when all 14
  days are complete for the same generation. Never fill missing days with zero.

## Storage, release thresholds and failure

- Use shared Redis with a separate versioned key space for this rollup, a bounded
  timeout, and atomic increments across workers. Store per UTC day the coverage
  evidence and aggregate count per canonical public Star and generation. Commit
  counts before coverage and keep the day's certified counters and certificate in
  the same key so eviction cannot turn missing counts into zero. Expire day data
  32 days after that UTC day ends. Bound coverage data to the serving worker set and
  counter fields to the eligible catalog. Store no caller data, request IDs, raw
  arguments, private names, or receipts. Never backfill from older vitals or logs.
- Keep resolve responses and status independent of the telemetry path. Disable
  automatic increment retries on ambiguous failures. Distinct successful requests,
  including client retries, can count again. Redis unavailable, instrumentation
  disabled, a partial rollout, or an unprovable interval yields no comparison.
  An independent presentation switch selects Identity only as the fallback.
- Release a weekly total only when it is zero or at least three. A suppressed
  recent value also hides the diameter change. If either total is unavailable,
  hide the delta and halo. Release no daily counts or caller details. The
  threshold limits disclosure of small totals but cannot prevent inference
  from overlapping weeks.
- Count admitted requests under existing traffic limits. Repeats can inflate
  interest. Cap visual size at 100 weekly resolves. Quarantine a Star and day
  for confirmed artificial traffic and withhold affected totals until the day
  leaves the window. On counter overflow mark the day incomplete. These
  controls never change resolution or discovery order.
- Keep `GET /api/sky/vitals` field names, scalar counters, and no-store response.
  Preserve the optional `activity.top_resolved_7d` array shape, rolling seven-day
  window, cap of five, and descending-count then name order. Discard the existing
  raw-argument history at cutover. Keep only canonical name, generation and time
  for eligible legacy events for up to seven days. Bound this history to 10,000
  events across the host. If it overflows, omit the optional array until the
  lost events expire. Filter by current eligibility before sorting. Omit totals under three and totals affected
  by overflow or quarantine. The array supplies no evidence of complete days.
  Show weekly comparisons only on the site.

## Presentation and acceptance

Keep the assigned planet shape and surface stable across activity modes. Use
equal sizes without halos in **Identity only** mode or when the recent total
is unavailable. After seven complete public days, **Weekly interest** uses
a diameter of `24 + 40 × min(1, ln(1 + recent) / ln(101))` CSS pixels,
rounded to the nearest pixel. Keep hit targets independent of the diameter.

Print the current total and, after 14 complete public days, the prior total
and signed difference in accessible text. Label these as public MCP resolves
on this host. Show a cool halo only when the displayed delta is positive.
Keep project order and alphabetical defaults.
An explicit activity sort compares recent totals or signed gain across all matches
before paging, puts unavailable comparisons last, and breaks ties by qualified name.

| Previous → recent | Expected result |
| --- | --- |
| 30 → 42 | 57 px, +12, cool halo |
| 100 → 90 | 63 px, −10, no halo |
| 0 → 3 | 36 px, +3, cool halo |
| Unknown → 42 | 57 px after 7 complete days, no delta or halo |
| 0 → 0 | 24 px, 0, no halo |
| 30 → 2 | Equal-size fallback, comparison suppressed |
| 30 → 200 | 64 px, +170, cool halo |
| Gap in recent week | Equal-size fallback, coverage gap |
| Public → private → public | No activity while private. A new generation needs 7 full days for size and 14 for change. |

Require integration tests for both MCP transports, midnight and delayed commits,
empty days, missing coverage, concurrent writes and restarts, failure without a
resolve response change, and delisting with an in-flight write. Require browser
checks for stable identity, legible text without color, feature-off navigation,
and an activity sort that brings a high-gain result forward from a later page.
The storage and presentation leaves are [#562](https://github.com/lbliii/orrery/issues/562)
and [#563](https://github.com/lbliii/orrery/issues/563).
