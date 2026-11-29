import os
import secrets
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from fastapi.testclient import TestClient

from backend.services.auth_service.app import app as auth_app
from backend.services.refresh_service.cookies import REFRESH_COOKIE
from backend.services.refresh_service.service import create_session, session_is_active
from backend.services.user_service.db import initialize_database, transaction
from backend.shared.tokens import Identity, verify_token


AUTH = "/api/v1/auth/email"
PASSWORD = "a strong test password"
SIGNUP = {
    "email": "Person@Example.com", "password": PASSWORD,
    "display_name": "Person",
}


class EmailAuthTests(unittest.TestCase):
    def setUp(self) -> None:
        folder = self.enterContext(TemporaryDirectory())
        self.secret = secrets.token_hex(32)
        self.db_path = Path(folder) / "users.sqlite3"
        self.enterContext(patch.dict(os.environ, {
            "FAMILYCART_USER_DB_PATH": str(self.db_path), "FAMILYCART_JWT_SECRET": self.secret,
            "FAMILYCART_COOKIE_SECURE": "1",
        }))
        self.client = self.enterContext(TestClient(auth_app))

    def test_registration_and_login_issue_standard_sessions(self) -> None:
        first = self.client.post(f"{AUTH}/register", json=SIGNUP)
        self.assertEqual(first.status_code, 201, first.text)
        user = first.json()["user"]
        self.assertEqual(user["email"], "person@example.com")
        self.assertFalse(user["is_child_account"])
        identity = verify_token(first.json()["access_token"], self.secret)
        self.assertEqual(identity.user_id, user["id"])
        self.assertTrue(identity.is_adult)
        self.assertTrue(session_is_active(self.db_path, identity.session_id, identity.user_id))
        self.assertEqual(first.headers["cache-control"], "no-store")
        self.assertIn("HttpOnly", first.headers["set-cookie"])
        self.assertIn("Secure", first.headers["set-cookie"])

        second = self.client.post(f"{AUTH}/login", json={"email": "PERSON@example.com", "password": PASSWORD})
        self.assertEqual(second.status_code, 200)
        self.assertEqual(second.json()["user"], user)
        self.assertNotEqual(first.cookies[REFRESH_COOKIE], second.cookies[REFRESH_COOKIE])
        with transaction(self.db_path) as db:
            stored = db.execute("SELECT password_hash, date_of_birth FROM users").fetchone()
            self.assertIsNone(stored["date_of_birth"])
            encoded = stored["password_hash"]
            self.assertTrue(encoded.startswith("$argon2id$"))
            self.assertNotIn(PASSWORD, encoded)

    def test_invalid_password_and_missing_account_return_the_same_error(self) -> None:
        self.assertEqual(self.client.post(f"{AUTH}/register", json=SIGNUP).status_code, 201)
        for email in (SIGNUP["email"], "unknown@example.com"):
            response = self.client.post(f"{AUTH}/login", json={"email": email, "password": "wrong"})
            self.assertEqual(response.status_code, 401)
            self.assertEqual(response.json(), {"detail": "Incorrect email or password."})
            self.assertNotIn("set-cookie", response.headers)

    def test_registration_cannot_replace_existing_account_credentials(self) -> None:
        legacy = create_session(self.db_path, self.secret, Identity("legacy", True), "Legacy",
                                email="person@example.com", google_subject="legacy", date_of_birth="2000-01-01")
        result = self.client.post(f"{AUTH}/register", json=SIGNUP)
        self.assertEqual(result.status_code, 409)
        self.assertNotIn("set-cookie", result.headers)
        identity = verify_token(legacy.access_token, self.secret)
        self.assertTrue(session_is_active(self.db_path, identity.session_id, identity.user_id))
        self.assertEqual(self.client.post(f"{AUTH}/login", json={
            "email": SIGNUP["email"], "password": PASSWORD,
        }).status_code, 401)
        self.assertEqual(self.client.get("/api/v1/auth/google/config").status_code, 404)

    def test_invalid_form_does_not_echo_password(self) -> None:
        invalid = self.client.post(f"{AUTH}/register", json={**SIGNUP, "email": "bad-email", "password": "too short"})
        self.assertEqual(invalid.status_code, 422)
        self.assertNotIn("too short", invalid.text)
        self.assertNotIn("input", invalid.json()["detail"][0])

    def test_previous_email_accounts_get_standard_access_on_upgrade(self) -> None:
        first = self.client.post(f"{AUTH}/register", json=SIGNUP).raise_for_status()
        with transaction(self.db_path) as db:
            db.execute("UPDATE users SET is_adult = 0, date_of_birth = ? WHERE user_id = ?",
                       ("2020-01-01", first.json()["user"]["id"]))
        self.assertEqual(self.client.post(f"{AUTH}/register", json=SIGNUP).status_code, 409)
        initialize_database(self.db_path)
        login = self.client.post(f"{AUTH}/login", json={"email": SIGNUP["email"], "password": PASSWORD}).raise_for_status()
        self.assertTrue(verify_token(login.json()["access_token"], self.secret).is_adult)
