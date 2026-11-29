import hashlib
import hmac
import secrets
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

from backend.services.user_service.db import connect, transaction, upsert_user
from backend.shared.cache import announce_revocation
from backend.shared.database import DatabaseConnection, DatabaseTarget
from backend.shared.tokens import ACCESS_TOKEN_LIFETIME, Identity, is_child_account, issue_token


REFRESH_TOKEN_LIFETIME = timedelta(days=30)
REFRESH_FAMILY_LIFETIME = timedelta(days=90)


class InvalidRefreshToken(ValueError):
    pass


class RefreshTokenReuse(InvalidRefreshToken):
    pass


class DateOfBirthRequired(ValueError):
    pass


@dataclass(frozen=True)
class SessionTokens:
    access_token: str
    refresh_token: str
    expires_in: int
    user_id: str
    display_name: str
    is_adult: bool
    age_setup_required: bool
    email: str | None = None


def _hash_token(session_id: str, secret_part: str, signing_secret: str) -> str:
    value = f"refresh:{session_id}:{secret_part}".encode()
    return hmac.new(signing_secret.encode(), value, hashlib.sha256).hexdigest()


def _new_refresh_token(session_id: str, signing_secret: str) -> tuple[str, str]:
    secret_part = secrets.token_urlsafe(48)
    return f"{session_id}.{secret_part}", _hash_token(session_id, secret_part, signing_secret)


def _parse_refresh_token(token: str, signing_secret: str) -> tuple[str, str]:
    try:
        session_id, secret_part = token.split(".", 1)
        uuid4_value = UUID(session_id)
        if str(uuid4_value) != session_id or len(secret_part) < 48:
            raise ValueError
    except (AttributeError, ValueError):
        raise InvalidRefreshToken("Invalid or expired session") from None
    return session_id, _hash_token(session_id, secret_part, signing_secret)


def refresh_session_id(token: str, signing_secret: str) -> str:
    return _parse_refresh_token(token, signing_secret)[0]


def _insert_session(database, session_id, user_id, token_hash, now, user_agent, ip_address, *, replay=False):
    conflict = " ON CONFLICT (session_id) DO NOTHING" if replay else ""
    return database.execute(
        """INSERT INTO refresh_sessions
           (session_id, user_id, token_hash, expires_at, absolute_expires_at,
            created_at, last_used_at, revoked_at, user_agent, ip_address)
           VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?, ?)""" + conflict,
        (session_id, user_id, token_hash, (now + REFRESH_TOKEN_LIFETIME).isoformat(),
         (now + REFRESH_FAMILY_LIFETIME).isoformat(), now.isoformat(), now.isoformat(), user_agent, ip_address),
    )


def child_session(path, signing_secret, session_id, user_id, display_name, attempt_key, user_agent, ip_address):
    """One identity session per invitation, even if the first HTTP response was lost."""
    now = datetime.now(timezone.utc)
    secret_part = hmac.new(signing_secret.encode(), f"child-login:{session_id}:{attempt_key}".encode(),
                           hashlib.sha256).hexdigest()
    token_hash = _hash_token(session_id, secret_part, signing_secret)
    with transaction(path) as db:
        db.execute("""INSERT INTO users (user_id, display_name, is_adult, status, created_at, updated_at)
                      VALUES (?, ?, 0, 'ACTIVE', ?, ?) ON CONFLICT (user_id) DO NOTHING""",
                   (user_id, display_name, now.isoformat(), now.isoformat()))
        _insert_session(db, session_id, user_id, token_hash, now, user_agent, ip_address, replay=True)
        lock = " FOR UPDATE" if db.dialect == "postgresql" else ""
        row = db.execute("""SELECT u.display_name, u.status, u.is_adult, s.token_hash, s.revoked_at
                            FROM refresh_sessions s JOIN users u ON u.user_id = s.user_id
                            WHERE s.session_id = ? AND u.user_id = ?""" + lock, (session_id, user_id)).fetchone()
        if (not row or row["status"] != "ACTIVE" or row["is_adult"] or row["revoked_at"]
                or not hmac.compare_digest(row["token_hash"], token_hash)):
            raise InvalidRefreshToken("This child code has already been used")
    identity = Identity(user_id, False, session_id)
    return SessionTokens(issue_token(identity, signing_secret), f"{session_id}.{secret_part}",
                         int(ACCESS_TOKEN_LIFETIME.total_seconds()), user_id, row["display_name"], False, False)


def create_session(
    path: DatabaseTarget,
    signing_secret: str,
    identity: Identity,
    display_name: str,
    *,
    email: str | None = None,
    google_subject: str | None = None,
    date_of_birth: str | None = None,
    require_date_of_birth: bool = False,
    user_agent: str | None = None,
    ip_address: str | None = None,
) -> SessionTokens:
    now = datetime.now(timezone.utc)
    with transaction(path) as database:
        if require_date_of_birth and date_of_birth is None and database.execute(
            "SELECT 1 FROM users WHERE user_id = ? AND date_of_birth IS NOT NULL", (identity.user_id,),
        ).fetchone() is None:
            raise DateOfBirthRequired
        profile = upsert_user(
            database, identity.user_id, display_name, identity.is_adult, now.isoformat(),
            email, google_subject, date_of_birth,
        )
        return issue_user_session(
            database, signing_secret, Identity(identity.user_id, bool(profile["is_adult"])),
            profile["display_name"], now=now, email=email, age_setup_required=bool(profile["age_setup_required"]),
            user_agent=user_agent, ip_address=ip_address,
        )


def issue_user_session(
    database: DatabaseConnection,
    signing_secret: str,
    identity: Identity,
    display_name: str,
    *,
    now: datetime,
    email: str | None = None,
    age_setup_required: bool = False,
    user_agent: str | None = None,
    ip_address: str | None = None,
) -> SessionTokens:
    session_id = str(uuid4())
    refresh_token, token_hash = _new_refresh_token(session_id, signing_secret)
    _insert_session(database, session_id, identity.user_id, token_hash, now, user_agent, ip_address)
    access_identity = Identity(identity.user_id, identity.is_adult, session_id)
    return SessionTokens(
        issue_token(access_identity, signing_secret),
        refresh_token,
        int(ACCESS_TOKEN_LIFETIME.total_seconds()),
        identity.user_id,
        display_name,
        access_identity.is_adult,
        age_setup_required,
        email,
    )


def rotate_session(path: DatabaseTarget, signing_secret: str, presented_token: str) -> SessionTokens:
    session_id, presented_hash = _parse_refresh_token(presented_token, signing_secret)
    now = datetime.now(timezone.utc)
    with transaction(path) as database:
        session_query = (
            """SELECT s.*, u.display_name, u.is_adult, u.status, u.email,
                      u.google_subject IS NOT NULL AND u.date_of_birth IS NULL AS age_setup_required
               FROM refresh_sessions s JOIN users u ON u.user_id = s.user_id
               WHERE s.session_id = ?"""
            + (" FOR UPDATE" if database.dialect == "postgresql" else "")
        )
        session = database.execute(session_query, (session_id,)).fetchone()
        if session is None:
            raise InvalidRefreshToken("Invalid or expired session")

        matches_current = hmac.compare_digest(session["token_hash"], presented_hash)
        if not matches_current:
            reused = database.execute(
                "SELECT 1 FROM refresh_token_history WHERE session_id = ? AND token_hash = ?",
                (session_id, presented_hash),
            ).fetchone()
            if reused:
                database.execute(
                    "UPDATE refresh_sessions SET revoked_at = ? WHERE session_id = ? AND revoked_at IS NULL",
                    (now.isoformat(), session_id),
                )
                database.commit()
                announce_revocation(session_id)
                raise RefreshTokenReuse("Invalid or expired session")
            raise InvalidRefreshToken("Invalid or expired session")

        if (
            session["revoked_at"] is not None
            or session["status"] != "ACTIVE"
            or datetime.fromisoformat(session["expires_at"]) <= now
            or datetime.fromisoformat(session["absolute_expires_at"]) <= now
        ):
            raise InvalidRefreshToken("Invalid or expired session")

        refresh_token, token_hash = _new_refresh_token(session_id, signing_secret)
        absolute_expiry = datetime.fromisoformat(session["absolute_expires_at"])
        expires_at = min(now + REFRESH_TOKEN_LIFETIME, absolute_expiry)
        database.execute(
            "INSERT INTO refresh_token_history (session_id, token_hash, rotated_at) VALUES (?, ?, ?)",
            (session_id, session["token_hash"], now.isoformat()),
        )
        database.execute(
            """UPDATE refresh_sessions
               SET token_hash = ?, expires_at = ?, last_used_at = ?
               WHERE session_id = ?""",
            (token_hash, expires_at.isoformat(), now.isoformat(), session_id),
        )

    identity = Identity(session["user_id"], bool(session["is_adult"]), session_id)
    return SessionTokens(
        issue_token(identity, signing_secret),
        refresh_token,
        int(ACCESS_TOKEN_LIFETIME.total_seconds()),
        session["user_id"],
        session["display_name"],
        identity.is_adult,
        bool(session["age_setup_required"]),
        session["email"],
    )


def revoke_session(path: DatabaseTarget, session_id: str) -> None:
    now = datetime.now(timezone.utc).isoformat()
    with transaction(path) as database:
        database.execute(
            "UPDATE refresh_sessions SET revoked_at = COALESCE(revoked_at, ?) WHERE session_id = ?",
            (now, session_id),
        )
    # Only after the commit: the database is the official record.
    announce_revocation(session_id)


def delete_child_account(path: DatabaseTarget, user_id: str) -> list[str]:
    if not is_child_account(user_id):
        raise ValueError("Only child accounts can be deleted by a household admin")
    with transaction(path) as db:
        # Serialize with refresh so it cannot append token history while the sessions are being deleted.
        lock = " FOR UPDATE" if db.dialect == "postgresql" else ""
        sessions = db.execute(
            "SELECT session_id FROM refresh_sessions WHERE user_id = ? ORDER BY session_id" + lock,
            (user_id,),
        ).fetchall()
        db.execute(
            """DELETE FROM refresh_token_history
               WHERE session_id IN (SELECT session_id FROM refresh_sessions WHERE user_id = ?)""",
            (user_id,),
        )
        db.execute("DELETE FROM refresh_sessions WHERE user_id = ?", (user_id,))
        db.execute("DELETE FROM users WHERE user_id = ?", (user_id,))
    return [session["session_id"] for session in sessions]


@dataclass(frozen=True)
class SessionStatus:
    active: bool
    revoked: bool = False
    ends_at: float = 0.0


def session_status(path: DatabaseTarget, session_id: str, user_id: str) -> SessionStatus:
    """The authoritative answer, with enough detail for the Gateway to cache it safely."""
    with closing(connect(path)) as database:
        if database.dialect == "postgresql":
            database.execute("SET LOCAL statement_timeout = 2000")
        row = database.execute(
            """SELECT s.revoked_at, s.absolute_expires_at, u.status
               FROM refresh_sessions s JOIN users u ON u.user_id = s.user_id
               WHERE s.session_id = ? AND s.user_id = ?""",
            (session_id, user_id),
        ).fetchone()
    if row is None:
        return SessionStatus(False)
    if row["revoked_at"] is not None:
        return SessionStatus(False, revoked=True)
    ends_at = datetime.fromisoformat(row["absolute_expires_at"]).timestamp()
    active = row["status"] == "ACTIVE" and ends_at > datetime.now(timezone.utc).timestamp()
    return SessionStatus(active, ends_at=ends_at)


def recently_revoked(path: DatabaseTarget, seconds: int) -> list[str]:
    since = (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat()
    with closing(connect(path)) as database:
        if database.dialect == "postgresql":
            database.execute("SET LOCAL statement_timeout = 2000")
        return [row["session_id"] for row in database.execute(
            "SELECT session_id FROM refresh_sessions WHERE revoked_at > ?", (since,),
        ).fetchall()]


def session_is_active(path: DatabaseTarget, session_id: str, user_id: str) -> bool:
    return session_profile(path, session_id, user_id) is not None


def session_profile(path: DatabaseTarget, session_id: str, user_id: str):
    now = datetime.now(timezone.utc).isoformat()
    with closing(connect(path)) as database:
        return database.execute(
            """SELECT u.is_adult, u.date_of_birth FROM refresh_sessions s JOIN users u ON u.user_id = s.user_id
               WHERE s.session_id = ? AND s.user_id = ? AND s.revoked_at IS NULL
                 AND s.absolute_expires_at > ? AND u.status = 'ACTIVE'""",
            (session_id, user_id, now),
        ).fetchone()
