"""PostgreSQL persistence for maintainer WebAuthn credentials and challenges."""

from dataclasses import dataclass
from secrets import token_bytes
from typing import Literal

import psycopg
from chirp.security.passkeys import RegisteredCredential

type Ceremony = Literal["registration", "authentication"]


@dataclass(frozen=True, slots=True)
class StoredPasskey:
    credential_id: bytes
    public_key: bytes
    sign_count: int
    user_id: str
    user_handle: bytes


class PostgresPasskeys:
    """Initialize the schema before use. Each operation owns its transaction."""

    schema_sql = """
    CREATE TABLE IF NOT EXISTS project_passkey_accounts (
        github_subject TEXT PRIMARY KEY CHECK (github_subject ~ '^[1-9][0-9]*$'),
        user_handle BYTEA NOT NULL UNIQUE CHECK (octet_length(user_handle) = 32)
    );
    CREATE TABLE IF NOT EXISTS project_passkey_credentials (
        credential_id BYTEA PRIMARY KEY CHECK (octet_length(credential_id) BETWEEN 1 AND 1023),
        github_subject TEXT NOT NULL REFERENCES project_passkey_accounts(github_subject),
        public_key BYTEA NOT NULL,
        sign_count BIGINT NOT NULL CHECK (sign_count BETWEEN 0 AND 4294967295),
        revoked_at TIMESTAMPTZ
    );
    CREATE INDEX IF NOT EXISTS project_passkey_credentials_account
        ON project_passkey_credentials (github_subject);
    CREATE TABLE IF NOT EXISTS project_passkey_challenges (
        browser_key TEXT NOT NULL,
        purpose TEXT NOT NULL CHECK (purpose IN ('registration', 'authentication')),
        github_subject TEXT REFERENCES project_passkey_accounts(github_subject),
        challenge TEXT NOT NULL,
        expires_at TIMESTAMPTZ NOT NULL,
        PRIMARY KEY (browser_key, purpose),
        CHECK ((purpose = 'registration') = (github_subject IS NOT NULL))
    );
    CREATE INDEX IF NOT EXISTS project_passkey_challenges_expiry
        ON project_passkey_challenges (expires_at);
    """

    def __init__(self, database_url: str) -> None:
        if not database_url.strip():
            raise ValueError("A PostgreSQL connection string is required")
        self._database_url = database_url

    def initialize(self) -> None:
        with psycopg.connect(self._database_url) as conn:
            conn.execute(self.schema_sql)

    def enrollment_options(self, subject: str) -> tuple[bytes, list[bytes]]:
        """Allocate one opaque, stable handle per GitHub account."""
        with psycopg.connect(self._database_url) as conn:
            conn.execute(
                """
                INSERT INTO project_passkey_accounts (github_subject, user_handle)
                VALUES (%s, %s) ON CONFLICT (github_subject) DO NOTHING
                """,
                (subject, token_bytes(32)),
            )
            handle = conn.execute(
                "SELECT user_handle FROM project_passkey_accounts WHERE github_subject = %s",
                (subject,),
            ).fetchone()
            assert handle is not None
            # Include revocations: the same credential ID can never be enrolled again.
            ids = conn.execute(
                "SELECT credential_id FROM project_passkey_credentials WHERE github_subject = %s",
                (subject,),
            ).fetchall()
            return handle[0], [row[0] for row in ids]

    def save_credential(self, subject: str, credential: RegisteredCredential) -> bool:
        with psycopg.connect(self._database_url) as conn:
            return (
                conn.execute(
                    """
                INSERT INTO project_passkey_credentials
                    (credential_id, github_subject, public_key, sign_count)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (credential_id) DO NOTHING
                """,
                    (
                        credential.credential_id,
                        subject,
                        credential.public_key,
                        credential.sign_count,
                    ),
                ).rowcount
                == 1
            )

    def get_credential(self, credential_id: bytes) -> StoredPasskey | None:
        with psycopg.connect(self._database_url) as conn:
            row = conn.execute(
                """
                SELECT c.credential_id, c.public_key, c.sign_count,
                       c.github_subject, a.user_handle
                FROM project_passkey_credentials AS c
                JOIN project_passkey_accounts AS a USING (github_subject)
                WHERE c.credential_id = %s AND c.revoked_at IS NULL
                """,
                (credential_id,),
            ).fetchone()
            return StoredPasskey(*row) if row is not None else None

    def advance_counter(self, credential: StoredPasskey, new_count: int) -> bool:
        """Commit authentication only if the key is active and the count is current."""
        with psycopg.connect(self._database_url) as conn:
            return (
                conn.execute(
                    """
                UPDATE project_passkey_credentials
                SET sign_count = %s
                WHERE credential_id = %s AND revoked_at IS NULL AND sign_count = %s
                  AND (%s > sign_count OR (sign_count = 0 AND %s = 0))
                """,
                    (
                        new_count,
                        credential.credential_id,
                        credential.sign_count,
                        new_count,
                        new_count,
                    ),
                ).rowcount
                == 1
            )

    def list_credentials(self, subject: str) -> tuple[bytes, ...]:
        with psycopg.connect(self._database_url) as conn:
            rows = conn.execute(
                """
                SELECT credential_id FROM project_passkey_credentials
                WHERE github_subject = %s AND revoked_at IS NULL
                ORDER BY credential_id
                """,
                (subject,),
            ).fetchall()
            return tuple(row[0] for row in rows)

    def revoke(self, subject: str, credential_id: bytes) -> bool:
        with psycopg.connect(self._database_url) as conn:
            return self.revoke_in_transaction(conn, subject, credential_id)

    @staticmethod
    def revoke_in_transaction(
        conn: psycopg.Connection, subject: str, credential_id: bytes
    ) -> bool:
        return (
            conn.execute(
                """
                UPDATE project_passkey_credentials SET revoked_at = clock_timestamp()
                WHERE credential_id = %s AND github_subject = %s AND revoked_at IS NULL
                """,
                (credential_id, subject),
            ).rowcount
            == 1
        )

    def discard_challenges(self, browser_key: str) -> None:
        with psycopg.connect(self._database_url) as conn:
            conn.execute(
                "DELETE FROM project_passkey_challenges WHERE browser_key = %s", (browser_key,)
            )

    def start_challenge(
        self, browser_key: str, purpose: Ceremony, subject: str | None, challenge: str, ttl: int
    ) -> None:
        with psycopg.connect(self._database_url) as conn:
            conn.execute(
                "DELETE FROM project_passkey_challenges WHERE expires_at <= clock_timestamp()"
            )
            conn.execute(
                """
                INSERT INTO project_passkey_challenges
                    (browser_key, purpose, github_subject, challenge, expires_at)
                VALUES (%s, %s, %s, %s, clock_timestamp() + %s * interval '1 second')
                ON CONFLICT (browser_key, purpose) DO UPDATE
                SET github_subject = EXCLUDED.github_subject, challenge = EXCLUDED.challenge,
                    expires_at = EXCLUDED.expires_at
                """,
                (browser_key, purpose, subject, challenge, ttl),
            )

    def take_challenge(
        self, browser_key: str, purpose: Ceremony, subject: str | None
    ) -> tuple[str, float] | None:
        """Consume before verification, with exactly one winner across workers."""
        with psycopg.connect(self._database_url) as conn:
            row = conn.execute(
                """
                DELETE FROM project_passkey_challenges
                WHERE browser_key = %s AND purpose = %s
                  AND github_subject IS NOT DISTINCT FROM %s
                  AND expires_at > clock_timestamp()
                RETURNING challenge, extract(epoch FROM expires_at)::double precision
                """,
                (browser_key, purpose, subject),
            ).fetchone()
            return (row[0], row[1]) if row is not None else None
