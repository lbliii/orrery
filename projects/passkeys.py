"""Server-side passkey ceremonies for existing GitHub-backed maintainer accounts."""

import json
import re
from base64 import b64decode
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from secrets import compare_digest, token_urlsafe
from typing import Any, Protocol
from urllib.parse import urlsplit

from chirp.middleware.sessions import get_session
from chirp.security import passkeys
from webauthn.helpers import (
    bytes_to_base64url,
    decode_credential_public_key,
    decoded_public_key_to_cryptography,
)
from webauthn.helpers.exceptions import WebAuthnException

from projects.credentials import Ceremony, PostgresPasskeys, StoredPasskey

_BROWSER_SESSION_KEY = "project_passkey_browser"
_B64URL = re.compile(r"[A-Za-z0-9_-]+")
_MAX_CREDENTIAL_ID_BYTES = 1023
_VERIFICATION_ERROR = "Passkey response could not be verified."


class _VerifiedIdentity(Protocol):
    @property
    def subject(self) -> str: ...


class _VerifiedSession(Protocol):
    @property
    def identity(self) -> _VerifiedIdentity: ...


def _decode(value: Any) -> bytes:
    if not isinstance(value, str) or not _B64URL.fullmatch(value):
        raise passkeys.PasskeyVerificationError(_VERIFICATION_ERROR)
    try:
        decoded = b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True)
    except ValueError:
        raise passkeys.PasskeyVerificationError(_VERIFICATION_ERROR) from None
    if bytes_to_base64url(decoded) != value:
        raise passkeys.PasskeyVerificationError(_VERIFICATION_ERROR)
    return decoded


def parse_passkey_id(value: str) -> bytes:
    credential_id = _decode(value)
    if len(credential_id) > _MAX_CREDENTIAL_ID_BYTES:
        raise passkeys.PasskeyVerificationError(_VERIFICATION_ERROR)
    return credential_id


class ProjectPasskeys:
    """Adapter for a trusted Chirp session and the GitHub session service.

    Supply the server-side `PostgresSessions.require_recent_github` callback
    and pass it the current session token for credential management. Mounting
    code owns request limits, CSRF and session issuance.
    """

    def __init__(
        self,
        store: PostgresPasskeys,
        *,
        origin: str,
        rp_id: str,
        require_recent_github: Callable[[str], _VerifiedSession],
    ) -> None:
        parsed = urlsplit(origin)
        port = parsed.port
        authority = parsed.hostname or ""
        if port and port != 443:
            authority += f":{port}"
        if not authority or origin != f"https://{authority}":
            raise ValueError("Passkeys require a canonical HTTPS origin")
        self._config = passkeys.PasskeyConfig(
            origin=origin,
            rp_id=rp_id,
            rp_name="Orrery",
            user_verification="required",
            resident_key="required",
            challenge_ttl_seconds=120,
        )
        self._store = store
        self._require_recent_github = require_recent_github

    def begin_registration(self, session_token: str) -> dict[str, Any]:
        subject = self._recent_subject(session_token)
        handle, enrolled_ids = self._store.enrollment_options(subject)
        try:
            options = passkeys.begin_registration(
                user_id=handle,
                user_name=f"GitHub account {subject}",
                exclude_credentials=enrolled_ids,
                config=self._config,
            )
            self._persist_challenge("registration", subject, options["challenge"])
            return options
        finally:
            get_session().pop(passkeys.CHALLENGE_SESSION_KEY, None)

    def finish_registration(self, session_token: str, response: dict[str, Any]) -> bytes:
        subject = self._recent_subject(session_token)
        with self._claimed_challenge("registration", subject):
            self._check_client_context(response)
            credential_id = self._credential_id(response)
            with self._verify_response():
                verified = passkeys.finish_registration(credential=response, config=self._config)
                if verified.credential_id != credential_id:
                    raise passkeys.PasskeyVerificationError(_VERIFICATION_ERROR)
                decoded = decode_credential_public_key(verified.public_key)
                decoded_public_key_to_cryptography(decoded)
        if not self._store.save_credential(subject, verified):
            raise passkeys.PasskeyVerificationError("Passkey registration could not be verified.")
        return verified.credential_id

    def begin_authentication(self) -> dict[str, Any]:
        try:
            options = passkeys.begin_authentication(config=self._config)
            self._persist_challenge("authentication", None, options["challenge"])
            return options
        finally:
            get_session().pop(passkeys.CHALLENGE_SESSION_KEY, None)

    def finish_authentication(self, response: dict[str, Any]) -> str:
        """Return a subject only after verifying and committing a discoverable assertion."""
        return self.verify_authentication(response).user_id

    def verify_authentication(self, response: dict[str, Any]) -> StoredPasskey:
        """Return verified credential metadata for session issuance."""
        with self._claimed_challenge("authentication", None):
            client_response = self._check_client_context(response)
            credential = self._store.get_credential(self._credential_id(response))
            handle = _decode(client_response.get("userHandle"))
            if credential is None or not compare_digest(credential.user_handle, handle):
                raise passkeys.PasskeyVerificationError(
                    "Passkey authentication could not be verified."
                )
            with self._verify_response():
                verified = passkeys.finish_authentication(
                    credential=response, stored=credential, config=self._config
                )
        if not self._store.advance_counter(credential, verified.new_sign_count):
            raise passkeys.PasskeyVerificationError("Passkey authentication could not be verified.")
        return credential

    def discard_browser_challenges(self) -> None:
        browser_key = get_session().get(_BROWSER_SESSION_KEY)
        if isinstance(browser_key, str):
            self._store.discard_challenges(browser_key)

    def list_credentials(self, session_token: str) -> tuple[bytes, ...]:
        """List only the recently signed-in maintainer's active credential IDs."""
        return self._store.list_credentials(self._recent_subject(session_token))

    def revoke(self, session_token: str, credential_id: bytes) -> bool:
        return self._store.revoke(self._recent_subject(session_token), credential_id)

    def _recent_subject(self, session_token: str) -> str:
        subject = self._require_recent_github(session_token).identity.subject
        if not isinstance(subject, str) or not re.fullmatch(r"[1-9][0-9]*", subject):
            raise PermissionError("A verified GitHub account is required")
        return subject

    def _persist_challenge(self, purpose: Ceremony, subject: str | None, challenge: str) -> None:
        session = get_session()
        if _BROWSER_SESSION_KEY not in session:
            session[_BROWSER_SESSION_KEY] = token_urlsafe(32)
        self._store.start_challenge(
            session[_BROWSER_SESSION_KEY],
            purpose,
            subject,
            challenge,
            self._config.challenge_ttl_seconds,
        )

    @contextmanager
    def _claimed_challenge(self, purpose: Ceremony, subject: str | None) -> Iterator[None]:
        session = get_session()
        session.pop(passkeys.CHALLENGE_SESSION_KEY, None)
        browser_key = session.get(_BROWSER_SESSION_KEY)
        claimed = (
            self._store.take_challenge(browser_key, purpose, subject)
            if isinstance(browser_key, str)
            else None
        )
        if claimed is None:
            raise passkeys.PasskeyChallengeError("Start a new passkey ceremony.")
        challenge, expires_at = claimed
        # Bridge the atomically consumed database entry into Chirp's session codec.
        session[passkeys.CHALLENGE_SESSION_KEY] = {"c": challenge, "exp": expires_at}
        try:
            yield
        finally:
            session.pop(passkeys.CHALLENGE_SESSION_KEY, None)

    def _check_client_context(self, body: dict[str, Any]) -> dict[str, Any]:
        response = body.get("response") if isinstance(body, dict) else None
        if not isinstance(response, dict):
            raise passkeys.PasskeyVerificationError(_VERIFICATION_ERROR)
        try:
            client = json.loads(_decode(response.get("clientDataJSON")))
        except ValueError, RecursionError:
            raise passkeys.PasskeyVerificationError(_VERIFICATION_ERROR) from None
        if not isinstance(client, dict) or client.get("crossOrigin", False) is not False:
            raise passkeys.PasskeyVerificationError(_VERIFICATION_ERROR)
        if client.get("topOrigin", self._config.origin) != self._config.origin:
            raise passkeys.PasskeyVerificationError(_VERIFICATION_ERROR)
        return response

    @staticmethod
    def _credential_id(body: dict[str, Any]) -> bytes:
        credential_id = parse_passkey_id(body.get("id"))
        if body.get("rawId") != body["id"]:
            raise passkeys.PasskeyVerificationError(_VERIFICATION_ERROR)
        return credential_id

    @staticmethod
    @contextmanager
    def _verify_response() -> Iterator[None]:
        try:
            yield
        except ValueError, TypeError, LookupError, RecursionError, WebAuthnException:
            # Upstream codecs may raise parser errors for malformed client data.
            raise passkeys.PasskeyVerificationError(_VERIFICATION_ERROR) from None
