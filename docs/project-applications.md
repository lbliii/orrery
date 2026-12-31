# Prepare a project application

Use one public GitHub repository for each project prefix. A maintainer with two
repositories needs two prefixes and two applications. Prefix approval grants
namespace management. Each release needs separate approval before its Stars
appear in the public sky.

## Copy the example

The [example](../examples/project-application/) uses the fictional Sky project.
All URLs and IDs are documentation examples. The publisher files belong on the
endpoint's HTTPS origin.

```text
repository/
└── .orrery/
    ├── project.json
    └── stars/
        └── quickstart.json
publisher/
└── .well-known/
    └── orrery-project/
        └── sky/
            └── quickstart.json
```

Copy [project.json](../examples/project-application/repository/.orrery/project.json)
and [the Star file](../examples/project-application/repository/.orrery/stars/quickstart.json)
into your repository at those paths. Arrange for the publisher to serve
[the consent file](../examples/project-application/publisher/.well-known/orrery-project/sky/quickstart.json)
at `https://publisher.example/.well-known/orrery-project/sky/quickstart.json`.

Set these values for your project.

- `sky` becomes your requested prefix in every file and path.
- `quickstart` becomes your Star slug in the paths and qualified name.
- `summary`, `use_when` and `tools` describe your tool accurately.
- `endpoint` is your public HTTPS MCP endpoint.
- `repo_id` is your repository's immutable numeric GitHub ID.

Keep the consent name and endpoint identical to the Star file. The publisher
must agree to the assertion. Keep credentials out of source control.

The manifest uses `orrery-project/0.1`. It accepts up to 32 unique Star paths
under `.orrery/stars/`. Each file must be a regular UTF-8 JSON file of at most
64 KiB. Keep the schema fields shown in the example. Do not add manifest fields
or use symlinks, submodules or paths outside that directory.

Terms: [glossary](./glossary.md).

## Apply when intake is available

Hosts can turn applications on or off. You can check the example files offline
even when applications are closed.

1. Open `/projects/apply` and sign in to your maintainer account. Signing in
   identifies the applicant. Repository control requires the next steps.
2. Enter **Public GitHub repository URL** and **Project prefix**. Use the
   canonical URL form `https://github.com/example/sky` with your own owner and
   repository. Choose **Get repository challenge**.
3. Save the displayed challenge. It appears once. Within 24 hours, write its
   exact bytes to `.orrery/namespace-proof.txt` without a trailing newline.
   Include the manifest and declared Star files in the same default-branch
   commit. Never commit an actual challenge to this example directory.
4. Enter **Public GitHub repository URL** and **Full commit ID**. Use the full
   40-character commit ID of the current default-branch head. Choose
   **Submit for review** before the proof expires. If asked for **Repository
   challenge**, enter the saved challenge exactly. A lost challenge requires
   withdrawing the draft and starting again.
5. Check **Proposed Stars** and the commit shown on the application. An
   independent reviewer can approve the prefix, request changes or reject it.
   The pending reservation lasts seven days. If changes are requested, update
   the same repository, enter **Revised full commit ID**, then choose
   **Resubmit** within the existing reservation.

Remove the proof file after successful verification. Do not reuse a challenge.
Changing the prefix, repository identity or applicant requires a new application.

## If you are the configured first-party owner

Sign in with the GitHub account that personally owns the repository. Complete
the same proof and submission steps above. Check the proposed Stars and commit,
then select **Approve my prefix**. This grants management of your namespace.
The Stars stay private to the review workflow until you approve a release.

Use **Manage releases** to preview and submit the release as described below.
Under **First-party release approval**, check the entire revision, enter a reason,
confirm your decision and select **Approve and publish**. A pending control
change prevents owner approval. The host records both decisions as first-party.

All other applicants use independent review. Renewals and transfers always
need an independent reviewer. See [the first-party policy](adr/0015-first-party-approval.md).

## Skill Stars

A Star file can be a Skill Star (`"kind": "skill"`) instead of an Endpoint Star
(`"kind": "endpoint"`). Skill Stars point at a SKILL.md bundle under
`.orrery/skills/<slug>/` in the same repository and commit. Orrery stores that
bundle and serves it from orrery.lol. Skill Stars need no publisher consent file.
See [Skill Star listings](./design/opt-in-listing.md#skill-star-listings-kind-skill).

## Publish a release

1. Open your approved application and choose **Manage releases**. Enter the
   full ID of a commit on the repository’s default branch. Choose **Preview changes**.
2. Check the additions, changes and removals. Expand **Star metadata and publisher consent**
   to inspect each file digest and consent URL. Check any endpoint changes with
   the publisher before you submit.
3. Choose **Submit release for review**. The current release stays live while an
   independent reviewer checks the proposed revision. You can withdraw a pending
   release or submit a revised one.
4. A reviewer opens **Review releases and repository control** from the application
   page. They compare the pinned files with the current release, check any matches
   with standalone listings and record their decision. A Star that comes from a
   standalone listing still needs qualifying ratings for the same file digest.
5. **Approve and publish** checks the source and publisher consent again. The
   whole release takes effect together. If the preview is stale, open a fresh
   preview and check the changes before resubmitting.

After publication, look up the full name, such as `sky/quickstart`, in Resolve.
The publisher runs the tool. Approval grants no automatic trust rating.

### Remove Stars

For a namespace with no proposed Stars, use this manifest.

```json
{"spec": "orrery-project/0.1", "prefix": "sky", "stars": []}
```

An empty manifest on a later approved release removes all current Stars.
Omitting a Star from a later approved manifest delists it. Review removals before
submitting. Historical receipts remain available and names stay bound to the
project.

## Renew or transfer control

Use **Renew repository control** before the 90-day proof expires. Commit the new
challenge to the same repository and submit the revision for independent review.
If proof expires or Orrery confirms a loss of control, the project pauses.

To change managers, choose **Transfer management** and enter the incoming
manager’s numeric GitHub user ID. Share the transfer request link with that person.
They sign in, prove control of the repository and accept the transfer. An independent
reviewer makes the final decision. If the repository has changed owners, ask a
reviewer to start the transfer on the paused project.

Retiring a project removes its Stars from discovery and permanently reserves its
prefix. To take down one Star, submit a release without it instead.

## Recheck active releases

Operators should configure [maintainer sign-in and review](design/maintainer-sign-in.md)
and run this command regularly, including while applications are closed.

```sh
uv run --frozen python -m projects.revalidate
```

Run it from a scheduler with the same `ORRERY_PROJECT_SIGNIN_POSTGRES` as the web
service. An hourly schedule picks up projects as their daily checks come due.
The command reports how many projects it checked. Monitor failures and retry
after an outage.

Orrery checks the public repository and each publisher’s consent. A temporary
failure preserves the last good release within its proof and consent windows.
A confirmed withdrawal or seven days without a successful consent check hides
the affected Star. Restore consent and submit it for review again.

See [ADR 0014](adr/0014-project-namespaces.md) for the review contract.
