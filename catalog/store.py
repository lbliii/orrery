"""In-memory resolve catalog — the ``resolve(name)`` lookup.

``Catalog`` is a thin, deterministic index over :class:`ResolveRecord` seeds.
It is the server-side half of the resolver mock's client behavior in
``design/motion.js`` (exact namespaced name, or a bare name in ``orrery/``).
Gaze discovery (``match`` / ``search`` / ``describe`` / ``list_constellations``)
reads the same index — one seed list, two product surfaces.
"""

from __future__ import annotations

from typing import Protocol

from psycopg import OperationalError

from .dns import mcp_url
from .fixtures import CONSTELLATION_SEEDS
from .gaze import (
    GAZE_NODE_TOOLS,
    GazeHit,
    GazeNode,
    _tokens,
    clamp_gaze_limit,
    hit_from_record,
    is_reactive_record,
    records_for_gaze_node,
    score_record,
    tool_hit,
)
from .models import ResolveRecord
from .retrieval import EmbeddingGazeRetriever, active_retriever, retrieval_enabled

PUBLIC_NAMESPACE = "orrery"


class ProjectPublicationSource(Protocol):
    def public_records(self) -> tuple[ResolveRecord, ...]: ...


class Catalog:
    """A resolvable index of skill records keyed by name."""

    def __init__(self, records: tuple[ResolveRecord, ...] = CONSTELLATION_SEEDS) -> None:
        self._projects: ProjectPublicationSource | None = None
        self.reload(records)

    def reload(self, records: tuple[ResolveRecord, ...]) -> None:
        """Replace index contents in place (keeps importers on the same instance)."""
        # Some callers preserve existing rows during writes. A project row is
        # always loaded from its committed generation, never from that copy.
        self._records = tuple(r for r in records if r.index_tier != "project")
        self._by_name = {r.name: r for r in self._records}
        self._by_lower = {r.name.lower(): r for r in self._records}

    def _project_records(self) -> tuple[ResolveRecord, ...]:
        if self._projects is None:
            return ()
        try:
            return tuple(
                r
                for r in self._projects.public_records()
                if r.visibility == "public"
                and r.kind == "star"
                and r.name.lower() not in self._by_lower
            )
        except OperationalError:
            return ()

    def all(self) -> tuple[ResolveRecord, ...]:
        return self._records + self._project_records()

    def public_records(self) -> tuple[ResolveRecord, ...]:
        """Records visible in the public resolver zone (public rows only)."""
        return tuple(r for r in self.all() if r.visibility == "public")

    def public_stars(self, namespace: str | None = None) -> tuple[ResolveRecord, ...]:
        """Browseable Stars, optionally limited to one exact namespace."""
        return tuple(
            record
            for record in self.public_records()
            if record.kind == "star"
            and record.index_tier in (None, "project")
            and (namespace is None or record.namespace == namespace)
        )

    def activity_public_stars(self) -> tuple[ResolveRecord, ...]:
        """Read public Stars for activity without interpreting source failure as delisting."""
        projects = self._projects.public_records() if self._projects is not None else ()
        return tuple(
            record
            for record in (*self._records, *projects)
            if record.visibility == "public"
            and record.kind == "star"
            and (
                record.index_tier is None
                or (record.index_tier == "project" and record.name.lower() not in self._by_lower)
            )
        )

    def get(self, name: str) -> ResolveRecord | None:
        return self._by_name.get(name) or next(
            (r for r in self._project_records() if r.name == name), None
        )

    def resolve(self, query: str) -> ResolveRecord | None:
        """Resolve a lookup string to exactly one record, or ``None``.

        Accepts ``namespace/name`` or a bare ``name`` (qualified to the public
        ``orrery/`` namespace), with an optional ``@version`` or
        ``@sha256:…`` pin. Resolve is exact ("DNS is sacred", ADR 0013): no
        short-name guessing across namespaces and no substring fallback —
        fuzzy matching belongs to gaze. A pin that does not match the record's
        version or content digest is a miss, never silently dropped.
        """
        q = (query or "").strip().lower()
        if not q:
            return None
        name, _, pin = q.partition("@")
        if "/" not in name:
            name = f"{PUBLIC_NAMESPACE}/{name}"
        record = self._by_lower.get(name)
        if record is None and not name.startswith(f"{PUBLIC_NAMESPACE}/"):
            record = next((r for r in self._project_records() if r.name.lower() == name), None)
        if record is None or not pin:
            return record
        if pin in {(record.version or "").lower(), record.content_digest.lower()}:
            return record
        return None

    # ------------------------------------------------------------------
    # Gaze discovery (issues #22 / #23)
    # ------------------------------------------------------------------

    def records_for_node(self, node: str | None = None) -> tuple[ResolveRecord, ...]:
        """Records visible under a gaze node id (``public`` / namespace / …)."""
        return records_for_gaze_node(self.all(), node)

    def match(
        self,
        intent: str,
        *,
        node: str = "public",
        limit: int | None = None,
    ) -> tuple[GazeHit, ...]:
        """Rank catalog records for an agent intent (bounded shortlist)."""
        cap = clamp_gaze_limit(limit)
        pool = self.records_for_node(node)
        retriever = active_retriever() if retrieval_enabled() else None
        if isinstance(retriever, EmbeddingGazeRetriever):
            # The embedding ranking replaces lexical scores entirely, so skip scoring.
            by_name = {record.name: record for record in pool}
            ranked_names = retriever.retrieve(intent, pool)
            hits = [hit_from_record(by_name[name]) for name in ranked_names if name in by_name]
            return tuple(hits[:cap])
        tokens = _tokens(intent)
        scored: list[tuple[int, ResolveRecord]] = []
        for record in pool:
            score = score_record(record, tokens)
            if score > 0:
                scored.append((score, record))
        if retriever is not None:
            by_name = {record.name: record for record in pool}
            seen = {record.name for _, record in scored}
            for name in retriever.retrieve(intent, pool):
                record = by_name.get(name)
                if record is None or name in seen:
                    continue
                seen.add(name)
                scored.append((score_record(record, tokens), record))
        scored.sort(key=lambda item: (-item[0], bool(item[1].index_tier), item[1].name))
        return tuple(hit_from_record(record) for _, record in scored[:cap])

    def search(
        self,
        query: str,
        *,
        node: str | None = None,
        limit: int | None = None,
    ) -> tuple[GazeHit, ...]:
        """Substring search over name + description + agent card text."""
        cap = clamp_gaze_limit(limit)
        q = (query or "").strip().lower()
        pool = self.records_for_node(node)
        if not q:
            return tuple(hit_from_record(r) for r in pool[:cap])

        def _matches(record: ResolveRecord) -> bool:
            if q in record.name.lower():
                return True
            if q in (record.resolved_description() or "").lower():
                return True
            card = record.agent_card
            return card is not None and q in card.searchable_text()

        hits: list[GazeHit] = []
        for record in pool:
            if _matches(record):
                hits.append(hit_from_record(record))
                if len(hits) == cap:
                    break
        return tuple(hits)

    def describe(self, name: str) -> dict[str, object]:
        """Richer manifest-ish metadata without executing tools."""
        record = self.resolve(name)
        if record is None:
            return {"error": "not_found", "name": name, "status": "not_found"}
        payload: dict[str, object] = {
            "name": record.name,
            "version": record.version,
            "kind": record.kind,
            "visibility": record.visibility,
            "description": record.resolved_description(),
            "endpoint": record.endpoint,
            "content_digest": record.content_digest,
            "key_id": record.key_id,
            "price_per_call": record.price_per_call,
            "oracle_ok": record.oracle_ok,
            "tools": list(record.tools),
            "href": record.href,
            "provider_card": record.provider_card.as_dict() if record.provider_card else None,
            "agent_card": record.agent_card.as_dict() if record.agent_card else None,
            "status": "ok",
        }
        if record.index_tier:
            payload["index_tier"] = record.index_tier
        if record.index_tier == "newcomer":
            payload["rate_after_verify"] = (
                "After you seal, rate_listing (useful | stale | broken | wrong-price)."
            )
        if record.kind == "constellation":
            from .constellation import policy_for

            graph = policy_for(record.name)
            if graph is not None:
                payload["policy_digest"] = record.content_digest
                payload["policy_nodes"] = [n.id for n in graph.nodes]
                payload["policy_edges"] = [
                    {"source": e.source, "target": e.target, "kind": e.kind} for e in graph.edges
                ]
            card = record.agent_card
            if card is not None:
                if card.run_contract is not None:
                    payload["run_contract"] = dict(card.run_contract)
                if card.graph_summary is not None:
                    payload["graph_summary"] = card.graph_summary
                if card.dispositions is not None:
                    payload["dispositions"] = list(card.dispositions)
                if card.member_stars is not None:
                    payload["member_stars"] = [dict(item) for item in card.member_stars]
        return payload

    def list_constellations(self, *, node: str | None = None) -> tuple[GazeHit, ...]:
        """Constellation-kind records (optionally scoped to a gaze node)."""
        pool = self.records_for_node(node)
        return tuple(hit_from_record(r) for r in pool if r.kind == "constellation")

    def gaze_nodes(self) -> tuple[GazeNode, ...]:
        """Console node tabs: public sky, namespace, then a constellation node."""
        project_prefixes = {
            r.namespace
            for r in self.public_stars()
            if r.namespace and (r.index_tier == "project" or r.namespace == PUBLIC_NAMESPACE)
        }
        namespaces = sorted(
            {r.namespace for r in self._records if r.namespace and r.visibility == "private"}
        )
        nodes: list[GazeNode] = [
            GazeNode(
                id="public",
                label="Public sky",
                url=mcp_url("/gaze"),
                scope="orrery/*",
                tools=GAZE_NODE_TOOLS,
            )
        ]
        if any((r.namespace or "").lower() == "new" for r in self._records):
            nodes.append(
                GazeNode(
                    id="new",
                    label="Newcomer shelf",
                    url=mcp_url("/gaze", namespace="new"),
                    scope="new/*",
                    tools=GAZE_NODE_TOOLS,
                )
            )
        for ns in sorted(project_prefixes - {"public", "new", "docs"}):
            nodes.append(
                GazeNode(
                    id=ns,
                    label=ns,
                    url=mcp_url("/gaze"),
                    scope=f"{ns}/*",
                    tools=GAZE_NODE_TOOLS,
                    public_project=True,
                )
            )
        for ns in sorted(set(namespaces) - project_prefixes):
            nodes.append(
                GazeNode(
                    id=ns,
                    label=f"{ns} namespace",
                    url=mcp_url("/gaze", namespace=ns),
                    scope=f"{ns}/*",
                    tools=GAZE_NODE_TOOLS,
                )
            )
        # Constellation node: first constellation's tools (progressive disclosure).
        constellation = next(
            (r for r in self._records if r.kind == "constellation"),
            None,
        )
        if constellation is not None:
            nodes.append(
                GazeNode(
                    id="docs",
                    label=f"{constellation.short_name} node",
                    url=constellation.endpoint,
                    scope="constellation",
                    tools=constellation.tools or ("run", "status"),
                )
            )
        return tuple(nodes)

    def hits_for_node(
        self,
        node_id: str,
        *,
        intent: str = "",
        limit: int | None = None,
    ) -> tuple[GazeHit, ...]:
        """Hits shown for a console node (records or constellation tools)."""
        key = (node_id or "public").strip().lower()
        if key == "docs":
            constellation = next(
                (r for r in self._records if r.kind == "constellation"),
                None,
            )
            if constellation is None:
                return ()
            tools = constellation.tools or ("run", "status")
            return tuple(tool_hit(t, constellation=constellation) for t in tools)
        if intent.strip():
            return self.match(intent, node=key, limit=limit)
        cap = clamp_gaze_limit(limit)
        records = self.records_for_node(key)
        ordered = tuple(
            sorted(
                records,
                key=lambda record: (
                    bool(record.index_tier),
                    not is_reactive_record(record),
                    record.name,
                ),
            )
        )
        return tuple(hit_from_record(r) for r in ordered[:cap])


#: Process-wide catalog; refreshed from live manifests after publish-oracle.
CATALOG = Catalog()


def replace_catalog(records: tuple[ResolveRecord, ...]) -> Catalog:
    """Refresh the process-wide catalog after publish-oracle manifest sync."""
    CATALOG.reload(records)
    return CATALOG


def configure_project_publication(source: ProjectPublicationSource | None) -> None:
    """Read project eligibility from the configured durable source on every catalog query."""
    CATALOG._projects = source
