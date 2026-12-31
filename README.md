# [![Orrery — MCP tool catalog](./docs/assets/orrery-hero.png)](https://orrery.lol/)

[![CI](https://github.com/lbliii/orrery/actions/workflows/ci.yml/badge.svg)](https://github.com/lbliii/orrery/actions/workflows/ci.yml)
[![Python 3.14+](https://img.shields.io/badge/python-3.14+-blue.svg)](./pyproject.toml)

Orrery helps your agent find and call MCP tools without installing each one.
Look up a tool by name or describe a task, check the price, and call the
publisher directly. A signed receipt lets you check who signed the result
and whether the signed data changed.

[Browse tools](https://orrery.lol/stars) · [Connect your agent](https://orrery.lol/connect) · [Follow a call](https://orrery.lol/how-it-works) · [Publish a tool](./docs/project-applications.md)

## Try World Time

Add `https://orrery.lol/mcp` to your MCP client as a Streamable HTTP server.
Then give your agent this prompt for a free call.

```text
Resolve orrery/world-time at https://orrery.lol/mcp. Call its endpoint for
the current UTC time and its signed receipt. Return the time, source and
complete Envelope. Say whether you verified the receipt.
```

Look for `datetime`, `timezone` and `source` in the result. Paste the complete
Envelope into the [receipt checker](https://orrery.lol/receipts) and choose
**Check signature**. Change one digit in the copy’s `payload.datetime` and
check again. The signature check will fail.

## Browse and call

Orrery calls each catalog entry a **Star**. [Search by task](https://orrery.lol/gaze)
or explore [constellations](https://orrery.lol/constellations) that combine Stars.

Agent Plugins clients can point at the same slim `/mcp` via the directory at [`plugins/orrery/`](./plugins/orrery/) ([ops](./docs/operations/agent-plugins.md)).

| Task | Star | Tool |
| --- | --- | --- |
| Get the current UTC time | [World Time](./stars/world_time/) | `answer` |
| Check whether Python’s release notes changed | [Source Watch](./stars/source_watch/) | `diff` |
| Check a row against a schema | [Row Validate](./stars/row_validate/) | `validate` |
| Turn HTML into a PDF | [HTML to PDF](./stars/html_to_pdf/) | `convert` |

Use `gaze_match` on the shared MCP server to find candidates. If you already
know the name, call `resolve_name` with `orrery/world-time` to get the endpoint,
version, digest, key ID and price. [See the live record](https://orrery.lol/api/resolve?name=orrery/world-time).

The World Time record uses `mcp://` and lists a null price for this free call.
For Streamable HTTP, call `answer` with empty arguments at
`https://orrery.lol/stars/world-time/mcp`.
Source Watch has its own endpoint at `https://orrery.lol/stars/source-watch/mcp`.

[MCP server card](https://orrery.lol/.well-known/mcp/server-card.json) · [Agent brief](https://orrery.lol/llms.txt) · [Integrate with an agent harness](https://orrery.lol/for-harnesses)

## Check a result

Keep the original Envelope with the task. Verify the signature against the
expected publisher’s key, then read the payload for an answer or an error.
Check the source and timestamp before relying on the result. Even a valid
World Time receipt from yesterday gives you yesterday’s time.

[Check private receipts locally](https://orrery.lol/receipts#local-heading)
with the publisher’s [public keys](https://orrery.lol/.well-known/orrery/keys.json).
The web checker receives the full receipt and leaves payments untouched.
For paid calls, the separate `POST /api/envelope/verify` endpoint can settle a payment.

For tools that produce files, see [managed execution](./docs/architecture/managed-execution.md)
and [artifact retention](./docs/operations/artifact-lifecycle.md).

## Publish a tool

Each public GitHub repository gets its own project prefix. Start with the
[example files](./examples/project-application/) for the repository and the
publisher’s server. You can check them locally even when applications are closed.

When applications are open, sign in to [Projects](https://orrery.lol/projects),
choose **Apply for a project** and prove control of the repository. After
prefix approval, submit a release for separate review.

[Prepare an application](./docs/project-applications.md) · [Publish a release](./docs/project-applications.md#publish-a-release)

## Run Orrery locally

Install Python 3.14+ and [uv](https://docs.astral.sh/uv/). Run these commands
from the repository root.

```bash
uv sync --group dev
uv run python app.py
```

Open [localhost:8000](http://localhost:8000/). Set `PORT` to change the port.
Startup runs the publish checks. Set `ORRERY_SKIP_PUBLISH=1` to skip them
during local development. To keep signing keys stable across restarts, set
the environment variables listed in [.env.example](./.env.example) for each signing key.
Each takes a hex-encoded 32-byte key. Keep private keys out of source control.

```bash
uv run pytest
uv run ruff check .
```

[Chirp](https://github.com/lbliii/chirp) handles requests,
[Plume](https://github.com/lbliii/plume) and [Kida](https://github.com/lbliii/kida)
render pages, and [Pounce](https://github.com/lbliii/pounce) serves the app.
See [Docker](./Dockerfile) and [Railway](./railway.toml) for deployment.

## Contribute

[Report a bug or propose work](https://github.com/lbliii/orrery/issues/new/choose).
Before taking an issue, read [AGENTS.md](./AGENTS.md), the
[issue lifecycle](./docs/plan/issue-lifecycle.md) and the [field guide](./field-guide/index.md).

Pinned instruction Stars and `skills.lock` are planned.
[Roadmap](./docs/plan/point-pin-prove.md) · [Publishing](./docs/plan/vending-machine-sky.md) · [Agent workflows](./docs/plan/tree-handling-rim.md) · [Project namespaces](./docs/adr/0014-project-namespaces.md)

## License

License pending.
