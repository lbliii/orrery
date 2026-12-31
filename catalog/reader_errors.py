"""Serve a recovery document for missing public reader pages."""

from mimetypes import guess_file_type

from chirp import NotFound, Request, Response
from chirp.context import g
from chirp.http.query_media import response_content_type_acceptable
from chirp.middleware.protocol import AnyResponse, Next
from chirp.templating.integration import get_active_kida_env
from plume.regions import VARY as PLUME_VARY

from projects.signin import ACCOUNT, APPLY, REVIEW

_HTML = "text/html; charset=utf-8"
_NON_PAGE_ROOTS = frozenset({
    ".well-known", "__chirp", "_frag", "_plume", "admin", "api", "artifacts", "console",
    "coverage", "downloads", "feed", "health", "mcp", "metrics", "ready", "skills", "static",
})
_PROJECT_GUARDS = frozenset({ACCOUNT, APPLY, REVIEW})


def _reader_path(request: Request) -> tuple[str, ...]:
    if request.method != "GET" or request.is_htmx or request.htmx.history_restore:
        return ()
    # Chirp may rewrite a block fetch to the target's path before middleware.
    if getattr(g, "chirp_fragment_block", None) is not None:
        return ()
    if request.headers.get("sec-fetch-dest") not in {None, "document", "iframe", "frame"}:
        return ()

    accept = request.headers.get("accept", "").lower()
    media = {part.partition(";")[0].strip() for part in accept.split(",")}
    if "text/html" not in media or not response_content_type_acceptable(_HTML, accept):
        return ()

    parts = tuple(filter(None, request.path.split("/")))
    if not parts or parts[0] in _NON_PAGE_ROOTS:
        return ()
    if "/" + "/".join(parts[:2]) in _PROJECT_GUARDS:
        return ()
    if parts[0] in {"stars", "constellations"} and "mcp" in parts[2:]:
        return ()
    # Star names are route parameters. File requests elsewhere keep their response.
    if not (parts[0] == "star" and len(parts) == 3):
        mime, encoding = guess_file_type(parts[-1])
        if encoding or mime not in {None, "text/html"}:
            return ()
    return parts


class ReaderNotFound:
    """Handle Chirp's exception and Plume's public project miss inside the CSP stack."""

    async def __call__(self, request: Request, next: Next) -> AnyResponse:
        try:
            response = await next(request)
        except NotFound:
            if _reader_path(request):
                return self._document()
            raise

        # Plume translates a failed project lookup into an HTML response.
        if (
            isinstance(response, Response)
            and response.status == 404
            and response.content_type.partition(";")[0] == "text/html"
            and (parts := _reader_path(request))
            and parts[0] == "projects"
            and len(parts) == 2
        ):
            return self._document().with_vary(*PLUME_VARY)
        return response

    @staticmethod
    def _document() -> Response:
        env = get_active_kida_env()
        if env is None:
            raise RuntimeError("Reader recovery requires the host template environment")
        template = env.get_template("_reader_error.html")
        body = template.render({"page_title": "Page not found — Orrery"})
        return Response(
            body, status=404, headers=(("Cache-Control", "no-store"),), render_intent="full_page"
        ).with_vary("Accept", "HX-Request", "HX-History-Restore-Request", "Sec-Fetch-Dest")
