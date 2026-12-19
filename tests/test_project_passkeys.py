"""Offline WebAuthn round trips with generated test keys and disposable PostgreSQL."""

import json
import os
import shutil
import subprocess
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
from secrets import token_bytes
from tempfile import TemporaryDirectory
from threading import Barrier
from types import SimpleNamespace
from typing import Any

import cbor2
import psycopg
import pytest
from chirp.middleware.sessions import _session_var
from chirp.security.passkeys import (
    CHALLENGE_SESSION_KEY,
    PasskeyChallengeError,
    PasskeyVerificationError,
)
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from psycopg.conninfo import make_conninfo
from webauthn.helpers import bytes_to_base64url

from projects.credentials import PostgresPasskeys
from projects.passkeys import ProjectPasskeys

pytestmark = pytest.mark.issue(573)
ORIGIN = "https://sky.example"
RP_ID = "sky.example"


def _pg_bin_dir() -> Path:
    initdb = shutil.which("initdb")
    if initdb:
        return Path(initdb).parent
    candidates = sorted(Path("/usr/lib/postgresql").glob("*/bin/initdb"))
    if not candidates:
        pytest.skip("PostgreSQL server binaries (initdb and pg_ctl) are required")
    return candidates[-1].parent


@pytest.fixture(scope="module")
def database_url() -> Iterator[str]:
    bin_dir = _pg_bin_dir()
    if os.getuid() == 0:
        pytest.skip("initdb requires an unprivileged user")
    with TemporaryDirectory(
        prefix="orrery-passkeys-", dir=os.environ.get("TMPDIR", "/tmp")
    ) as directory:
        data_dir = Path(directory) / "data"
        server = [str(bin_dir / "pg_ctl"), "-D", str(data_dir), "-w"]
        subprocess.run(
            [
                str(bin_dir / "initdb"),
                "-D",
                str(data_dir),
                "-U",
                "postgres",
                "-A",
                "trust",
                "--no-locale",
                "-E",
                "UTF8",
            ],
            check=True,
            capture_output=True,
            timeout=30,
        )
        try:
            subprocess.run(
                [
                    *server,
                    "-l",
                    str(Path(directory) / "postgres.log"),
                    "-o",
                    f"-c listen_addresses='' -c unix_socket_directories={directory} "
                    "-c unix_socket_permissions=0700",
                    "start",
                ],
                check=True,
                capture_output=True,
                timeout=30,
            )
            conninfo = make_conninfo(host=directory, user="postgres", dbname="postgres")
            PostgresPasskeys(conninfo).initialize()
            yield conninfo
        finally:
            if (data_dir / "postmaster.pid").exists():
                subprocess.run([*server, "-m", "immediate", "stop"], check=True, timeout=30)


@pytest.fixture
def store(database_url: str) -> PostgresPasskeys:
    with psycopg.connect(database_url) as conn:
        conn.execute(
            "TRUNCATE project_passkey_challenges, project_passkey_credentials, "
            "project_passkey_accounts"
        )
    return PostgresPasskeys(database_url)


@pytest.fixture
def recent_signins() -> dict[str, str]:
    return {"alice": "123", "bob": "456"}


@pytest.fixture
def service(store: PostgresPasskeys, recent_signins: dict[str, str]) -> ProjectPasskeys:
    def require_recent_github(token: str) -> SimpleNamespace:
        if token not in recent_signins:
            raise PermissionError("Recent GitHub sign-in required")
        return SimpleNamespace(identity=SimpleNamespace(subject=recent_signins[token]))

    return ProjectPasskeys(
        store, origin=ORIGIN, rp_id=RP_ID, require_recent_github=require_recent_github
    )


@contextmanager
def browser(session: dict[str, Any] | None = None) -> Iterator[dict[str, Any]]:
    state = {} if session is None else session
    token = _session_var.set(state)
    try:
        yield state
    finally:
        _session_var.reset(token)


class VirtualAuthenticator:
    """Construct WebAuthn wire responses with an ephemeral ES256 test credential."""

    def __init__(self) -> None:
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.credential_id = token_bytes(32)
        self.handle = ""

    def _envelope(self, **response: str) -> dict[str, Any]:
        credential_id = bytes_to_base64url(self.credential_id)
        return {
            "id": credential_id,
            "rawId": credential_id,
            "type": "public-key",
            "response": response,
        }

    @staticmethod
    def _client_data(
        options: dict[str, Any], ceremony: str, origin: str, cross_origin: bool
    ) -> bytes:
        return json.dumps(
            {
                "type": f"webauthn.{ceremony}",
                "origin": origin,
                "challenge": options["challenge"],
                "crossOrigin": cross_origin,
            }
        ).encode()

    def register(
        self, options: dict[str, Any], *, origin: str = ORIGIN, uv: bool = True
    ) -> dict[str, Any]:
        self.handle = options["user"]["id"]
        point = self.key.public_key().public_numbers()
        cose_key = cbor2.dumps(
            {
                1: 2,
                3: -7,
                -1: 1,
                -2: point.x.to_bytes(32),
                -3: point.y.to_bytes(32),
            }
        )
        authenticator_data = (
            sha256(RP_ID.encode()).digest()
            + bytes([0x45 if uv else 0x41])
            + bytes(4)  # UP, UV, AT; counter zero
            + bytes(16)
            + len(self.credential_id).to_bytes(2)
            + self.credential_id
            + cose_key
        )
        attestation = cbor2.dumps({"fmt": "none", "authData": authenticator_data, "attStmt": {}})
        return self._envelope(
            clientDataJSON=bytes_to_base64url(self._client_data(options, "create", origin, False)),
            attestationObject=bytes_to_base64url(attestation),
        )

    def authenticate(
        self,
        options: dict[str, Any],
        count: int,
        *,
        origin: str = ORIGIN,
        uv: bool = True,
        cross_origin: bool = False,
    ) -> dict[str, Any]:
        client_data = self._client_data(options, "get", origin, cross_origin)
        authenticator_data = (
            sha256(RP_ID.encode()).digest() + bytes([0x05 if uv else 0x01]) + count.to_bytes(4)
        )
        signature = self.key.sign(
            authenticator_data + sha256(client_data).digest(), ec.ECDSA(hashes.SHA256())
        )
        return self._envelope(
            clientDataJSON=bytes_to_base64url(client_data),
            authenticatorData=bytes_to_base64url(authenticator_data),
            signature=bytes_to_base64url(signature),
            userHandle=self.handle,
        )


@pytest.fixture
def enrolled(service: ProjectPasskeys) -> VirtualAuthenticator:
    key = VirtualAuthenticator()
    with browser():
        options = service.begin_registration("alice")
        service.finish_registration("alice", key.register(options))
    return key


def test_discoverable_roundtrip_persists_across_workers(
    service: ProjectPasskeys, database_url: str
) -> None:
    key = VirtualAuthenticator()
    with browser() as session:
        options = service.begin_registration("alice")
        assert options["authenticatorSelection"]["residentKey"] == "required"
        assert options["authenticatorSelection"]["userVerification"] == "required"
        assert options["user"]["id"] != bytes_to_base64url(b"123")
        assert CHALLENGE_SESSION_KEY not in session
    with browser(session.copy()):
        assert service.finish_registration("alice", key.register(options)) == key.credential_id
        with pytest.raises(PasskeyChallengeError):
            service.finish_registration("alice", key.register(options))

    def require_github(token: str) -> SimpleNamespace:
        pytest.fail("Returning passkey use must not require a GitHub session")

    other_worker = ProjectPasskeys(
        PostgresPasskeys(database_url),
        origin=ORIGIN,
        rp_id=RP_ID,
        require_recent_github=require_github,
    )
    with browser() as anonymous:
        options = other_worker.begin_authentication()
        assert options["userVerification"] == "required"
        assert not options.get("allowCredentials")
    with browser(anonymous.copy()):
        assert other_worker.finish_authentication(key.authenticate(options, 1)) == "123"
    persisted = PostgresPasskeys(database_url).get_credential(key.credential_id)
    assert persisted is not None
    assert (persisted.user_id, persisted.sign_count) == ("123", 1)


def test_registration_is_bound_to_browser_account_and_purpose(service: ProjectPasskeys) -> None:
    key = VirtualAuthenticator()
    with browser() as original:
        registration = service.begin_registration("alice")
        response = key.register(registration)
        with pytest.raises(PasskeyChallengeError):
            service.finish_authentication(response)
        with pytest.raises(PasskeyChallengeError):
            service.finish_registration("bob", response)
    with browser(), pytest.raises(PasskeyChallengeError):
        service.finish_registration("alice", response)
    with browser(original):
        service.finish_registration("alice", response)


def test_credential_management_requires_a_recent_github_signin(
    service: ProjectPasskeys, recent_signins: dict[str, str]
) -> None:
    key = VirtualAuthenticator()
    with browser():
        with pytest.raises(PermissionError):
            service.begin_registration("passkey-session")
        recent_signins["invalid"] = "001"
        with pytest.raises(PermissionError):
            service.begin_registration("invalid")
        response = key.register(service.begin_registration("alice"))
        del recent_signins["alice"]
        with pytest.raises(PermissionError):
            service.finish_registration("alice", response)
        with pytest.raises(PermissionError):
            service.revoke("alice", key.credential_id)


def test_duplicate_and_revoked_ids_can_never_be_reassigned(
    service: ProjectPasskeys, store: PostgresPasskeys, enrolled: VirtualAuthenticator
) -> None:
    with browser():
        options = service.begin_registration("alice")
        assert options["user"]["id"] == enrolled.handle
        assert options["excludeCredentials"][0]["id"] == bytes_to_base64url(enrolled.credential_id)
        with pytest.raises(PasskeyVerificationError):
            service.finish_registration("alice", enrolled.register(options))

        bob = VirtualAuthenticator()
        bob.credential_id = enrolled.credential_id
        options = service.begin_registration("bob")
        assert options["user"]["id"] != enrolled.handle
        with pytest.raises(PasskeyVerificationError):
            service.finish_registration("bob", bob.register(options))
        assert not service.revoke("bob", enrolled.credential_id)
        stale = store.get_credential(enrolled.credential_id)
        assert stale is not None
        assert service.revoke("alice", enrolled.credential_id)
        assert not service.revoke("alice", enrolled.credential_id)
        assert not store.advance_counter(stale, 1)
        with pytest.raises(PasskeyVerificationError):
            service.finish_authentication(enrolled.authenticate(service.begin_authentication(), 1))
        options = service.begin_registration("alice")
        with pytest.raises(PasskeyVerificationError):
            service.finish_registration("alice", enrolled.register(options))


@pytest.mark.parametrize("overrides", [{"origin": "https://wrong.example"}, {"uv": False}])
def test_registration_rejects_wrong_origin_or_missing_user_verification(
    service: ProjectPasskeys, overrides: dict[str, Any]
) -> None:
    with browser():
        options = service.begin_registration("alice")
        key = VirtualAuthenticator()
        with pytest.raises(PasskeyVerificationError):
            service.finish_registration("alice", key.register(options, **overrides))
        with pytest.raises(PasskeyChallengeError):
            service.finish_registration("alice", key.register(options))


@pytest.mark.parametrize(
    "overrides", [{"origin": "https://wrong.example"}, {"uv": False}, {"cross_origin": True}]
)
def test_authentication_rejects_invalid_context_and_consumes_challenge(
    service: ProjectPasskeys, enrolled: VirtualAuthenticator, overrides: dict[str, Any]
) -> None:
    with browser():
        options = service.begin_authentication()
        with pytest.raises(PasskeyVerificationError):
            service.finish_authentication(enrolled.authenticate(options, 1, **overrides))
        with pytest.raises(PasskeyChallengeError):
            service.finish_authentication(enrolled.authenticate(options, 1))


def test_authentication_requires_the_stored_user_handle(
    service: ProjectPasskeys, enrolled: VirtualAuthenticator
) -> None:
    with browser():
        other = VirtualAuthenticator()
        other_registration = service.begin_registration("bob")
        service.finish_registration("bob", other.register(other_registration))
        for wrong_handle in (other.handle, None):
            response = enrolled.authenticate(service.begin_authentication(), 1)
            response["response"]["userHandle"] = wrong_handle
            with pytest.raises(PasskeyVerificationError):
                service.finish_authentication(response)


def test_expired_challenge_is_rejected(
    service: ProjectPasskeys, enrolled: VirtualAuthenticator, database_url: str
) -> None:
    with browser():
        options = service.begin_authentication()
        with psycopg.connect(database_url) as conn:
            conn.execute("UPDATE project_passkey_challenges SET expires_at = now() - interval '1s'")
        with pytest.raises(PasskeyChallengeError):
            service.finish_authentication(enrolled.authenticate(options, 1))


def test_zero_counters_work_and_stale_counters_fail(
    service: ProjectPasskeys, store: PostgresPasskeys, enrolled: VirtualAuthenticator
) -> None:
    stale = store.get_credential(enrolled.credential_id)
    assert stale is not None
    with browser():
        for count in (0, 0, 2):
            assert (
                service.finish_authentication(
                    enrolled.authenticate(service.begin_authentication(), count)
                )
                == "123"
            )
        for count in (0, 1, 2):
            with pytest.raises(PasskeyVerificationError):
                service.finish_authentication(
                    enrolled.authenticate(service.begin_authentication(), count)
                )
    assert not store.advance_counter(stale, 3)


def test_parallel_workers_cannot_replay_even_with_zero_counter(
    service: ProjectPasskeys, enrolled: VirtualAuthenticator
) -> None:
    with browser() as state:
        assertion = enrolled.authenticate(service.begin_authentication(), 0)
        session = state.copy()
    barrier = Barrier(2)

    def finish() -> str | None:
        with browser(session.copy()):
            barrier.wait(timeout=5)
            try:
                return service.finish_authentication(assertion)
            except PasskeyChallengeError:
                return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        attempts = [pool.submit(finish) for _ in range(2)]
        assert [attempt.result() for attempt in attempts].count("123") == 1


def test_listing_scopes_active_ids_to_the_recent_github_account(
    service: ProjectPasskeys, enrolled: VirtualAuthenticator
) -> None:
    assert service.list_credentials("alice") == (enrolled.credential_id,)
    assert service.list_credentials("bob") == ()
    with pytest.raises(PermissionError):
        service.list_credentials("passkey-session")
    assert service.revoke("alice", enrolled.credential_id)
    assert service.list_credentials("alice") == ()


@pytest.mark.parametrize("malformed", ["nested_client_data", "raw_id", "attested_id", "long_id"])
def test_registration_rejects_malformed_and_mismatched_credentials(
    service: ProjectPasskeys, store: PostgresPasskeys, malformed: str
) -> None:
    key = VirtualAuthenticator()
    if malformed == "long_id":
        key.credential_id = token_bytes(1024)
    with browser():
        response = key.register(service.begin_registration("alice"))
        other_id = bytes_to_base64url(token_bytes(32))
        if malformed == "nested_client_data":
            response["response"]["clientDataJSON"] = bytes_to_base64url(b"[" * 2000 + b"]" * 2000)
        elif malformed == "raw_id":
            response["rawId"] = other_id
        elif malformed == "attested_id":
            response["rawId"] = response["id"] = other_id
        with pytest.raises(PasskeyVerificationError):
            service.finish_registration("alice", response)
        assert store.get_credential(key.credential_id) is None


def test_authentication_rejects_mismatched_raw_id(
    service: ProjectPasskeys, enrolled: VirtualAuthenticator
) -> None:
    with browser():
        response = enrolled.authenticate(service.begin_authentication(), 1)
        response["rawId"] = bytes_to_base64url(token_bytes(32))
        with pytest.raises(PasskeyVerificationError):
            service.finish_authentication(response)
