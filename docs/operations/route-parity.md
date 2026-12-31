# Human route parity

The baseline is [`be43673`](https://github.com/lbliii/orrery/tree/be43673),
the main revision before the Plume stack lock. Compare its filesystem pages
with the candidate's mounted routes. Query variants share the owner in their row.

| Human URL | Baseline | Current owner and presentation |
| --- | --- | --- |
| `/` | Chirp filesystem page | Plume document in `site/page.plume` |
| `/connect`, `/gaze`, `/resolve` | Chirp filesystem pages | Chirp handlers in `pages/` render the Connect, Gaze and Resolve Plume components. Gaze also serves the hits block. Resolve keeps its JSON negotiation. |
| `/stars`, `/stars?view=map`, `/stars?name=…` | Chirp catalog and legacy detail | One Chirp handler in `pages/stars/` for the Plume list, map and legacy detail. List is the default. The map and list link to each other. |
| `/star/{namespace}/{star}` | Chirp namespaced Star detail | `canonical_star_page` delegates to `catalog/star_page.py`. Both detail URLs render the Plume Star component and keep their permission checks. |
| `/constellations`, `/constellations?name=…` | Chirp catalog and detail | One Chirp handler renders the Plume catalog or detail. The detail keeps its caller check. |
| `/product` | Chirp Overview | Chirp supplies public examples to the Plume Overview component. |
| `/how-it-works`, `/for-harnesses` | Chirp guide pages | Plume documents for the reader and harness guides. |
| `/receipts`, `/pricing` | Chirp pages | Plume documents. The receipt form uses the Chirp JSON endpoint at `/receipts/check`. |
| `/namespaces`, `/wallet`, `/wallet/top-up` | Chirp pages and mutations | Chirp serves the Plume forms and wallet view. Keep CSRF, validation fragments and native redirects for the two POST routes. |
| `/contact`, `/privacy`, `/security`, `/terms`, `/trust/allowlist` | Chirp footer and network pages | Plume documents. Contact and Security link to Network allowlisting. |
| `/projects`, `/projects/{namespace}` | Added during the migration | Plume documents with loaders for publicly eligible projects and Stars. |
| `/projects/account`, `/projects/apply`, `/projects/review` | Added during the migration | Plume documents behind the account and application middleware. Chirp owns the OAuth callback and POST actions. Disabled features and unavailable account hosts keep their 404 boundary. |
| `/console`, `/console/{skill_name}` | Chirp operational console | Chirp's packaged console owns both routes and their templates. |
| Missing browser documents | Framework 404 | `ReaderNotFound` renders `pages/_reader_error.html` with the Plume recovery component, shared navigation, CSP and HTTP 404. |

Successful public documents return 200. Missing and denied reader records return
404 with the same recovery page for document requests. The error middleware
preserves the existing response for fragments, server failures, gated account
routes, machine requests and non-GET methods. See
[`tests/test_reader_errors.py`](../../tests/test_reader_errors.py) for the
missing and denied cases.

## Layouts and fragments

- `site/_layout.plume` owns Plume documents and slot navigation.
  `pages/_layout.html` and `pages/_context.py` adapt the Chirp document and
  its active path. Both layouts use Plume components for primary navigation,
  atmosphere, footer and shared scripts. The core styles are linked from Chirp
  and imported by `static/styles.css` for Plume.
- The thin templates under `pages/` pass Chirp handler data to the Plume
  views. They still own named Kida blocks used by Chirp composition and
  fragments. Keep the Star detail and reader error adapters.
- Plume swaps its slot and updates navigation out of band. Cross-layout
  navigation uses a document load. Plume history restoration returns the full
  document. Chirp serves named blocks through `/_frag/`, including Gaze hits
  and the catalog results. The browser tests cover Back and return to the list.
- `/feed` is a Chirp EventStream. `pages/_feed.html` owns its fragment block,
  timestamp formatting bridge and arrival hook. The Plume activity row renders
  the phase, text, public Star link when present and UTC time. The site layout
  still loads the local SSE extension. Chirp's operational invocation stream
  at `/invocations/live` has separate packaged templates.
- The old `templates/components/{alert,field,hit}.html` files had no template
  or handler references and sat outside the configured `pages/` template root.

Discovery stays under `/skills`, `/.well-known/`, `/llms.txt`,
`/llms-full.txt`, `/robots.txt` and `/sitemap.xml`. `/health`,
`/api/`, `/coverage`, `/artifacts/`, `/mcp`, `/mcp/dogfood` and
publisher MCP endpoints keep their responses. The HTML journey does not require
an account, and it can use the list, guides and missing-page recovery without
JavaScript.

## Validate a candidate image

Run from the candidate checkout. Use a disposable container with a loopback port
and in-memory artifact storage. Run the full test commands on the checkout,
then run the public journey against the actual runtime image.

```bash
uv lock --check
uv run --frozen plume check --trust-loaders site
uv run --frozen pytest -q
ORRERY_BROWSER_ACCEPTANCE=1 uv run --frozen pytest -m browser -q
uv run ruff check .

docker build -t orrery:route-parity .
(
  container=$(docker run --rm -d -p 127.0.0.1:18000:8000 \
    -e ORRERY_SKIP_PUBLISH=1 -e ORRERY_ARTIFACT_BACKEND=memory \
    -e CHIRP_HOST=0.0.0.0 -e CHIRP_ENV=development -e CHIRP_DEBUG=0 \
    -e CHIRP_MANAGED_ASSETS=bundle orrery:route-parity) || exit
  trap 'docker stop "$container" >/dev/null' EXIT
  set -e
  origin=http://127.0.0.1:18000
  curl --fail --silent --show-error --retry 10 --retry-connrefused "$origin/health"
  curl --fail --silent --show-error "$origin/.well-known/mcp/server-card.json"
  curl --fail --silent --show-error "$origin/api/resolve?name=orrery/world-time"
  ORRERY_BROWSER_ACCEPTANCE=1 ORRERY_ROUTE_PARITY_URL="$origin" \
    uv run --frozen pytest -q tests/browser/test_route_parity.py
)
```

Record the candidate image ID and the test results. Keep the previous working
image by immutable digest or a distinct local tag. Repeat the health and
discovery probes with that image in a separate container to verify the rollback
image is runnable. Keep its tag or digest available until the candidate is
accepted.
