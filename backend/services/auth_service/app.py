import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date, datetime, timezone
from re import fullmatch
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException, Header, Request, Response
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from jwt import InvalidTokenError
from pydantic import BaseModel, BeforeValidator, ConfigDict, EmailStr, Field, SecretStr, StringConstraints, UUID4

from backend.services.familycart_service import child_codes
from backend.services.familycart_service.db import active_member, database_target, lock_household, transaction as shopping_transaction
from backend.services.familycart_service.live_sync import notify_changed
from backend.services.refresh_service.responses import RefreshResponse, signed_in_response
from backend.services.refresh_service.service import InvalidRefreshToken, child_session, session_profile
from backend.services.user_service.db import database_path, initialize_database, transaction
from backend.shared.api import API_PREFIX
from backend.shared.database import database_unavailable_types
from backend.shared.tokens import Identity, is_child_account, load_jwt_secret, verify_token

from .email_auth import EmailAlreadyInUse, InvalidEmailLogin, PasswordWorkBusy, login_email, register_email

logger = logging.getLogger(__name__)
DATABASE_UNAVAILABLE = database_unavailable_types()
EMAIL_AUTH = f"{API_PREFIX}/auth/email"


def iso_birth_date(value):
    if not isinstance(value, str) or not fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        raise ValueError("Enter a date of birth in YYYY-MM-DD format")
    return value


BirthDate = Annotated[date, BeforeValidator(iso_birth_date)]
DisplayName = Annotated[str, StringConstraints(
    strip_whitespace=True, min_length=1, max_length=100, pattern=r"^[^\x00-\x1f\x7f]+$",
)]


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    app.state.jwt_secret = load_jwt_secret()
    app.state.auth_db_path = database_path()
    initialize_database(app.state.auth_db_path)
    yield


app = FastAPI(title="FamilyCart Auth", lifespan=lifespan)
bearer = HTTPBearer(auto_error=False)


@app.get(f"{API_PREFIX}/auth/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.exception_handler(RequestValidationError)
async def redact_email_auth_input(request: Request, error: RequestValidationError) -> Response:
    if request.url.path not in {f"{EMAIL_AUTH}/register", f"{EMAIL_AUTH}/login"}:
        return await request_validation_exception_handler(request, error)
    errors = [{"loc": issue["loc"], "msg": issue["msg"], "type": issue["type"]} for issue in error.errors()]
    return JSONResponse({"detail": errors}, status_code=422, headers={"Cache-Control": "no-store"})


class AgeInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    date_of_birth: BirthDate


class AgeStatus(BaseModel):
    is_adult: bool
    age_recorded: bool
    session_refresh_required: bool = False


def session_identity(
    request: Request, credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
) -> Identity:
    if credentials:
        try:
            caller = verify_token(credentials.credentials, request.app.state.jwt_secret)
            if caller.session_id:
                return caller
        except InvalidTokenError:
            pass
    raise HTTPException(status_code=401, detail="Session has ended")


SessionCaller = Annotated[Identity, Depends(session_identity)]


class ProfileName(BaseModel):
    model_config = ConfigDict(extra="forbid")
    display_name: DisplayName


@app.patch(f"{API_PREFIX}/auth/profile")
def update_profile(body: ProfileName, request: Request, response: Response, caller: SessionCaller) -> ProfileName:
    if is_child_account(caller.user_id):
        raise HTTPException(status_code=403, detail="Child accounts cannot change their username")
    now = datetime.now(timezone.utc).isoformat()
    shopping_path = database_target()
    try:
        with transaction(request.app.state.auth_db_path) as db:
            saved = db.execute(
                """UPDATE users SET display_name = ?, updated_at = ?
                   WHERE user_id = ? AND status = 'ACTIVE'
                     AND EXISTS (SELECT 1 FROM refresh_sessions
                                 WHERE session_id = ? AND user_id = users.user_id
                                   AND revoked_at IS NULL AND absolute_expires_at > ?)
                   RETURNING display_name""",
                (body.display_name, now, caller.user_id, caller.session_id, now),
            ).fetchone()
            if saved is None:
                raise HTTPException(status_code=401, detail="Session has ended")
            # Keep concurrent renames ordered by holding the account row until the memberships are updated.
            with shopping_transaction(shopping_path, write=True) as shopping:
                households = shopping.execute(
                    """UPDATE household_members SET display_name = ?
                       WHERE user_id = ? AND active = 1 AND (display_name IS NULL OR display_name <> ?)
                       RETURNING household_id""",
                    (saved["display_name"], caller.user_id, saved["display_name"]),
                ).fetchall()
                for household in households:
                    notify_changed(shopping, household["household_id"], db_path=shopping_path)
    except DATABASE_UNAVAILABLE as error:
        logger.warning("Could not update profile: %s", type(error).__name__)
        raise HTTPException(status_code=503, detail="Your username could not be saved. Try again shortly.",
                            headers={"Retry-After": "1", "Cache-Control": "no-store"}) from None
    response.headers["Cache-Control"] = "no-store"
    return ProfileName(display_name=saved["display_name"])


@app.get(f"{API_PREFIX}/auth/age", response_model_exclude_defaults=True)
def age_status(request: Request, response: Response, caller: SessionCaller) -> AgeStatus:
    profile = session_profile(request.app.state.auth_db_path, caller.session_id, caller.user_id)
    if profile is None:
        raise HTTPException(status_code=401, detail="Session has ended")
    response.headers["Cache-Control"] = "no-store"
    adult = bool(profile["is_adult"])
    return AgeStatus(is_adult=adult, age_recorded=profile["date_of_birth"] is not None,
                     session_refresh_required=adult != caller.is_adult)


@app.post(f"{API_PREFIX}/auth/age", response_model_exclude_defaults=True)
def set_age(body: AgeInput, request: Request, response: Response, caller: SessionCaller) -> AgeStatus:
    adult = adult_from_birth_date(body.date_of_birth)
    birth = body.date_of_birth.isoformat()
    path = request.app.state.auth_db_path
    now = datetime.now(timezone.utc).isoformat()
    with transaction(path) as db:
        profile = db.execute(
            """UPDATE users SET date_of_birth = ?, is_adult = ?, updated_at = ?
               WHERE user_id = ? AND status = 'ACTIVE' AND google_subject IS NOT NULL AND date_of_birth IS NULL
                 AND EXISTS (SELECT 1 FROM refresh_sessions
                             WHERE session_id = ? AND user_id = users.user_id
                               AND revoked_at IS NULL AND absolute_expires_at > ?)
               RETURNING is_adult""",
            (birth, int(adult), now, caller.user_id, caller.session_id, now),
        ).fetchone()
    if profile is None:
        if session_profile(path, caller.session_id, caller.user_id) is None:
            raise HTTPException(status_code=401, detail="Session has ended")
        raise HTTPException(status_code=409, detail="A date of birth is already saved for this account")
    response.headers["Cache-Control"] = "no-store"
    return AgeStatus(is_adult=bool(profile["is_adult"]), age_recorded=True)


def adult_from_birth_date(birth: date) -> bool:
    today = datetime.now(timezone.utc).date()
    age = today.year - birth.year - ((today.month, today.day) < (birth.month, birth.day))
    if birth > today or age > 125:
        raise HTTPException(status_code=422, detail="Enter a valid date of birth")
    return age >= 18


class EmailLoginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    email: EmailStr
    password: SecretStr = Field(min_length=1, max_length=128)


class EmailRegistrationRequest(EmailLoginRequest):
    password: SecretStr = Field(min_length=15, max_length=128)
    display_name: DisplayName


def email_auth_unavailable() -> HTTPException:
    return HTTPException(status_code=503, detail="Sign-in is temporarily unavailable. Try again shortly.",
                         headers={"Retry-After": "1", "Cache-Control": "no-store"})


@app.post(f"{EMAIL_AUTH}/register", status_code=201, response_model_exclude_none=True)
def email_registration(body: EmailRegistrationRequest, request: Request, response: Response) -> RefreshResponse:
    try:
        tokens = register_email(
            request.app.state.auth_db_path, request.app.state.jwt_secret,
            body.email.casefold(), body.password.get_secret_value(), body.display_name,
            user_agent=request.headers.get("user-agent"),
            ip_address=request.client.host if request.client else None,
        )
    except EmailAlreadyInUse:
        raise HTTPException(status_code=409, detail="An account already uses this email.") from None
    except (PasswordWorkBusy, *DATABASE_UNAVAILABLE):
        raise email_auth_unavailable() from None
    return signed_in_response(response, tokens)


@app.post(f"{EMAIL_AUTH}/login", response_model_exclude_none=True)
def email_login(body: EmailLoginRequest, request: Request, response: Response) -> RefreshResponse:
    try:
        tokens = login_email(
            request.app.state.auth_db_path, request.app.state.jwt_secret, body.email.casefold(),
            body.password.get_secret_value(), user_agent=request.headers.get("user-agent"),
            ip_address=request.client.host if request.client else None,
        )
    except InvalidEmailLogin:
        raise HTTPException(status_code=401, detail="Incorrect email or password.",
                            headers={"Cache-Control": "no-store"}) from None
    except (PasswordWorkBusy, *DATABASE_UNAVAILABLE):
        raise email_auth_unavailable() from None
    return signed_in_response(response, tokens)


class ChildLoginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    code: str = Field(min_length=6, max_length=100)
    display_name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)] | None = None


@app.post(f"{API_PREFIX}/auth/child", response_model_exclude_none=True)
def child_login(body: ChildLoginRequest, request: Request, response: Response,
                attempt: Annotated[UUID4, Header(alias="Idempotency-Key")]) -> RefreshResponse:
    key = str(attempt)
    path = database_target()
    secret = request.app.state.jwt_secret
    try:
        household_id, session_id, user_id, name = child_codes.claim(path, body.code.strip(), key, body.display_name, secret)
        # A removal can happen after the invitation is claimed. Hold the household lock
        # during session issuance so a removed child cannot recreate their identity.
        with shopping_transaction(path, write=True) as db:
            lock_household(db, household_id)
            if active_member(db, household_id, user_id) is None:
                raise child_codes.invalid_code()
            tokens = child_session(request.app.state.auth_db_path, secret, session_id, user_id, name, key,
                                   request.headers.get("user-agent"), request.client.host if request.client else None)
    except InvalidRefreshToken as error:
        raise HTTPException(400, str(error)) from None
    return signed_in_response(response, tokens)
