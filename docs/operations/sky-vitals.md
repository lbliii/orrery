# Sky vitals persistence

Public sky vitals (`GET /api/sky/vitals`, homepage strip) use an in-process
`SkyVitalsStore` by default. Redis can preserve aggregate activity counters
across restarts.

## Environment

| Variable | Effect |
| --- | --- |
| unset / empty `REDIS_URL` | In-process only, counters reset on restart |
| `REDIS_URL` set | Aggregate counters persist under `orrery:sky-vitals:` |

Use the same Redis instance as managed runs when both are enabled on a host.
There is no SQLite or disk fallback.

## Redis keys

| Key | Contents |
| --- | --- |
| `orrery:sky-vitals:state` | JSON blob containing rolling invocation, resolve and seal timestamps and the last invocation timestamp |

At startup the store replaces legacy snapshots containing lookup arguments with
aggregate counter state.

## Public activity

The response keeps its scalar fields, timestamps and `Cache-Control: no-store`.
The `resolves_24h` counter counts recorded `resolve_name` invocations, including
misses. The optional `activity.top_resolved_7d` field is omitted until eligible
public resolve events are available. See the [weekly resolve activity design](../design/weekly-resolve-activity.md).

## Operations

- With Redis configured, the rolling activity counters survive web process restarts.
- Delete `orrery:sky-vitals:state` to reset persisted vitals. Run queue keys use
  the separate `orrery:runs:*` prefix.

See the [sky vitals homepage design](../design/sky-vitals-homepage.md).

## Public resolve activity deployment

Activity recording defaults to off. Prepare all public MCP workers and project
publication writers in the same rollout. The default deployment has no
authoritative inventory of the workers serving public MCP traffic, including
during replacement. Leave recording off until the public ingress controller can
supply that evidence.

| Variable | Effect |
| --- | --- |
| `ORRERY_PUBLIC_RESOLVE_ACTIVITY=1` | Opt in to recording with the remaining settings configured |
| `REDIS_URL` | Shared Redis for all participating workers, with persistence and the `noeviction` policy |
| `DATABASE_URL` | Shared PostgreSQL database for the deployment plan, admissions and publication history |
| `ORRERY_ACTIVITY_DEPLOYMENT` | Unique ID for this web supervisor in the approved routing plan |
| `ORRERY_ACTIVITY_SERVING_EVIDENCE` | File in a private, writable directory local to this supervisor and its children |
| `ORRERY_ACTIVITY_WORKER` | Static ID reserved for a separately supervised, explicitly single-worker installation |

### Establish coverage

Use the production entry point `python app.py` and the pinned Pounce process
server. Give each replica a fresh deployment ID. Leave the static worker ID
unset. The managed jobs service plays no part in web admission.

Before routing, the operator must verify that **only** the listed web replicas
can receive public traffic. Include the old and new replicas during a rollout.
The database cannot discover a route that bypasses the controller. If the
routing inventory is uncertain, leave recording off.

From the deployment controller, call
`ServingController(database_url, deployment, path).plan(expected, revision=revision, records=records, expected_builtins=names, exclusive=True)`.
Supply the full mapping of deployment IDs to process counts, a consecutive
positive catalog revision, the complete public catalog and an independently
reviewed frozen set of built-in Star names. Use the same revision for an
identical retry. This operation persists the plan and returns the start of the
reporting period. Workers cannot create their own plan. Keep clocks synchronized.

Start each new supervisor within the 60-second startup window. It reserves
each slot before starting a child and observes live listeners every three
seconds. A replacement gets a fresh identity. Use a new deployment for a
reload or a change in worker count. During a handoff, check that the new
listeners are accounted for, stop routing to the old replica and let it drain.
Remove the old deployment in the next plan revision only after the parent
confirms every final checkpoint and process exit.

A crash, lost observation or ambiguous drain withholds results. Healthy
workers may continue counting. Restore exclusive routing and start a new
reporting period with a fresh plan and fresh processes after a loss of
coverage. Earlier events cannot fill the gap. If the controller is unavailable,
ordinary resolves still work.

### Local evidence

The controller publishes the file with an atomic rename before admitting a worker.
Its JSON contains the following fields. All times are UTC Unix epoch seconds.

- The process supervisor supplies `as_of` and `expires_at`. Readers reject
  future or expired snapshots and leases longer than 15 seconds. A snapshot
  with `coverage_verified` set to false cannot close a day or show totals.
- `reporting_since` is the beginning of verified deployment-wide reporting.
  Advance it when enabling after a partial rollout or an unrecoverable data loss.
- `workers` contains the IDs of the process incarnations currently allowed to
  serve the public MCP route. Use a new ID after each process restart.
- `closed_days` maps UTC midnight timestamps to the complete list of served
  intervals for that date. Each interval is `[worker_id, from, until]`, clipped
  to the day. Include overlapping workers, exact drain times and workers that
  served zero resolves. Supply a day's complete inventory during its five-minute
  closing period. A deployment that cannot account for all serving intervals
  withholds its certificate.
- `builtins` maps each eligible built-in canonical name to
  `[publication_generation, public_since]`. Keep the generation through ordinary
  digest updates. Assign a new opaque ID and timestamp after delisting,
  relocation, renaming or name reuse. Reviewed project Stars use their
  PostgreSQL publication history. Existing rows begin that history on a
  subsequent eligible publication or revalidation.

Run the process lifecycle hooks on every worker and keep the host clock
synchronized. The recorder advances a worker watermark only after its pending
completions have committed. The ingress inventory independently establishes
which intervals the worker needed to cover. Self-registration and traffic counts
alone supply neither a roster nor a certificate.

The `orrery:public-resolves:v1:` Redis namespace contains the UTC day hashes,
seven-day event history, overflow state and revoked generations. Preserve day
hashes through their configured 32-day retention window. The day hash holds the
aggregate counters, worker watermarks and certificate together. Investigate any
gap before adjusting deployment settings. Confirmed artificial traffic can be
quarantined with `ActivityStorage.quarantine` for the applicable UTC day and
generation. The projection withholds affected totals until they age out.

The top-five legacy field uses a rolling seven-day window with a 10,000-event
host cap. It omits suppressed counts and stays absent while overflow may affect
the window. The weekly projection uses two preceding seven-day UTC windows.
Neither projection reads historical lookup arguments.

## When a Star leaves the catalog

Public results recheck eligibility on every read. A removed Star disappears
from those results immediately. Every ten seconds, a worker checks the current
catalog and purges retired generations from Redis. The purge also blocks late
writes for the retired generation. This cleanup runs separately from the
publication transaction. If either store is unavailable, cleanup waits for
a successful check. A restored Star starts with a fresh generation.

### Weekly interest on List and Map

Set `ORRERY_SHOW_WEEKLY_INTEREST=1` to offer **Weekly interest** in the
public Stars catalog. The display switch defaults to off and is independent
of `ORRERY_PUBLIC_RESOLVE_ACTIVITY`. List and Map open in **Identity only**
unless the visitor chooses Weekly interest. Weekly resolves and Weekly gain
are explicit sorts. With recording off or incomplete coverage, no totals
are inferred. Responses from the opted-in catalog use `Cache-Control: no-store`
and history restoration reads the current public catalog again.
