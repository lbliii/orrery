"""orrery-listing/0.2 parse + validation (ADR 0012)."""

from __future__ import annotations

import hashlib
import ipaddress
import json
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

import tldextract

from namespaces.validation import RESERVED_SLUGS, is_valid_slug, normalize_slug

from .skills import SkillDeclaration, parse_skill_declaration

LISTING_SPEC = "orrery-listing/0.2"
LISTING_KINDS = ("endpoint", "skill")
MAX_USE_WHEN = 3
MAX_SUMMARY_LEN = 280
MAX_TOOLS = 24
MAX_TOOL_NAME_LEN = 128
SLUG_FROM_NAME = re.compile(r"^[a-z][a-z0-9-]{1,62}$")


class ListingError(ValueError):
    """Invalid listing document or intake."""

    def __init__(self, code: str, message: str = "") -> None:
        self.code = code
        super().__init__(message or code)


@dataclass(frozen=True, slots=True)
class ListingDocument:
    """Validated listing file (desired name + publisher coordinates)."""

    spec: str
    desired_name: str
    slug: str
    live_name: str
    summary: str
    use_when: tuple[str, ...]
    endpoint: str
    transport: str
    tools: tuple[str, ...]
    content_digest: str
    price_per_call: str | None = None
    key_id: str | None = None
    alg: str = "Ed25519"
    contact: str | None = None
    inputs_summary: str | None = None
    listing_url: str | None = None
    kind: str = "endpoint"
    skill: SkillDeclaration | None = None

    def as_dict(self) -> dict[str, object]:
        return {
            "spec": self.spec,
            "name": self.desired_name,
            "live_name": self.live_name,
            "summary": self.summary,
            "use_when": list(self.use_when),
            "endpoint": self.endpoint,
            "transport": self.transport,
            "tools": list(self.tools),
            "content_digest": self.content_digest,
            "price_per_call": self.price_per_call,
            "key_id": self.key_id,
            "alg": self.alg,
            "contact": self.contact,
            "inputs_summary": self.inputs_summary,
        }


def listing_digest(raw: bytes) -> str:
    """sha256 of the listing bytes (not a Chirp skill digest)."""
    return hashlib.sha256(raw).hexdigest()


def slug_for_desired_name(desired: str) -> str:
    """``publisher/invoice-check`` → ``invoice-check``."""
    name = (desired or "").strip().lower()
    if "/" not in name:
        raise ListingError("invalid_name", "name must be namespace/slug")
    ns, slug = name.split("/", 1)
    ns = normalize_slug(ns)
    slug = normalize_slug(slug)
    if ns in RESERVED_SLUGS:
        raise ListingError("reserved_name", f"cannot claim reserved prefix {ns!r}")
    if not is_valid_slug(ns) or not SLUG_FROM_NAME.fullmatch(slug):
        raise ListingError("invalid_name", "namespace and slug must be DNS labels")
    return slug


def parse_listing(raw: bytes, *, listing_url: str | None = None) -> ListingDocument:
    """Parse and validate listing JSON bytes."""
    if len(raw) > 64 * 1024:
        raise ListingError("too_large", "listing exceeds 64 KiB")
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ListingError("invalid_listing", "listing is not UTF-8 JSON") from exc
    if not isinstance(data, dict):
        raise ListingError("invalid_listing", "listing must be a JSON object")

    spec = _string(data.get("spec"), field="spec").strip()
    if spec != LISTING_SPEC:
        raise ListingError("invalid_listing", f"spec must be {LISTING_SPEC}")

    desired = _string(data.get("name"), field="name").strip()
    slug = slug_for_desired_name(desired)
    summary = _string(data.get("summary"), field="summary").strip()
    if not summary or len(summary) > MAX_SUMMARY_LEN:
        raise ListingError("invalid_listing", "summary required (<=280 chars)")

    use_when = _string_tuple(data.get("use_when"), field="use_when")
    if not use_when or len(use_when) > MAX_USE_WHEN:
        raise ListingError("invalid_listing", "use_when must have 1-3 bullets")

    kind = data.get("kind")
    if kind not in LISTING_KINDS:
        raise ListingError("invalid_listing", 'kind must be "endpoint" or "skill"')
    if kind == "skill":
        return _parse_skill_listing(data, raw, spec, desired, slug, summary, use_when, listing_url)
    if "skill" in data:
        raise ListingError("invalid_listing", "endpoint listings cannot declare skill")

    endpoint = _string(data.get("endpoint"), field="endpoint").strip()
    _require_https_url(endpoint, field="endpoint")
    transport = _string(data.get("transport"), field="transport").strip() or "streamable-http"
    if transport != "streamable-http":
        raise ListingError("invalid_listing", "transport must be streamable-http")

    tools = _string_tuple(data.get("tools"), field="tools")
    if not tools or len(tools) > MAX_TOOLS:
        raise ListingError("invalid_listing", "tools must list 1-24 names")
    if len(set(tools)) != len(tools):
        raise ListingError("invalid_listing", "tools must not repeat a name")
    if any(len(tool) > MAX_TOOL_NAME_LEN for tool in tools):
        raise ListingError(
            "invalid_listing", f"tool names must be at most {MAX_TOOL_NAME_LEN} characters"
        )

    price = data.get("price_per_call")
    key_id = data.get("key_id")
    contact = data.get("contact")
    inputs = data.get("inputs_summary")
    alg = _string(data.get("alg"), field="alg").strip() or "Ed25519"

    return ListingDocument(
        spec=spec,
        desired_name=desired.lower(),
        slug=slug,
        live_name=f"new/{slug}",
        summary=summary,
        use_when=use_when,
        endpoint=endpoint,
        transport=transport,
        tools=tools,
        content_digest=listing_digest(raw),
        price_per_call=_optional_string(price, field="price_per_call"),
        key_id=_optional_string(key_id, field="key_id"),
        alg=alg,
        contact=_optional_string(contact, field="contact"),
        inputs_summary=_optional_string(inputs, field="inputs_summary"),
        listing_url=listing_url,
        kind="endpoint",
    )


_SKILL_LISTING_FIELDS = frozenset({"spec", "kind", "name", "summary", "use_when", "skill"})


def _parse_skill_listing(
    data: dict[str, Any],
    raw: bytes,
    spec: str,
    desired: str,
    slug: str,
    summary: str,
    use_when: tuple[str, ...],
    listing_url: str | None,
) -> ListingDocument:
    extra = sorted(set(data) - _SKILL_LISTING_FIELDS)
    if extra:
        raise ListingError("invalid_listing", f"skill listings cannot declare {', '.join(extra)}")
    skill = parse_skill_declaration(data.get("skill"), slug)
    return ListingDocument(
        spec=spec,
        desired_name=desired.lower(),
        slug=slug,
        live_name=f"new/{slug}",
        summary=summary,
        use_when=use_when,
        endpoint="",
        transport="",
        tools=(),
        content_digest=listing_digest(raw),
        listing_url=listing_url,
        kind="skill",
        skill=skill,
    )


def assert_proof_of_control(listing_url: str, endpoint: str) -> None:
    """Listing URL host and endpoint host must share a registrable domain."""
    _require_https_url(listing_url, field="listing URL")
    _require_https_url(endpoint, field="endpoint")
    listing_host = _hostname(listing_url)
    endpoint_host = _hostname(endpoint)
    if _registrable(listing_host) != _registrable(endpoint_host):
        raise ListingError(
            "proof_of_control",
            "listing URL host and endpoint host must share a domain",
        )


def _string(value: Any, *, field: str) -> str:
    """A JSON string field; missing or null reads as empty. Other types are rejected."""
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ListingError("invalid_listing", f"{field} must be a string")
    return value


def _optional_string(value: Any, *, field: str) -> str | None:
    return _string(value, field=field) or None


def _string_tuple(value: Any, *, field: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list):
        raise ListingError("invalid_listing", f"{field} must be an array of strings")
    out: list[str] = []
    for item in value:
        if not isinstance(item, str):
            raise ListingError("invalid_listing", f"{field} must be an array of strings")
        text = item.strip()
        if not text:
            raise ListingError("invalid_listing", f"{field} entries must be non-empty")
        out.append(text)
    return tuple(out)


#: Offline extractor over the Public Suffix List snapshot bundled with tldextract.
#: Private suffixes (github.io, pages.dev, blogspot.com, ...) count as suffixes, so
#: each tenant under them is its own registrable domain.
_PUBLIC_SUFFIXES = tldextract.TLDExtract(
    suffix_list_urls=(),
    cache_dir=None,
    include_psl_private_domains=True,
)
_LOCAL_SUFFIXES = (".localhost", ".local", ".internal", ".localdomain", ".home.arpa", ".lan")
_LOCAL_NAMES = frozenset({"localhost", "localdomain"})


def _require_https_url(url: str, *, field: str) -> None:
    try:
        parsed = urlparse(url)
        host = parsed.hostname
    except ValueError as exc:
        raise ListingError("invalid_listing", f"{field} must be an https URL") from exc
    if parsed.scheme != "https" or not parsed.netloc or not host:
        raise ListingError("invalid_listing", f"{field} must be an https URL")
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise ListingError("invalid_listing", f"{field} must not include credentials")
    if host.endswith("."):
        raise ListingError("invalid_listing", f"{field} host must not end with a dot")
    if _is_local_or_private_host(host):
        raise ListingError("invalid_listing", f"{field} host must be a public name")


def _is_local_or_private_host(host: str) -> bool:
    name = host.lower()
    try:
        ip = ipaddress.ip_address(name)
    except ValueError:
        return "." not in name or name in _LOCAL_NAMES or name.endswith(_LOCAL_SUFFIXES)
    return not ip.is_global or ip.is_multicast


def _hostname(url: str) -> str:
    host = urlparse(url).hostname
    if not host:
        raise ListingError("invalid_listing", "URL missing host")
    return host.lower()


def _registrable(host: str) -> str:
    """Registrable domain (one label under its public suffix), per the Public Suffix List.

    IP literals and names that are themselves a public suffix have no registrable
    domain; they compare as themselves, so only an identical host matches.
    """
    name = host.lower()
    try:
        return str(ipaddress.ip_address(name))
    except ValueError:
        pass
    return _PUBLIC_SUFFIXES(name).top_domain_under_public_suffix or name


DNS_UNAVAILABLE = "dns_unavailable"
VERIFY_PREFIX = "orrery-verify="
WELL_KNOWN_VERIFY_PATH = "/.well-known/orrery-verify.txt"


def proof_token_for(desired_name: str, endpoint: str) -> str:
    """Deterministic challenge token bound to (desired_name, endpoint)."""
    material = f"{desired_name.strip().lower()}|{endpoint.strip().lower()}"
    digest = hashlib.sha256(material.encode("utf-8")).hexdigest()[:32]
    return f"{VERIFY_PREFIX}{digest}"


def well_known_proof_url(endpoint: str) -> str:
    """HTTPS URL where a publisher can host the well-known proof token."""
    host = _hostname(endpoint)
    return f"https://{host}{WELL_KNOWN_VERIFY_PATH}"


def dns_txt_proof_host(endpoint: str) -> str:
    """DNS TXT record name where a publisher can publish the proof token."""
    return f"_orrery-verify.{_hostname(endpoint)}"


def _contains_proof_token(text: str, expected_token: str) -> bool:
    return any(expected_token in line.strip() for line in (text or "").splitlines())


def verify_proof_of_control(
    listing_url: str,
    endpoint: str,
    *,
    desired_name: str,
    fetch: Any = None,
    dns_txt_lookup: Any = None,
) -> str:
    """Verify domain ownership via same-domain + DNS TXT or well-known challenge.

    Returns "dns_txt" or "well_known" on success; raises ListingError with code
    proof_of_control otherwise.
    """
    assert_proof_of_control(listing_url, endpoint)
    expected = proof_token_for(desired_name, endpoint)
    txt_host = dns_txt_proof_host(endpoint)
    if dns_txt_lookup is None:
        from .dns_txt import dns_txt_lookup as default_dns_txt_lookup

        dns_txt_lookup = default_dns_txt_lookup
    dns_unavailable = False
    try:
        txt_records = dns_txt_lookup(txt_host)
    except ListingError as exc:
        if exc.code != DNS_UNAVAILABLE:
            raise
        # dig is missing or failed: still try the well-known file, but do not
        # report the TXT record as missing when it could not be read.
        dns_unavailable = True
        txt_records = ()
    except Exception:
        txt_records = ()
    if any(expected in str(rec) for rec in txt_records):
        return "dns_txt"

    verify_url = well_known_proof_url(endpoint)
    if fetch is not None:
        try:
            raw = fetch(verify_url)
            text = (
                raw.decode("utf-8", errors="ignore")
                if isinstance(raw, (bytes, bytearray))
                else str(raw)
            )
            if _contains_proof_token(text, expected):
                return "well_known"
        except Exception:
            pass
    else:
        from .fetch import fetch_and_cap

        try:
            raw = fetch_and_cap(verify_url)
            if _contains_proof_token(raw.decode("utf-8", errors="ignore"), expected):
                return "well_known"
        except ListingError:
            pass

    if dns_unavailable:
        raise ListingError(
            DNS_UNAVAILABLE,
            f"Could not read DNS TXT {txt_host} because dig is unavailable or failed, "
            f"and {verify_url} did not publish {expected}.",
        )
    raise ListingError(
        "proof_of_control",
        f"Domain ownership proof missing for {desired_name}. "
        f"Publish {expected} at DNS TXT {txt_host} or {verify_url}.",
    )
