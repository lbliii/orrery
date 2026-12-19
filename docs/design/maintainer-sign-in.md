# Maintainer sign-in

A maintainer account is keyed by the pair `https://github.com` and the canonical
decimal ID returned by GitHub's authenticated user API. A GitHub handle change
leaves the maintainer account intact. Repository control is established in a
separate flow.

## Deployment prerequisites

- Use a dedicated GitHub OAuth App for maintainer sign-in. Register the exact
  externally reachable HTTPS callback URL and configure that same URL at runtime.
  Supply the client secret through the deployment's secret store. Use independent
  registrations and credentials for separate environments.
- Configure PostgreSQL for `GitHubOAuth` and `PostgresSessions`. Run both
  `initialize()` methods during deployment before serving traffic. Begin requests
  remove expired OAuth transactions. Schedule `PostgresSessions.prune_expired()`
  periodically to remove expired session records.
- Allow outbound HTTPS to `github.com` and `api.github.com`. The service exchanges
  codes with fixed endpoints and fetches the authenticated user on every completed
  authorization. It requests an empty scope and rejects a token response unless it
  confirms an empty granted scope. The bearer token is used only for the user
  request and discarded after use.
- Keep authorization URLs, callback queries, request and response bodies, token
  headers, and cookie headers out of access logs, tracing, and error reporting.
  Set `Cache-Control: no-store` and `Referrer-Policy: no-referrer` on these routes.
  Redirect completed callbacks to a fixed local URL without parameters.

GitHub documents the
[OAuth web flow](https://docs.github.com/en/apps/oauth-apps/building-oauth-apps/authorizing-oauth-apps)
and the
[authenticated user endpoint](https://docs.github.com/en/rest/users/users#get-the-authenticated-user).

## Route contract

1. Call `GitHubOAuth.begin()`. Send its `cookie_header` as a `Set-Cookie` value
   and redirect to its `location`. The cookie binds the callback to this browser
   for five minutes by default. The state and browser token are independent and
   stored as hashes. The one-use transaction keeps the S256 PKCE verifier on
   the server.
2. Pass the callback's `state`, `code`, and `error`, along with the OAuth cookie
   and any existing session cookie, to `GitHubOAuth.complete()`. Reject ambiguous
   callback parameters at the route. A matching transaction is consumed before
   contacting GitHub, including when GitHub denied authorization. A failed
   exchange requires a new begin request. Clear the transaction cookie on callback
   completion with `GitHubOAuth.clear_cookie_header()`. On success send
   `IssuedSession.cookie_header()` as an additional `Set-Cookie` value.
3. Authenticate requests with `PostgresSessions.authenticate()` and the session
   cookie. Sessions expire after 12 hours by default. Each successful sign-in
   issues a new opaque token and revokes the presented prior session in the same
   transaction. PostgreSQL stores only the session token digest.
4. After verifying a passkey for an existing account, call
   `PostgresSessions.issue_passkey()` with the verified identity and the
   previously presented session token, then set the new session cookie.
   Before a credential-management operation, call
   `PostgresSessions.require_recent_github()` on the current cookie. Only a current
   GitHub session authenticated within the configured window qualifies. The default
   window is ten minutes. A new GitHub authorization restores credential management
   after loss of a passkey. GitHub may satisfy authorization from its existing
   browser login. For lost-device recovery, the maintainer routes (#574) should
   remove the lost credential and call `PostgresSessions.revoke_passkey_sessions()`
   with the recent GitHub session. This invalidates the account's existing passkey
   sessions and preserves the current GitHub session.
5. Use a CSRF-protected POST for logout and credential changes. Send the
   `Set-Cookie` returned by `PostgresSessions.logout()`, which revokes the current
   session. Browser cookies use `Secure`, `HttpOnly`, `SameSite=Lax`, and `Path=/`
   with the host prefix and no domain attribute.

## Acceptance

With a disposable PostgreSQL cluster listening exclusively on a Unix socket, set
`ORRERY_TEST_IDENTITY_POSTGRES` to its connection string and run
`uv run pytest -q tests/test_project_identity.py`. The tests isolate their tables
in temporary schemas and use fake GitHub responses.
