# Orrery

![A brass orrery set against a sparse midnight sky.](./docs/assets/orrery-hero.png)

[Orrery](https://orrery.lol) is a catalog of MCP tools called Stars. Each Star
lists what it does, what it costs and where to call it. A signed receipt lets
you check who signed the result and whether it changed.

## Connect

Add `https://orrery.lol/mcp` to your MCP client as a Streamable HTTP server.
Then try a free World Time call.

```text
Resolve orrery/world-time at https://orrery.lol/mcp. Call its endpoint for
the current UTC time and its signed receipt. Return the time, source and
complete Envelope. Say whether you verified the receipt.
```

Paste the complete Envelope into the [receipt checker](https://orrery.lol/receipts)
to check the signature. Read the time and source in the result. See
[Connect](https://orrery.lol/connect) for manual setup or
[follow the call step by step](https://orrery.lol/how-it-works).

## Browse and call

Browse [Stars](https://orrery.lol/stars) and
[constellations](https://orrery.lol/constellations), or search by task with
[Gaze](https://orrery.lol/gaze).

1. Use `gaze_match`, `gaze_search` or `gaze_describe` to find candidates.
2. Use `resolve_name` for the endpoint, manifest digest, publisher key and
   price of an exact name such as [`orrery/world-time`](./stars/world_time/).
3. Call the advertised tool at the resolved endpoint. World Time’s `answer`
   tool is at `https://orrery.lol/stars/world-time/mcp`. For Source Watch, use
   `https://orrery.lol/stars/source-watch/mcp`.
4. Keep the signed Envelope and check its evidence and freshness.

See [Source Watch](./stars/source_watch/), [row validation](./stars/row_validate/)
and [HTML to PDF](./stars/html_to_pdf/) for examples. Clients can read the
[MCP server card](https://orrery.lol/.well-known/mcp/server-card.json) and
[agent brief](https://orrery.lol/llms.txt).

## Publish a project

Use one namespace per public GitHub repository. The same owner can manage
several projects. For example, the fictional repositories `example/sky` and
`example/atlas` could have prefixes `sky/` and `atlas/`.

When applications are open, sign in under [Projects](https://orrery.lol/projects)
and choose **Apply for a project**.
Prove repository control with the challenge on the default branch and submit
the full commit ID for independent review. If the reviewer requests changes,
update the files in the same repository and resubmit the revised commit.
[Prepare your files with the tested application and publisher consent example](./docs/project-applications.md).

After prefix approval, preview a release and submit it for separate review.
An independent reviewer checks the revision and publisher consent before
publishing. [Read the release and review instructions](./docs/project-applications.md#publish-a-release).

Once published, open your project from Projects. Use **Browse in Stars** to
list its Stars or **Find in Gaze** to search them. Look up a Star by its full
name in [Resolve](https://orrery.lol/resolve). In the fictional project, that
name could be `sky/quickstart`.

## Verify results

Public keys are available at
[`/.well-known/orrery/keys.json`](https://orrery.lol/.well-known/orrery/keys.json).
Check the signature against the expected publisher’s key. Read the source,
timestamp and result separately. For paid calls, `POST /api/envelope/verify`
can settle a payment. Verify private receipts locally.

Check the resolved record and receipt for the Star’s freshness and network access rules.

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

Chirp handles requests, Plume and Kida render pages, and Pounce serves the app.
See [Docker](./Dockerfile) and [Railway](./railway.toml) for deployment.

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
