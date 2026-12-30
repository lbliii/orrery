# Maintainer sign-in

A maintainer account is keyed by the pair `https://github.com` and the canonical
decimal ID returned by GitHub's authenticated user API. A GitHub handle change
leaves the maintainer account intact. Repository control is established in a
separate flow.

## Deployment prerequisites

The public directory remains available without an account. Enable maintainer
sign-in with the environment settings below on the web service.

| Setting | Value |
| --- | --- |
| `ORRERY_PROJECT_SIGNIN` | `1` to enable `/projects/account` and its link from `/projects`. |
| `ORRERY_PROJECT_SIGNIN_ORIGIN` | The exact public HTTPS origin, without a trailing slash. |
| `ORRERY_PROJECT_SIGNIN_POSTGRES` | The PostgreSQL connection string for accounts, OAuth transactions, sessions, and passkeys. Use a UTF-8 database. |
| `ORRERY_PROJECT_GITHUB_CLIENT_ID` | Client ID of a dedicated GitHub OAuth App. |
| `ORRERY_PROJECT_GITHUB_CLIENT_SECRET` | OAuth client secret from the deployment secret store. |
| `ORRERY_PROJECT_PASSKEYS` | `1` to allow passkey enrollment and sign-in. Existing credentials are preserved if disabled. |
| `CHIRP_SECRET_KEY` | A strong random secret shared by all web workers. |

Register `<ORRERY_PROJECT_SIGNIN_ORIGIN>/projects/account/github/callback` as
the exact GitHub callback URL. Use independent registrations and credentials
for separate environments. The hostname of the configured origin is the
WebAuthn relying party ID. Changing the hostname requires new passkeys.

Run the supplied `python app.py` entry point. Behind a TLS-terminating proxy,
restrict the upstream to that proxy and configure `CHIRP_TRUSTED_PROXIES` and
`CHIRP_FORWARDED_FOR_TRUSTED_HOPS`. The trusted proxy must set the forwarded
protocol and preserve the public Host. To terminate TLS in Pounce, supply both
`ORRERY_PROJECT_SIGNIN_TLS_CERTFILE` and `ORRERY_PROJECT_SIGNIN_TLS_KEYFILE`.
The account is served only for the configured HTTPS origin.

- Startup initializes the PostgreSQL tables for enabled features. The database
  role needs permission to create these tables and indexes. Begin requests
  remove expired OAuth transactions and passkey challenges. Schedule
  `PostgresSessions.prune_expired()` periodically to remove expired sessions.
- Account endpoints enforce a per-worker rate limit before parsing credentials.
  Configure the ingress rate limiter for deployment-wide limits.
- Allow outbound HTTPS to `github.com` and `api.github.com`. The service exchanges
  codes with fixed endpoints and fetches the authenticated user on every completed
  authorization. It requests an empty scope and rejects a token response unless it
  confirms an empty granted scope. The bearer token is used only for the user
  request and discarded after use.
- Keep authorization URLs, callback queries, request and response bodies, token
  headers, and cookie headers out of access logs, tracing, and error reporting.
  The supplied server filters account targets from its access logs. Apply the
  same exclusion to ingress logs and telemetry. Account responses are
  `no-store`. Callback responses send `Referrer-Policy: no-referrer` and
  redirect to the fixed local account page without parameters.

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
   browser login. The account's “Report lost” action calls
   `PostgresSessions.recover_lost_passkey()` with the recent GitHub session. It
   revokes the credential and existing passkey sessions in one transaction,
   preserving the GitHub session. Session issuance checks that the verified
   credential is still active while holding the same account lock.
5. Use a CSRF-protected POST for logout and credential changes. Send the
   `Set-Cookie` returned by `PostgresSessions.logout()`, which revokes the current
   session. Browser cookies use `Secure`, `HttpOnly`, `SameSite=Lax`, and `Path=/`
   with the host prefix and no domain attribute.

## Acceptance

With a disposable PostgreSQL cluster listening exclusively on a Unix socket, set
`ORRERY_TEST_IDENTITY_POSTGRES` to its connection string and run
`uv run pytest -q tests/test_project_identity.py`. The tests isolate their tables
in temporary schemas and use fake GitHub responses. The account route tests
also use this connection string:

```sh
uv run pytest -q tests/test_project_signin.py
ORRERY_BROWSER_ACCEPTANCE=1 uv run pytest -q tests/browser/test_project_signin.py
```

The browser tests require OpenSSL and Playwright Chromium. They use a temporary
loopback certificate, a fake GitHub provider and a Chromium virtual authenticator.

## Project applications

Set `ORRERY_PROJECT_APPLICATIONS=1` on the configured sign-in host to
enable `/projects/apply`. Set `ORRERY_PROJECT_REVIEWERS` to a comma-separated
list of immutable numeric GitHub account IDs. Reviewer status alone never authorizes
self-approval. An empty list allows intake while withholding reviewer access.

To allow one owner to approve their own verified GitHub repositories, set
`ORRERY_PROJECT_FIRST_PARTY_OWNER_ID` on every web worker to the account’s
immutable numeric user ID. Use one positive decimal ID with at most 20 digits,
without whitespace or leading zeros. Leave it unset or empty to require
independent review for all approvals. A malformed setting prevents startup.

The owner needs normal GitHub sign-in, repository proof and separate explicit
prefix and release decisions. The setting does not add the owner to the reviewer
queue. Arrange an independent reviewer for renewals and transfers. See
[ADR 0015](../adr/0015-first-party-approval.md).

Set `ORRERY_PROJECT_SIGNIN_POSTGRES` to the same PostgreSQL database and schema
in the web process and every standalone listing refetch job. The shared claim
store coordinates application, private provisioning and promotion reservations.
Keep that connection configured when disabling intake so existing reservations
continue to protect their prefixes.

The application page shows the repository challenge once. Commit the exact
challenge bytes to `.orrery/namespace-proof.txt` on the default branch and
submit the full head commit ID within 24 hours. The commit must include the
project manifest and any declared Star files. The applicant has seven days
from proof verification for independent review or resubmission. An approved
prefix gains management authority. Publication requires independent release
approval.
