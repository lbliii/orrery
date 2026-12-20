"""Query and page the eligible public catalog for the Stars list."""

from __future__ import annotations

from dataclasses import dataclass, replace
from urllib.parse import urlencode

from chirp.http.query import QueryParams

from stars._core.definition import CAPABILITY_FAMILY_LABELS

from .discovery_pages import star_summary
from .models import ResolveRecord
from .planet import planet_surface
from .project_directory import public_stars

PAGE_SIZE = 60
_UNAVAILABLE = "!"
_SIGNALS = (
    ("free", "Free"),
    ("live", "Live at call time"),
    ("verified", "Verified"),
    ("constellation", "Used in constellations"),
)
_SORTS = (("", "Project"), ("skill", "Star name"))
_FAMILIES = tuple(sorted(CAPABILITY_FAMILY_LABELS.items(), key=lambda item: item[1]))


@dataclass(frozen=True, slots=True)
class StarListQuery:
    project: str = ""
    q: str = ""
    families: tuple[str, ...] = ()
    signals: tuple[str, ...] = ()
    sort: str = ""
    page: int = 1

    @classmethod
    def parse(cls, params: QueryParams) -> StarListQuery:
        selected = set(params.get_list("family"))
        try:
            page = int(params.get("page", "1"))
        except ValueError:
            page = 1
        return cls(
            project=params.get("project", "").strip().lower(),
            q=params.get("q", "").strip(),
            families=tuple(key for key, _ in _FAMILIES if key in selected),
            signals=tuple(key for key, _ in _SIGNALS if params.get(key) == "1"),
            sort="skill" if params.get("sort") == "skill" else "",
            page=max(1, page),
        )

    def href(self) -> str:
        params: list[tuple[str, str]] = []
        if self.project:
            params.append(("project", self.project))
        if self.q:
            params.append(("q", self.q))
        params.extend(("family", family) for family in self.families)
        params.extend((signal, "1") for signal in self.signals)
        if self.sort:
            params.append(("sort", self.sort))
        if self.page > 1:
            params.append(("page", str(self.page)))
        return "/stars?" + urlencode(params) if params else "/stars"


def _signals(record: ResolveRecord) -> dict[str, bool]:
    return {
        "free": record.is_free,
        "live": record.freshness == "live_at_call",
        "verified": record.oracle_ok,
        "constellation": bool(record.constellation_memberships),
    }


def _family_labels(record: ResolveRecord) -> tuple[str, ...]:
    return tuple(label for family, label in _FAMILIES if family in record.capability_families)


def _matches(record: ResolveRecord, query: StarListQuery, terms: list[str]) -> bool:
    if query.families and not any(
        family in record.capability_families for family in query.families
    ):
        return False
    if not query.signals and not terms:
        return True
    signals = _signals(record)
    if not all(signals[signal] for signal in query.signals):
        return False
    if not terms:
        return True
    description = record.resolved_description() or ""
    searchable = " ".join(
        (
            record.name,
            description,
            star_summary(record.name, description),
            record.tools_display,
            *_family_labels(record),
            *(label for signal, label in _SIGNALS if signals[signal]),
        )
    ).casefold()
    return all(term in searchable for term in terms)


def star_list_view(query: StarListQuery) -> dict:
    """Filter, sort and count a single eligible snapshot before taking a 60-row slice."""
    records = public_stars()
    projects = sorted({r.namespace for r in records if r.namespace})
    unknown_scope = bool(query.project and query.project not in projects)
    if unknown_scope:
        # Preserve the empty scope in forms and links without echoing an unavailable namespace.
        query = replace(query, project=_UNAVAILABLE)

    terms = query.q.casefold().split()
    matches = [
        record
        for record in records
        if not unknown_scope
        and (not query.project or record.namespace == query.project)
        and _matches(record, query, terms)
    ]
    if query.sort == "skill":
        matches.sort(key=lambda record: (record.short_name.casefold(), record.name))
    else:
        matches.sort(key=lambda record: record.name)
    count = len(matches)
    pages = max(1, (count + PAGE_SIZE - 1) // PAGE_SIZE)
    page = min(query.page, pages)
    start = (page - 1) * PAGE_SIZE
    rows = [
        {
            "name": record.name,
            "href": record.href,
            "description": star_summary(record.name, record.resolved_description() or ""),
            "surface": planet_surface(record.name),
            "capability": " · ".join(_family_labels(record)),
            "tools": record.tools_display,
            "price": record.pricing_label,
            "free": record.is_free,
            "live": record.freshness == "live_at_call",
            "verified": record.oracle_ok,
        }
        for record in matches[start : start + PAGE_SIZE]
    ]
    has_filters = bool(query.families or query.signals)
    return {
        "title": (
            "No Stars in this project"
            if unknown_scope
            else f"Browse Stars in {query.project}"
            if query.project
            else "Browse Stars"
        ),
        "projects": projects,
        "query": query,
        "families": _FAMILIES,
        "signals": _SIGNALS,
        "sorts": _SORTS,
        "unknown_scope": unknown_scope,
        "has_filters": has_filters,
        "clear_project": replace(query, project="", page=1).href() if query.project else "",
        "clear_filters": (
            replace(query, families=(), signals=(), page=1).href() if has_filters else ""
        ),
        "result_count": f"{count} Star" if count == 1 else f"{count} Stars",
        "rows": rows,
        "page": page,
        "pages": pages,
        "previous": replace(query, page=page - 1).href() if page > 1 else "",
        "next": replace(query, page=page + 1).href() if page < pages else "",
    }
