"""Query and page the eligible public catalog for the Stars list."""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, replace
from urllib.parse import urlencode

from chirp.http.query import QueryParams

from sky.activity import WeeklyActivity, WeeklyTotal
from stars._core.definition import CAPABILITY_FAMILY_LABELS

from .discovery_pages import star_summary
from .models import ResolveRecord
from .planet import planet_surface
from .project_directory import public_stars

PAGE_SIZE = 60
# Register the bodies on the three engraved rings, leaving the namespace clear.
_ORBIT_POSITIONS = (
    (120, 137),
    (247, 69),
    (352, 128),
    (413, 248),
    (315, 350),
    (185, 404),
    (82, 259),
)
# The fixed-pixel weekly illustrations need clearance at the narrowest dial.
_ACTIVITY_POSITIONS = ((19, 29), (49, 16), (79, 28), (84, 61), (66, 83), (34, 84), (15, 64))
_ORBIT_SLOTS = (
    (2,),
    (1, 5),
    (1, 4, 6),
    (1, 3, 5, 6),
    (0, 1, 3, 4, 6),
    (0, 1, 2, 3, 4, 6),
    (0, 1, 2, 3, 4, 5, 6),
)
_ORBIT_SIZE = len(_ORBIT_POSITIONS)
_UNAVAILABLE = "!"
_SIGNALS = (
    ("free", "Free"),
    ("live", "Live at call time"),
    ("verified", "Verified"),
    ("constellation", "Used in constellations"),
)
_SORTS = (("", "Project"), ("skill", "Star name"))
_ACTIVITY_SORTS = (("recent", "Weekly resolves"), ("gain", "Weekly gain"))
_ACTIVITY_SORT_KEYS = frozenset(key for key, _ in _ACTIVITY_SORTS)
_NO_HISTORY = WeeklyTotal("unknown")
_COVERAGE_LABELS = {
    "unknown": ("Awaiting history", "No history"),
    "gap": ("Coverage gap", "Gap"),
    "suppressed": ("Below reporting threshold", "Low total"),
    "quarantined": ("Activity withheld", "Withheld"),
}
_FAMILIES = tuple(sorted(CAPABILITY_FAMILY_LABELS.items(), key=lambda item: item[1]))
WeeklyReader = Callable[[set[str]], dict[str, WeeklyActivity]]


@dataclass(frozen=True, slots=True)
class StarActivityPresentation:
    enabled: bool
    weekly: WeeklyReader | None


@dataclass(frozen=True, slots=True)
class StarListQuery:
    project: str = ""
    q: str = ""
    families: tuple[str, ...] = ()
    signals: tuple[str, ...] = ()
    sort: str = ""
    page: int = 1
    activity: str = ""

    @classmethod
    def parse(cls, params: QueryParams, *, activity_enabled: bool = False) -> StarListQuery:
        selected = set(params.get_list("family"))
        try:
            page = int(params.get("page", "1"))
        except ValueError:
            page = 1
        sort = params.get("sort", "")
        if sort != "skill" and not (activity_enabled and sort in _ACTIVITY_SORT_KEYS):
            sort = ""
        return cls(
            project=params.get("project", "").strip().lower(),
            q=params.get("q", "").strip(),
            families=tuple(key for key, _ in _FAMILIES if key in selected),
            signals=tuple(key for key, _ in _SIGNALS if params.get(key) == "1"),
            sort=sort,
            activity="weekly" if activity_enabled and params.get("activity") == "weekly" else "",
            page=max(1, page),
        )

    def href(self, *, map_view: bool = False, sky: str = "", selected: str = "") -> str:
        params: list[tuple[str, str]] = []
        if self.project:
            params.append(("project", self.project))
        if self.q:
            params.append(("q", self.q))
        params.extend(("family", family) for family in self.families)
        params.extend((signal, "1") for signal in self.signals)
        if self.activity:
            params.append(("activity", self.activity))
        if self.sort:
            params.append(("sort", self.sort))
        if self.page > 1:
            params.append(("page", str(self.page)))
        if map_view:
            params.append(("view", "map"))
        if sky:
            params.append(("sky", sky))
        if selected:
            params.append(("selected", selected))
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


def _results(query: StarListQuery) -> tuple[StarListQuery, list[str], list[ResolveRecord]]:
    """Apply List and Map constraints to the same public catalog snapshot."""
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
    return query, projects, matches


def _read_weekly(
    weekly: WeeklyReader | None, records: list[ResolveRecord]
) -> dict[str, WeeklyActivity]:
    return weekly({record.name for record in records}) if weekly and records else {}


def _activity_order(
    query: StarListQuery, matches: list[ResolveRecord], weekly: WeeklyReader | None
) -> dict[str, WeeklyActivity] | None:
    if query.sort not in _ACTIVITY_SORT_KEYS:
        return None
    activity = _read_weekly(weekly, matches)

    def key(record: ResolveRecord) -> tuple[bool, int, str]:
        item = activity.get(record.name)
        score = (item.delta if query.sort == "gain" else item.recent.count) if item else None
        return score is None, -(score or 0), record.name

    matches.sort(key=key)
    return activity


@dataclass(frozen=True, slots=True)
class _ActivityReadout:
    diameter: int
    status: str = ""
    short_status: str = ""
    recent: str = ""
    compact_recent: str = ""
    previous: str = ""
    delta: str = ""
    compact_delta: str = ""
    comparison_status: str = ""
    growth: bool = False


def _compact_count(count: int) -> str:
    for scale, unit in ((1_000_000_000, "B"), (1_000_000, "M"), (1_000, "K")):
        if count >= scale:
            return f"{count / scale:.1f}".removesuffix(".0") + unit
    return str(count)


def _activity_view(item: WeeklyActivity | None) -> _ActivityReadout:
    recent = item.recent if item else _NO_HISTORY
    previous = item.previous if item else _NO_HISTORY
    if recent.count is None:
        status, short_status = _COVERAGE_LABELS[recent.state]
        return _ActivityReadout(40, status=status, short_status=short_status)

    diameter = round(24 + 40 * math.log1p(min(100, recent.count)) / math.log(101))
    delta = item.delta if item else None
    if delta is None:
        return _ActivityReadout(
            diameter,
            recent=f"{recent.count:,}",
            compact_recent=_compact_count(recent.count),
            comparison_status=_COVERAGE_LABELS[previous.state][0],
        )

    sign = "+" if delta > 0 else "-" if delta < 0 else ""
    return _ActivityReadout(
        diameter,
        recent=f"{recent.count:,}",
        compact_recent=_compact_count(recent.count),
        previous=f"{previous.count:,}",
        delta=f"{sign}{abs(delta):,}",
        compact_delta=sign + _compact_count(abs(delta)) if delta else "±0",
        growth=delta > 0,
    )


def _visible_activity(
    query: StarListQuery,
    records: list[ResolveRecord],
    weekly: WeeklyReader | None,
    activity: dict[str, WeeklyActivity] | None,
) -> dict[str, _ActivityReadout]:
    if not query.activity:
        return {}
    if activity is None:
        activity = _read_weekly(weekly, records)
    return {record.name: _activity_view(activity.get(record.name)) for record in records}


def _selected_index(matches: list[ResolveRecord], selected: str) -> int | None:
    return next((i for i, row in enumerate(matches) if row.name == selected), None)


def _page_count(count: int, size: int) -> int:
    return max(1, (count + size - 1) // size)


def _list_url(query: StarListQuery, index: int, selected: str) -> str:
    return replace(query, page=index // PAGE_SIZE + 1).href(selected=selected)


def star_list_view(
    query: StarListQuery,
    selected: str = "",
    *,
    activity_enabled: bool = False,
    weekly: WeeklyReader | None = None,
) -> dict:
    """Filter, sort and count a single eligible snapshot before taking a 60-row slice."""
    query, projects, matches = _results(query)
    activity = _activity_order(query, matches, weekly)
    selected_index = _selected_index(matches, selected)
    if selected_index is not None:
        query = replace(query, page=selected_index // PAGE_SIZE + 1)
    unknown_scope = query.project == _UNAVAILABLE
    count = len(matches)
    pages = _page_count(count, PAGE_SIZE)
    page = min(query.page, pages)
    start = (page - 1) * PAGE_SIZE
    page_records = matches[start : start + PAGE_SIZE]
    visible = _visible_activity(query, page_records, weekly, activity)
    rows = [
        {
            "name": record.name,
            "selected": selected_index is not None and record.name == selected,
            "href": record.href,
            "description": star_summary(record.name, record.resolved_description() or ""),
            "surface": planet_surface(record.name),
            "activity": visible.get(record.name),
            "capability": " · ".join(_family_labels(record)),
            "tools": record.tools_display,
            "price": record.pricing_label,
            "free": record.is_free,
            "live": record.freshness == "live_at_call",
            "verified": record.oracle_ok,
        }
        for record in page_records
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
        "sorts": _SORTS + _ACTIVITY_SORTS if activity_enabled else _SORTS,
        "activity_enabled": activity_enabled,
        "activity_response": bool(query.activity or query.sort in _ACTIVITY_SORT_KEYS),
        "unknown_scope": unknown_scope,
        "has_filters": has_filters,
        "clear_project": replace(query, project="", page=1).href() if query.project else "",
        "clear_filters": (
            replace(query, families=(), signals=(), page=1).href() if has_filters else ""
        ),
        "result_count": f"{count} Star" if count == 1 else f"{count} Stars",
        "rows": rows,
        "map_href": replace(query, page=page).href(
            map_view=True,
            selected=selected if selected_index is not None else "",
        ),
        "page": page,
        "pages": pages,
        "previous": replace(query, page=page - 1).href() if page > 1 else "",
        "next": replace(query, page=page + 1).href() if page < pages else "",
    }


def sky_map_view(
    query: StarListQuery,
    sky: str,
    selected: str,
    *,
    activity_enabled: bool = False,
    weekly: WeeklyReader | None = None,
) -> dict:
    """Locate a project and one orbit, keeping the full List result order."""
    query, _, matches = _results(query)
    activity = _activity_order(query, matches, weekly)
    controls = {
        "activity_enabled": activity_enabled,
        "activity_response": bool(query.activity or query.sort in _ACTIVITY_SORT_KEYS),
        "sorts": _SORTS + _ACTIVITY_SORTS if activity_enabled else _SORTS,
    }
    page = min(query.page, _page_count(len(matches), PAGE_SIZE))
    query = replace(query, page=page)
    projects: dict[str, list[ResolveRecord]] = defaultdict(list)
    list_indexes = {}
    for index, record in enumerate(matches):
        if record.namespace:
            projects[record.namespace].append(record)
            list_indexes[record.name] = index

    namespaces = sorted(projects)
    if not sky and projects:
        origin = _selected_index(matches, selected)
        if origin is None:
            start = (page - 1) * PAGE_SIZE
            origin = next(
                (
                    i
                    for i, row in enumerate(matches[start : start + PAGE_SIZE], start)
                    if row.namespace
                ),
                None,
            )
        if origin is not None and matches[origin].namespace:
            sky = matches[origin].namespace
            selected = matches[origin].name
        else:
            sky = namespaces[0]

    if sky not in projects:
        return {
            **controls,
            "query": query,
            "list_href": query.href(),
            "unknown_scope": query.project == _UNAVAILABLE or bool(sky and namespaces),
            "planets": [],
        }

    def map_href(namespace: str, name: str = "") -> str:
        return query.href(map_view=True, sky=namespace, selected=name)

    records = projects[sky]
    index = _selected_index(records, selected)
    index = index if index is not None else 0
    record = records[index]
    orbit = index // _ORBIT_SIZE
    start = orbit * _ORBIT_SIZE
    orbit_records = records[start : start + _ORBIT_SIZE]
    visible = _visible_activity(query, orbit_records, weekly, activity)
    planets = [
        {
            "name": body.name,
            "short_name": body.short_name,
            "surface": planet_surface(body.name),
            "activity": visible.get(body.name),
            "left": _ACTIVITY_POSITIONS[slot][0],
            "top": _ACTIVITY_POSITIONS[slot][1],
            "x": _ORBIT_POSITIONS[slot][0],
            "y": _ORBIT_POSITIONS[slot][1],
            "selected": body.name == record.name,
            "href": map_href(sky, body.name),
        }
        for body, slot in zip(orbit_records, _ORBIT_SLOTS[len(orbit_records) - 1], strict=True)
    ]

    position = namespaces.index(sky)
    return {
        **controls,
        "query": query,
        "sky": sky,
        "projects": [{"name": name, "href": map_href(name)} for name in namespaces],
        "position": position + 1,
        "count": len(namespaces),
        "previous_project": map_href(namespaces[position - 1]) if position else "",
        "next_project": (
            map_href(namespaces[position + 1]) if position + 1 < len(namespaces) else ""
        ),
        "planets": planets,
        "orbit_start": start + 1,
        "orbit_end": start + len(planets),
        "star_count": len(records),
        "previous_orbit": map_href(sky, records[start - _ORBIT_SIZE].name) if start else "",
        "next_orbit": (
            map_href(sky, records[start + _ORBIT_SIZE].name)
            if start + _ORBIT_SIZE < len(records)
            else ""
        ),
        "selected": record.name,
        "selected_activity": visible.get(record.name),
        "description": star_summary(record.name, record.resolved_description() or ""),
        "detail_href": record.href,
        "list_href": _list_url(query, list_indexes[record.name], record.name) + "#selected-star",
    }
