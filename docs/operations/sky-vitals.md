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

The store ignores legacy lookup arguments on load. The next activity write
replaces the stored snapshot with aggregate counter state.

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
