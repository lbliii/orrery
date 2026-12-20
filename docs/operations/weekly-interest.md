# Weekly interest rollout

Weekly interest measures successful public Star resolutions on `/mcp`.
Recording and display have separate switches. Keep both off until the
corresponding rollout is approved. A healthy website alone cannot tell us
which workers handled public requests.

## Rehearse on the release candidate

Use the locked Python environment with PostgreSQL server tools, Redis and
a process-based Pounce host. Run from a clean checkout as an unprivileged user.

```sh
git rev-parse HEAD
git status --short
uv sync --frozen --group dev
export ORRERY_TEST_REDIS_REQUIRED=1
bash scripts/test-project-postgres.sh tests/test_activity_rollout.py \
  tests/test_activity_calendar.py tests/test_activity_coverage.py
```

The tests use local sockets, temporary signing keys and isolated stores.
The process test starts the same `python app.py` entry point as the web
service. It exercises public MCP traffic, a rolling handoff and a crash.
The calendar test advances a controlled clock across two weeks. It checks
that an idle worker with missing evidence can invalidate an otherwise
healthy day. The test compresses repeated polls only during quiet periods with unchanged
workers. Leases and checkpoints run normally around midnight. The simulation
supplies no live history.

## Before recording

1. Match the approved commit and image to the release that will serve
   requests. Save the previous working image and routing plan for rollback.
   Check `/health`, the public discovery document and normal resolution while
   recording is off. Never send synthetic resolves into a live count.
2. Inventory every route to the public MCP endpoint, including old replicas,
   replacement capacity and any canaries. Give each web supervisor a unique
   deployment ID. Confirm its process count independently. If the platform
   cannot guarantee that only the planned instances receive traffic, stop here.
3. Prepare the [web service settings](sky-vitals.md#public-resolve-activity-deployment).
   Use the same PostgreSQL database and durable Redis store across replicas.
   Check persistence and `noeviction`. Each supervisor needs its own private
   evidence directory, shared only with its children. Leave the jobs service
   unchanged. Verify that all project publication writers preserve eligibility
   and invalidate withdrawn generations.
4. On each candidate, with the deployment settings available, run the
   following read-only check. It can run before the first plan exists.

```sh
python -m scripts.check_activity_coverage --preflight
```

The check needs read access to PostgreSQL and Redis, including Redis
configuration and persistence health. It also checks that the evidence
directory is writable. A successful preflight reports `preflight` with
`coverage_verified` false. Confirm the release, routes, process counts,
catalog and rollback plan separately.

## Start an approved recording period

Use the [controller procedure](sky-vitals.md#establish-coverage) to declare
the entire fleet before it serves traffic. For an initial rollout, keep
unmeasured hosts out of the reporting period. If they can still serve while
the new hosts start, leave recording disabled until routing can be isolated.
Start with a fresh reporting boundary. There is no import from request logs,
previous counters or rehearsals.

Set `ORRERY_PUBLIC_RESOLVE_ACTIVITY=1` on the planned web hosts. Leave
`ORRERY_SHOW_WEEKLY_INTEREST` off. The optional rolling top five on
`/api/sky/vitals` can appear independently once eligible counts reach three.
It does not prove a complete UTC day.

Run the check from **each** web replica with access to its own evidence file
and the two shared stores. It reads aggregate state and never boots the app.
Wait for every worker's first checkpoint. A new listener can appear before
its recorder has covered a minute. Until then, the check reports a missing
interval. Allow the next minute boundary and one ten-second polling cycle,
then retry. Investigate any gaps that remain.

```sh
python -m scripts.check_activity_coverage
```

The command prints one JSON object. Exit code 1 means the check failed.
Use the `failure` field to locate the problem. Exit code 2 means the arguments
are invalid. With exit code 0, `warming` means the current checks passed while
the first full day is pending. `ready` means at least one day has been certified.
Use `--require-days` for a specific window. During the five-minute closing
period, wait until after 00:05 UTC before checking that window.

Compare the observed revision and process totals with the approved plan.
Check the release SHA, process health and the normal error rate. Record only
the release SHA, UTC boundaries and aggregate results. Keep local identifiers,
names, addresses, raw logs and request details out of rollout notes.

## Check the first day and subsequent windows

The first full day starts at the first UTC midnight on or after the reporting
boundary. Wait until 00:05 UTC **after that day ends**. For example, recording
that begins Monday at noon first covers Tuesday. Check Wednesday at 00:05 UTC.
Use each command when its window has elapsed.

| When | Read-only check | Decision |
| --- | --- | --- |
| First full UTC day | `python -m scripts.check_activity_coverage --require-days 1` | Verify the first certificate and worker coverage. |
| Seven consecutive days | `python -m scripts.check_activity_coverage --require-days 7` | Review eligible planet sizes before approving the display switch. |
| Fourteen consecutive days | `python -m scripts.check_activity_coverage --require-days 14` | Check changes against the preceding week. |

The diagnostic checks all retained full days in the reporting period,
including earlier gaps outside the requested window. Investigate a failed
check before proceeding.

A Star also needs uninterrupted public eligibility for the whole window.
One or two resolves stay hidden. A measured zero requires a complete window.
A gap must never become zero. Verify List and Map, browser Back and mobile
navigation before releasing the optional view. Keep identity and alphabetical
order as the defaults.

## If a check fails

Leave display off or disable it immediately. Compare the routing inventory,
active revision, clocks, leases, drains, store health and day certificates.
If coverage cannot be proven, disable recording and return to the previous
healthy web image and routes with both switches off. Verify `/health`,
discovery and exact resolution again. Do not delete evidence, repair counters
by hand or count rehearsal traffic. After a loss of authority, establish a
fresh reporting period with new deployment identities before collecting again.
