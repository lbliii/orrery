# ADR 0004: Publisher-direct call path

- **Status:** Accepted
- **Date:** 2026-08-08
- **Issues:** [#6](https://github.com/lbliii/orrery/issues/6),
  saga [#1](https://github.com/lbliii/orrery/issues/1),
  [#390](https://github.com/lbliii/orrery/issues/390) / [ADR 0010](./0010-aggregate-mcp-call-skill.md)
- **Depends on:** [0001](./0001-control-plane-wallet.md)

## Context

Orrery is Skill DNS + trust surfaces. Agents must **resolve** a name, then
**call the publisher MCP endpoint** directly. Orrery must not become a
reverse proxy that executes everyone’s tools.

Dogfood stars on this host (`html-to-pdf`, `world-time`) mount on the same
process for demo convenience. Product resolve records still advertise
publisher-shaped endpoints (`mcp://orrery.lol/s/…`) so the agent loop matches
production.

## Decision

1. **Resolve returns coordinates only** — endpoint, digest, key, price —
   never tool payloads.
2. **Call is always agent → publisher MCP** — aggregated `/mcp` on this
   host is not a product execution engine. Session-bound clients may use
   one `call_star` **forwarder** on `/mcp` ([ADR 0010](./0010-aggregate-mcp-call-skill.md));
   publisher-direct mounts remain canonical. Orrery still does not host
   third-party tool execution.
3. **Trust surfaces stay on Orrery** — publish-oracle scores at `/console`,
   oracle pills on resolve/star, Envelope verify at `/api/envelope/verify`.
4. **Cross-namespace refs are normal** — constellation graphs may reference
   public stars (e.g. `orrery/html-to-pdf*`) while the constellation node
   lives under `acme/*`.

## Consequences

- Star pages state the publisher-direct rule explicitly.
- Oracle pills deep-link to `/console/{skill}` so public trust matches
  reliability scores.
- Future third-party stars only need a resolvable endpoint + Envelope
  signing — no Orrery code path changes. Off-origin endpoints are **not**
  reached via `call_star` (error `publisher_direct_required`).
- Default `/mcp` may list exactly one execution proxy (`call_star`) so
  single-URL clients can complete gaze → resolve → call → seal without a
  tool zoo ([ADR 0010](./0010-aggregate-mcp-call-skill.md)).

## Links

- Saga: https://github.com/lbliii/orrery/issues/1
- Epic: https://github.com/lbliii/orrery/issues/6
- Aggregate proxy: [0010-aggregate-mcp-call-skill.md](./0010-aggregate-mcp-call-skill.md)

## Addendum: Skill Stars and terminology (2026-12-31)

Terminology note: "skill" in Orrery now means only a SKILL.md bundle. MCP tool
servers that run on orrery.lol are **Hosted Stars**, and publisher-run MCP tool
servers are **Endpoint Stars**. The aggregate forwarder this ADR calls
`call_skill` is now `call_star`. See the [glossary](../glossary.md).

This ADR keeps publisher-direct calls for Endpoint Stars. Skill Stars are the
exception: a Skill Star is instruction text, not a running tool server, so there
is no publisher endpoint to call. Orrery serves the bundle itself from the
approved, commit-pinned release with `read_skill`, MCP resources at
`orrery://skills/<prefix>/<slug>/<path>` and an MCP prompt named
`<prefix>/<slug>`. Orrery never executes helper scripts; it serves them as text.
Skill Stars need no publisher consent file, because the repository challenge in
the project application already proves ownership of the source.
