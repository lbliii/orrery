"""Public project directory derived from the current Star catalog."""

from collections import defaultdict
from typing import TypedDict

from plume.diagnostics import PlumeNotFound
from plume.loaders import LoadContext, Loaders

from discovery import GITHUB_REPO
from projects.publication_routes import empty_view as empty_publication_view
from projects.publication_routes import publication_view
from projects.routes import application_available, application_view, empty_view
from projects.signin import project_account_view, project_signin_available

from .discovery_pages import star_summary
from .dns import DEFAULT_MCP_HOST
from .models import ResolveRecord
from .planet import Planet, group_planets, home_vitals, planet_surface
from .store import CATALOG, PUBLIC_NAMESPACE
from .trust_pages import trust_page_links

_PROJECT_ENTRY_POINTS = frozenset({"account", "apply", "review"})
_FEATURED_STARS = ("orrery/world-time", "orrery/html-to-pdf", "orrery/csv-report")


class DirectoryStar(TypedDict):
    name: str
    href: str
    description: str
    surface: str


class DirectoryProject(TypedDict):
    namespace: str
    name: str
    href: str
    star_count: int
    source_url: str
    featured: list[DirectoryStar]
    remaining: list[DirectoryStar]


def public_stars(namespace: str | None = None) -> tuple[ResolveRecord, ...]:
    """Use the public Stars list's eligibility for both catalog surfaces."""
    return CATALOG.public_stars(namespace)


loaders = Loaders()
loaders.add("home_vitals", home_vitals)
loaders.add("trust_page_links", trust_page_links)


@loaders.get("planet_groups")
def planet_groups() -> list[list[Planet]]:
    return group_planets(public_stars())


@loaders.get("host_origin")
def host_origin(ctx: LoadContext) -> str:
    """Resolve host-owned links when Plume renders in isolation for its CLI."""
    return "" if ctx.request is not None else f"https://{DEFAULT_MCP_HOST}"


@loaders.get("project_directory")
def project_directory() -> list[DirectoryProject]:
    by_namespace: dict[str, list[ResolveRecord]] = defaultdict(list)
    for record in public_stars():
        if record.namespace:
            by_namespace[record.namespace].append(record)

    projects: list[DirectoryProject] = []
    for namespace, records in sorted(by_namespace.items()):
        by_name = {record.name: record for record in records}
        ordered = [by_name.pop(name) for name in _FEATURED_STARS if name in by_name]
        ordered.extend(by_name[name] for name in sorted(by_name))
        stars: list[DirectoryStar] = [
            {
                "name": record.short_name,
                "href": record.href,
                "surface": planet_surface(record.name),
                "description": star_summary(record.name, record.resolved_description() or ""),
            }
            for record in ordered
        ]
        projects.append({
            "namespace": namespace,
            "name": "Orrery" if namespace == PUBLIC_NAMESPACE else namespace,
            "href": (
                f"/stars?project={namespace}"
                if namespace in _PROJECT_ENTRY_POINTS
                else f"/projects/{namespace}"
            ),
            "star_count": len(stars),
            "source_url": (
                GITHUB_REPO
                if namespace == PUBLIC_NAMESPACE
                else next(
                    (r.listing_url for r in ordered if r.index_tier == "project" and r.listing_url),
                    "",
                )
            ),
            "featured": stars[:3],
            "remaining": stars[3:],
        })
    return projects


@loaders.get("project_detail")
def project_detail(namespace: str) -> DirectoryProject:
    for project in project_directory():
        if project["namespace"] == namespace and namespace not in _PROJECT_ENTRY_POINTS:
            return project
    raise PlumeNotFound(namespace)


@loaders.keys("namespace")
def project_namespaces() -> list[str]:
    return [
        project["namespace"]
        for project in project_directory()
        if project["namespace"] not in _PROJECT_ENTRY_POINTS
    ]


@loaders.get("project_signin_available")
def signin_available() -> bool:
    return project_signin_available.get()


@loaders.get("project_account")
def project_account() -> dict:
    return project_account_view.get() or {
        "enabled": False,
        "signed_in": False,
        "subject": "",
        "method": "",
        "csrf": "",
        "notice": "",
        "passkeys": False,
        "manageable": False,
        "credentials": [],
    }


@loaders.get("project_application_available")
def applications_available() -> bool:
    return application_available.get()


@loaders.get("project_application")
def project_application() -> dict:
    return application_view.get() or empty_view()


@loaders.get("project_publication")
def project_publication() -> dict:
    return publication_view.get() or empty_publication_view()
