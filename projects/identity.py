"""Stable account identity established through GitHub sign-in."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import ClassVar

GITHUB_ISSUER = "https://github.com"


@dataclass(frozen=True, slots=True)
class GitHubIdentity:
    subject: str
    issuer: ClassVar[str] = GITHUB_ISSUER

    def __post_init__(self) -> None:
        if not isinstance(self.subject, str) or not re.fullmatch(r"[1-9][0-9]*", self.subject):
            raise ValueError("GitHub subject must be a canonical positive decimal ID")
