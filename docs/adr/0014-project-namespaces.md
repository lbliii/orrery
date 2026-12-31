# ADR 0014 — Reviewed project namespaces

- **Status** Accepted in [#567](https://github.com/lbliii/orrery/pull/567)
- **Design** [#549](https://github.com/lbliii/orrery/issues/549)
- **Parent epic** [#545](https://github.com/lbliii/orrery/issues/545)
- **Depends on** [ADR 0004](./0004-publisher-direct-call.md), [ADR 0005](./0005-discovery-and-dual-trust.md), [ADR 0012](./0012-opt-in-listing.md), [tenant routing](../design/tenant-routing.md)

[ADR 0015](0015-first-party-approval.md) adds an opt-in exception for a
verified first-party owner’s prefix and release approvals. The independent
review rules below apply in all other cases.

## Intake and control

Start with one public path prefix per public GitHub repository. One maintainer
may manage several repositories. A reviewed application binds a repo to a prefix.
Single-URL intake and promotion of individual listings follow ADR 0012.

Extending the ping flow would give a single-URL submission authority over
unrelated names. Use independent review of a repository application instead.
Choose a one-time repository challenge for the first release. A provider app
could check current maintainer permissions with fewer manual renewals, at the
cost of installation, API permissions, and provider-specific grant handling.

Authenticate the applicant using a server-verified account with a stable
issuer and subject. Bind the application to GitHub's immutable repository ID.
Orrery issues a random, single-use challenge scoped to the account, application,
repo ID and normalized prefix. Within 24 hours, the applicant adds the exact
challenge to `.orrery/namespace-proof.txt` on the default branch and submits
its full commit ID. Confirm that GitHub still reports the repo as public and
that the pinned commit is the current default-branch head. Consume proof once
and retain the verified revision and time. The proof file may be removed
afterward. Branch protection continues to govern who can authorize that commit.

## Prefix and publication lifecycle

Persist application ID, repo and current owner IDs, prefix, manager account,
state, claim expiry and control expiry. Store candidate and active releases
with generations, revisions, exact manifest and Star digests, review decisions,
consent timestamps and the Star records. Persist access-controlled audit events
with actor, time, action, reason, prior and resulting state, and affected IDs.

| State | Transition |
| --- | --- |
| Draft | Verify repository control, then atomically reserve the prefix for seven days and submit for review. |
| Pending | A reviewer approves with valid proof, rejects, or requests changes. |
| Changes requested | Amend and resubmit within the existing reservation. |
| Rejected, withdrawn, or expired | Release the pending reservation. A later submission starts over. |
| Approved | Bind the prefix to the repo and verified manager. Publish only a separately approved release. |
| Paused | Suppress public projection on confirmed loss of control or expiry. Resume after fresh proof and independent review. |
| Retired | Remove the live release and permanently retain the occupied prefix. |

Normalize and validate slugs with the existing namespace rules. Reserve service
and built-in routing names, including `docs`. Enforce one active or pending
claim per repo ID. Serialize claims against private provisioning, standalone
promotion and first-party registration. Existing canonical records win. A standalone
promotion cannot write into a reserved or approved project prefix. Expiry,
approval, and release use the same durable claim transaction. Apply the same
generic unavailable response across occupied prefixes, with no indication of
their type or owner. Unpromoted desired names carry no prefix right. Private
provisioning keeps its own API, authorization and visibility.

| Actor | Permitted actions |
| --- | --- |
| Authenticated applicant | Submit, verify, amend, view or withdraw their own pending application. |
| Current verified manager | Preview and submit releases, renew proof, initiate transfer or retire their project. |
| Independent authorized reviewer | Read submitted material, request changes, approve or reject a prefix or a specific release, pause, approve resumption or transfer. |
| System | Expire reservations and proof, enforce claim and eligibility checks, and apply an approved release atomically. |
| Public reader | Read only eligible public records. |

A reviewer must be distinct from the applicant, manager and incoming manager.
A paused project's manager may submit fresh proof for review. A pending change
to prefix, repo ID or applicant requires a new application. For a manager
transfer, the incoming manager proves current control of the same repo
and accepts the transfer. An independent reviewer approves it, revoking the old
manager's rights atomically. If the old manager has lost control, the reviewer
can start that process after pausing the project and recording the reason. A
rename with the same repo ID and owner updates the source link after validation.
A provider owner change triggers a pause and the same reviewed transfer. A
different repo ID cannot inherit the prefix. Retirement also preserves historical
Star identities and audit history.

## Release metadata and review

Read `.orrery/project.json` and its declared files at a submitted full commit
ID reachable from the public repo's default branch. The UTF-8 JSON manifest
requires a matching namespace prefix and the following shape.

```json
{
  "spec": "orrery-project/0.1",
  "prefix": "chirp",
  "stars": [{"path": ".orrery/stars/quickstart.json"}]
}
```

The `stars` array holds up to 32 unique entries with a single
`path` field. Require a literal `.orrery/stars/<slug>.json` path to a regular
file at that commit. Reject duplicate keys and paths, extra manifest fields,
symlinks, traversals and submodules. Cap every document at 64 KiB. An empty
array explicitly proposes delisting all current Stars.

Each declared file is a valid [ADR 0012](./0012-opt-in-listing.md) listing
document. Repository metadata has a separate publisher consent check in
place of the single-URL intake host match. The listing name must be
`<prefix>/<slug>`. Compute its digest over the exact file bytes. Require publisher opt-in at the endpoint's HTTPS origin
under `/.well-known/orrery-project/<prefix>/<slug>.json`. That bounded JSON
document contains exactly `repo_id`, `name` and `endpoint`, matching the
release. Apply the existing listing fetch restrictions to consent requests,
including public HTTPS, response size and time limits, and rejection of
redirects, credentials and non-public destinations. Fetch the explicit files and consent URLs
only. Repository code, templates, and publisher tools are never executed during
review or refresh.

Preview the added, changed and removed Stars. Review the exact repo, commit,
metadata and Star digests, endpoints, and publisher consent. Every changed
release requires approval and validation again immediately before activation.
Apply the whole release atomically against the generation reviewed. Reject a
stale or invalid candidate without disturbing the last good release. A repeat of
the same successful activation is idempotent. A reviewer can refuse one Star
and request a revised candidate before approving the whole release.

Prefix approval grants management authority. Project release approval grants
publication for the reviewed Stars only. Approval never promotes a newcomer,
carries ratings across digests, or sets `oracle_ok`. At review, flag matches
with past or present standalone listings by name, endpoint and tools. Check
known moves and aliases. Confirm continuity of publisher and Star before
applying the evidence rule. An unrelated request for the same desired name
confers no veto. For a Star already in the
standalone path, require that same listing's ADR 0012 evidence on the candidate
digest even when a project includes it. Require at least 100 sealed useful
ratings from at least 10 caller namespaces and at most 25% broken or wrong-price
among sealed ratings. Record the transition atomically to prevent competing
claims to the same canonical name.
Independently approved repo-native Stars are eligible on their own review.

## Revalidation and public eligibility

Renew repo control with a fresh challenge at least every 90 days. Check public
repo identity, provider ownership and publisher consent before each activation
and daily for the active release. Confirmed repo loss or expired proof pauses the
project. Publisher consent expires after seven days without a successful recheck.
Confirmed withdrawal or consent expiry suppresses that Star until renewed
consent and review. Transient errors retain the last good release within these
proof windows. A reviewed removal delists the name and leaves it bound to the
project. Past Envelopes and recorded digests remain intact.

Stars, public Gaze, and public Resolve use the same project eligibility before
counting, grouping, paging or returning records. Include only the eligible rows
of the active release of an approved project. Scope Gaze by the public project
prefix and show the canonical public source link. Resolve exact qualified names
and matching pins. Return ordinary misses for unavailable names and digests.
Project rows use publisher-direct calls and `oracle_ok=false`. Results
require Envelope verification per [ADR 0004](./0004-publisher-direct-call.md).

## Examples and acceptance

- One fictional maintainer proves control of two repos and obtains separate
  approvals for `kida` and `chirp`. Both have a reviewed `quickstart`.
  Gaze can find both or scope to one. Resolve selects each fully qualified
  name. Bare `quickstart` retains its ordinary first-party lookup.
- A second maintainer applies for `patitas/parse`. A claim on
  `kida` fails with the same response as a claim on a private prefix. If
  `patitas/parse` is already a newcomer, proposal review leaves the item
  ineligible until the candidate digest earns the ADR 0012 evidence.

Leaves [#552](https://github.com/lbliii/orrery/issues/552),
[#553](https://github.com/lbliii/orrery/issues/553), and
[#554](https://github.com/lbliii/orrery/issues/554) can use this contract after
acceptance. Test one winner for concurrent claims, proof replay and expiry,
independent review, stale and invalid release retries, transfer and retirement.
Assert digest-specific newcomer evidence and the absence of pending or private
names from public results, HTML, embedded JSON and counts.
