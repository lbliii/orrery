# ADR 0015 — First-party project approvals

Accepted for [the single-owner workflow](https://github.com/lbliii/orrery/issues/649).
This amends the approval rules in [ADR 0014](0014-project-namespaces.md).

## Decision

A solo maintainer can make two explicit decisions for a personally owned
repository when the host has configured that maintainer as its first-party
owner. The operator sets `ORRERY_PROJECT_FIRST_PARTY_OWNER_ID` to one canonical
positive decimal GitHub user ID. An empty or absent value disables the exception.
Invalid values fail startup. The host derives eligibility from its configuration,
the authenticated GitHub session, and verified repository metadata. A handle,
an organization membership or a value in the manifest cannot grant approval.

1. The owner signs in, proves control of the public repository at its default
   branch head and submits the application. The verified owner and applicant
   must both match the configured account. **Approve my prefix** accepts exactly
   the reviewed commit and grants management of that prefix.
2. The same owner previews and submits a release, reviews its changes, gives
   a decision reason and confirms publication. The owner must still manage the
   project and own the repository. A pending control change blocks owner
   approval. The service checks eligibility before and after source and
   publisher revalidation, inside the transactions that read the candidate
   and activate the generation.

Neither action is automatic. The application audit reason and the release
audit action identify owner decisions as `first_party_approved`. The release
audit retains the actor, decision reason, generation and continuity details.
All normal expiry, visibility, evidence and listing protections apply. Approval
does not award ratings or oracle status.

## Boundaries

First-party eligibility confers no global review authority. Independent reviewers
still handle renewals, transfers, resumptions, moderation and decisions on other
people's projects. A host with a solo owner must arrange independent renewal
before the 90-day control window expires. Unsetting the owner ID and restarting
all web workers removes future self-approval rights. Existing publications
remain subject to the usual revalidation, expiry and takedown rules.

A blanket reviewer grant would let a maintainer decide unrelated applications.
Automatic publication would skip the opportunity to inspect new endpoints and
removals. This narrower exception keeps both decisions visible and attributable.
