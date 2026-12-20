"""Authoritative publication continuity for controller-observed public built-ins."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from typing import Any, TypedDict
from urllib.parse import urlsplit
from uuid import uuid4

import psycopg
from psycopg.types.json import Jsonb

from catalog.models import ResolveRecord
from namespaces.validation import is_valid_slug
from sky.activity_storage import PublicationActivity

_MAX_REVISION = 2**63 - 1

_SCHEMA = """
CREATE TABLE IF NOT EXISTS serving_publication_state (
    singleton BOOLEAN PRIMARY KEY CHECK (singleton),
    revision BIGINT CHECK (revision > 0),
    active JSONB,
    last_now DOUBLE PRECISION NOT NULL DEFAULT 0
);
INSERT INTO serving_publication_state (singleton) VALUES (TRUE) ON CONFLICT DO NOTHING;
"""


class PublicationError(ValueError):
    """The observation cannot supply publication evidence."""


class _Active(TypedDict):
    source: str
    fingerprint: str
    generation: str
    since: float


def _builtin_name(name: str) -> bool:
    return (
        isinstance(name, str)
        and name.startswith("orrery/")
        and is_valid_slug(name.removeprefix("orrery/"))
    )


def _fingerprint(*values: str) -> str:
    return hashlib.sha256(json.dumps(values).encode("ascii")).hexdigest()


def _identity(record: ResolveRecord) -> tuple[str, str]:
    publisher = record.provider_card.publisher if record.provider_card else None
    endpoint = record.endpoint
    digest = record.content_digest
    if (
        not isinstance(publisher, str)
        or not publisher.strip()
        or not isinstance(endpoint, str)
        or any(char.isspace() for char in endpoint)
        or "?" in endpoint
        or "#" in endpoint
        or not isinstance(digest, str)
        or not digest.strip()
    ):
        raise PublicationError("public built-in lacks a complete source identity")
    try:
        url = urlsplit(endpoint)
        host, port = url.hostname, url.port
    except ValueError:
        raise PublicationError("invalid public built-in endpoint") from None
    if url.scheme not in ("mcp", "https") or not host or url.username is not None:
        raise PublicationError("invalid public built-in endpoint")
    # The source stays stable across content releases. The complete fingerprint
    # separately distinguishes conflicting observations of the same revision.
    source = _fingerprint(url.scheme, host, str(port), url.path, publisher)
    return source, _fingerprint(source, digest)


def _observed_builtins(
    records: Sequence[ResolveRecord] | None, expected: frozenset[str], complete: bool
) -> dict[str, tuple[str, str]]:
    if (
        complete is not True
        or not isinstance(records, Sequence)
        or isinstance(records, (str, bytes, bytearray))
        or not isinstance(expected, frozenset)
        or not all(map(_builtin_name, expected))
    ):
        raise PublicationError("catalog observation is incomplete")
    observed = {}
    private_names = set()
    for record in records:
        if not isinstance(record, ResolveRecord):
            raise PublicationError("catalog observation contains an invalid record")
        if record.index_tier is not None or record.kind != "star":
            continue
        if record.visibility == "private":
            if _builtin_name(record.name):
                private_names.add(record.name)
            continue
        if (
            record.visibility != "public"
            or not _builtin_name(record.name)
            or record.name in observed
        ):
            raise PublicationError("catalog observation has ambiguous built-in eligibility")
        observed[record.name] = _identity(record)
    if observed.keys() != expected or private_names.intersection(observed):
        raise PublicationError("catalog observation disagrees with expected public built-ins")
    return observed


def _evidence(active: dict[str, _Active]) -> dict[str, PublicationActivity]:
    return {
        name: PublicationActivity(name, item["generation"], item["since"])
        for name, item in active.items()
    }


class ServingPublications:
    """Persist the public catalog observed by one trusted deployment authority.

    The controller supplies positive, consecutively allocated revisions and an
    independent expected set. It retries an observation with the same revision
    and calls observe even for a failed observation
    (complete=False) or a verified empty catalog (complete=True, records=()).
    On any error the controller must withhold evidence from that observation.
    """

    def __init__(self, database_url: str) -> None:
        self._database_url = database_url
        self._initialized = False

    @contextmanager
    def _transaction(self) -> Iterator[psycopg.Connection[Any]]:
        with psycopg.connect(self._database_url, connect_timeout=5) as conn:
            conn.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
            conn.execute("SET LOCAL statement_timeout = '5s'")
            yield conn

    def initialize(self) -> None:
        with self._transaction() as conn:
            conn.execute(
                """SELECT pg_advisory_xact_lock(
                    hashtext('orrery-serving-publications-v1'), hashtext(current_schema())
                )"""
            )
            conn.execute(_SCHEMA)
        self._initialized = True

    def observe(
        self,
        revision: int,
        *,
        records: Sequence[ResolveRecord] | None,
        expected_builtins: frozenset[str],
        complete: bool,
        baseline: bool = False,
    ) -> dict[str, PublicationActivity]:
        """Accept a whole catalog and return the current mapping for evidence.

        A stale revision is rejected without changing authority. A conflict,
        gap, or incomplete revision retires all unverifiable generations and
        requires a strictly newer complete observation marked baseline=True.
        """
        if type(revision) is not int or not 0 < revision <= _MAX_REVISION:
            raise PublicationError("expected a positive ordered catalog revision")
        if not self._initialized:
            self.initialize()
        with self._transaction() as conn:
            row = conn.execute(
                "SELECT revision, active, last_now FROM serving_publication_state FOR UPDATE"
            ).fetchone()
            if row is None:
                raise PublicationError("publication state is missing")
            current, active, last_now = row
            if current is not None and revision < current:
                raise PublicationError("stale catalog revision")
            try:
                observed = _observed_builtins(records, expected_builtins, complete)
                if (
                    active is None
                    and current is not None
                    and (baseline is not True or revision == current)
                ):
                    raise PublicationError("publication history requires a fresh baseline")
                if active is not None and revision == current:
                    if observed == {
                        name: (item["source"], item["fingerprint"]) for name, item in active.items()
                    }:
                        return _evidence(active)
                    raise PublicationError("conflicting catalog revision")
                if active is not None and revision != current + 1:
                    raise PublicationError("skipped catalog revision")
                now = conn.execute(
                    "SELECT extract(epoch FROM clock_timestamp())::float8"
                ).fetchone()[0]
                if now < last_now:
                    raise PublicationError("publication database clock moved backward")
            except PublicationError as error:
                # Commit the fence and remove unverifiable names before notifying the controller.
                conn.execute(
                    "UPDATE serving_publication_state SET revision = %s, active = NULL",
                    (revision,),
                )
                rejected = error
            else:
                updated: dict[str, _Active] = {}
                for name, (source, fingerprint) in observed.items():
                    previous = active.get(name) if active is not None else None
                    continuous = previous is not None and previous["source"] == source
                    updated[name] = {
                        "source": source,
                        "fingerprint": fingerprint,
                        "generation": previous["generation"] if continuous else uuid4().hex,
                        "since": previous["since"] if continuous else now,
                    }
                conn.execute(
                    """UPDATE serving_publication_state
                       SET revision = %s, active = %s, last_now = %s""",
                    (revision, Jsonb(updated), now),
                )
                return _evidence(updated)
        raise rejected
