from contextlib import closing, contextmanager
from datetime import datetime, timezone
from threading import BoundedSemaphore
from uuid import uuid4

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError

from backend.services.refresh_service.service import SessionTokens, issue_user_session
from backend.services.user_service.db import connect, transaction
from backend.shared.database import DatabaseTarget
from backend.shared.tokens import Identity


_hasher = PasswordHasher(time_cost=3, memory_cost=32768, parallelism=1)
_dummy_hash = _hasher.hash("FamilyCart login timing fallback")
_password_workers = BoundedSemaphore(2)


class PasswordWorkBusy(RuntimeError):
    pass


class EmailAlreadyInUse(ValueError):
    pass


class InvalidEmailLogin(ValueError):
    pass


@contextmanager
def _password_work():
    # Bound hashing memory and CPU usage in the shared backend container.
    if not _password_workers.acquire(blocking=False):
        raise PasswordWorkBusy
    try:
        yield
    finally:
        _password_workers.release()


def register_email(
    path: DatabaseTarget, secret: str, email: str, password: str, display_name: str, birth_date: str, adult: bool,
    *, user_agent: str | None = None, ip_address: str | None = None,
) -> SessionTokens:
    with _password_work():
        encoded = _hasher.hash(password)
    now = datetime.now(timezone.utc)
    user_id = str(uuid4())
    with transaction(path) as db:
        created = db.execute(
            """INSERT INTO users (user_id, email, password_hash, display_name, date_of_birth, is_adult, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (email) DO NOTHING RETURNING user_id""",
            (user_id, email, encoded, display_name, birth_date, int(adult), now.isoformat(), now.isoformat()),
        ).fetchone()
        if not created:
            raise EmailAlreadyInUse
        return issue_user_session(db, secret, Identity(user_id, adult), display_name, now=now, email=email,
                                  user_agent=user_agent, ip_address=ip_address)


def login_email(
    path: DatabaseTarget, secret: str, email: str, password: str,
    *, user_agent: str | None = None, ip_address: str | None = None,
) -> SessionTokens:
    with closing(connect(path)) as db:
        candidate = db.execute("SELECT user_id, password_hash FROM users WHERE email = ?", (email,)).fetchone()
    encoded = candidate["password_hash"] if candidate else None
    with _password_work():
        try:
            _hasher.verify(encoded or _dummy_hash, password)
        except (InvalidHashError, VerificationError):
            raise InvalidEmailLogin from None
    if not encoded:
        raise InvalidEmailLogin

    with transaction(path) as db:
        lock = " FOR UPDATE" if db.dialect == "postgresql" else ""
        profile = db.execute(
            """SELECT user_id, display_name, is_adult FROM users
               WHERE user_id = ? AND email = ? AND password_hash = ? AND status = 'ACTIVE'""" + lock,
            (candidate["user_id"], email, encoded),
        ).fetchone()
        if not profile:
            raise InvalidEmailLogin
        return issue_user_session(
            db, secret, Identity(profile["user_id"], bool(profile["is_adult"])), profile["display_name"],
            now=datetime.now(timezone.utc), email=email, user_agent=user_agent, ip_address=ip_address,
        )
