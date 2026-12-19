# Orrery

![A brass orrery set against a sparse midnight sky.](./docs/assets/orrery-hero.png)

[Orrery](https://orrery.lol) is a catalog of MCP tools called Stars. Each Star
lists what it does, what it costs and where to call it. A signed receipt lets
you check who signed the result and whether it changed.

## Try it

Connect your MCP client to `https://orrery.lol/mcp` and try this prompt.

```text
Use Orrery at https://orrery.lol/mcp to resolve orrery/world-time.
Call its resolved endpoint for the current UTC time. Return the time,
source and signed receipt, and say whether you verified the receipt.
```

See [connection instructions](https://orrery.lol/connect),
[llms.txt](https://orrery.lol/llms.txt) or the
[MCP server card](https://orrery.lol/.well-known/mcp/server-card.json).
The HTTP endpoint uses Streamable HTTP MCP.

## Browse and call

Browse [Stars](https://orrery.lol/stars) and
[constellations](https://orrery.lol/constellations), or search with
[Gaze](https://orrery.lol/gaze). Check the current price label on each record
before calling.

1. Use `gaze_match`, `gaze_search` or `gaze_describe` to find candidates.
2. Use `resolve_name` to get the endpoint, manifest digest, publisher key,
   price label and policy for an exact name such as `orrery/world-time`.
3. Call the resolved endpoint with the advertised tool name.
4. Verify the returned Envelope and check its evidence and freshness.

Direct endpoints include these examples.

```text
https://orrery.lol/stars/world-time/mcp
https://orrery.lol/stars/source-watch/mcp
https://orrery.lol/constellations/ship-check/mcp
```

Use the tool names advertised by the publisher. Two Stars can both offer
a tool called `answer` because each has its own endpoint.

Examples in the repository include
[World Time](./stars/world_time/), [Source Watch](./stars/source_watch/),
[row validation](./stars/row_validate/) and
[HTML to PDF](./stars/html_to_pdf/). Read their manifests for tool inputs,
network access and freshness rules.

Maintainers can [prepare a project namespace application](./docs/project-applications.md)
with a tested repository and publisher consent example.

## Verify results

Public keys are available at
[`/.well-known/orrery/keys.json`](https://orrery.lol/.well-known/orrery/keys.json).
Check the signature against the expected publisher’s key. Read the source,
timestamp and result separately. For paid calls, `POST /api/envelope/verify`
can settle a payment. Verify private receipts locally.

Freshness and network access depend on the Star. Some fetch allowlisted sources.
Others process caller data or use a static profile. Read the resolved record
and receipt for the applicable bounds.

Managed artifact results include checksums and delivery details. See
[managed execution](./docs/architecture/managed-execution.md) and
[artifact retention](./docs/operations/artifact-lifecycle.md).

## Develop locally

Requires Python 3.14+ and [uv](https://docs.astral.sh/uv/).

```bash
uv sync --group dev
uv run python app.py
```

Open `http://localhost:8000`. Set `PORT` to change the port. Startup runs the
publish checks. Set `ORRERY_SKIP_PUBLISH=1` to skip them during local iteration.
Set the private-key variables listed in [.env.example](./.env.example) to keep
signing keys stable across restarts. Each variable needs a 32-byte hex key.
Keep private keys out of source control.

```bash
uv run pytest
uv run ruff check .
```

Plume and Kida render pages. Chirp handles requests and Pounce serves the app. Deployment uses [Docker](./Dockerfile) and
[Railway](./railway.toml). Managed execution uses a separate worker, Postgres,
Redis and S3-compatible object storage. See the managed execution guide for
configuration and service boundaries.

## Contribute

Read [AGENTS.md](./AGENTS.md), the
[issue lifecycle](./docs/plan/issue-lifecycle.md) and the
[field guide](./field-guide/index.md) before taking an issue.
Use the [issue templates](./.github/ISSUE_TEMPLATE/) to report bugs or propose work.

## Roadmap

Pinned instruction Stars and `skills.lock` are planned. See the
[point-pin-prove plan](./docs/plan/point-pin-prove.md),
[publication plan](./docs/plan/vending-machine-sky.md) and
[tree-handling plan](./docs/plan/tree-handling-rim.md).
Namespace intake and release review follow
[ADR 0014](./docs/adr/0014-project-namespaces.md).

## License

TBD.
