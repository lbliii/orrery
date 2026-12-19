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

## Apply when intake is available

Namespace intake is optional. You can check this example offline before
the web flow ships.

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

## Empty manifests and later releases

For a namespace with no proposed Stars, use this manifest.

```json
{"spec": "orrery-project/0.1", "prefix": "sky", "stars": []}
```

An empty manifest on a later approved release removes all current Stars.
Omitting a Star from a later approved manifest delists it. Review removals before
submitting. Historical receipts remain available and names stay bound to the
project.

Release submission, activation and scheduled rechecks are planned separately
from namespace intake. The following rules describe that planned lifecycle.

- Preview additions, changes and removals before independent approval of the
  exact commit and file digests.
- Check publisher consent before activation and daily afterward. Consent expires
  after seven days without a successful recheck.
- Renew repository control at least every 90 days. Loss of control or expired
  proof pauses the project.

Namespace approval alone never publishes Stars or grants `oracle_ok`. Keep
publisher consent available at the endpoint origin for release checks.

See [ADR 0014](adr/0014-project-namespaces.md) for the review contract.
