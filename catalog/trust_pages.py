"""Existing discovery metadata for the public trust pages."""

from typing import TypedDict

from discovery import GITHUB_REPO, SECURITY_CONTACT, SUPPORT_CONTACT, configured_public_origin

from .dns import DEFAULT_MCP_HOST


class TrustPageLinks(TypedDict):
    public_origin: str
    security_contact: str
    support_contact: str
    issues: str


def trust_page_links() -> TrustPageLinks:
    return {
        "public_origin": configured_public_origin() or f"https://{DEFAULT_MCP_HOST}",
        "security_contact": SECURITY_CONTACT,
        "support_contact": SUPPORT_CONTACT,
        "issues": f"{GITHUB_REPO}/issues",
    }
