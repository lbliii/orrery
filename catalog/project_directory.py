"""Public project directory derived from the current Star catalog."""

from collections import defaultdict
from typing import TypedDict

from plume.loaders import LoadContext, Loaders

from projects.publication_routes import empty_view as empty_publication_view
from projects.publication_routes import publication_view
from projects.routes import application_available, application_view, empty_view
from projects.signin import project_account_view, project_signin_available

from .discovery_pages import star_summary
from .dns import DEFAULT_MCP_HOST
from .models import ResolveRecord
from .planet import Planet, group_planets, home_vitals
from .store import CATALOG, PUBLIC_NAMESPACE
from .trust_pages import trust_page_links

_FEATURED_STARS = ("orrery/world-time", "orrery/html-to-pdf", "orrery/csv-report")


class DirectoryStar(TypedDict):
    name: str
    href: str
    description: str


class DirectoryProject(TypedDict):
    namespace: str
    name: str
    star_count: int
    featured: list[DirectoryStar]
    remaining: list[DirectoryStar]


def public_stars() -> tuple[ResolveRecord, ...]:
    """Use the public Stars list's eligibility for both catalog surfaces."""
    return tuple(
        record
        for record in CATALOG.public_records()
        if record.kind == "star" and record.index_tier in (None, "project")
    )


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
                "description": star_summary(record.name, record.resolved_description() or ""),
            }
            for record in ordered
        ]
        projects.append({
            "namespace": namespace,
            "name": "Orrery" if namespace == PUBLIC_NAMESPACE else namespace,
            "star_count": len(stars),
            "featured": stars[:3],
            "remaining": stars[3:],
        })
    return projects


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
