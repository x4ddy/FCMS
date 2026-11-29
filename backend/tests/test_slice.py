import os
import secrets
import sqlite3
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from fastapi.testclient import TestClient

from backend.services.familycart_service.app import app as familycart_app
from backend.services.user_service.db import database_path, initialize_database as initialize_users
from backend.shared.tokens import Identity, issue_token

CARTS_URL = "/api/v1/households/demo-household/carts"


class FirstSliceTests(unittest.TestCase):
    def setUp(self) -> None:
        folder = self.enterContext(TemporaryDirectory())
        self.db_path = Path(folder) / "test.sqlite3"
        self.secret = secrets.token_hex(32)
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "FAMILYCART_DB_PATH": str(self.db_path),
                    "FAMILYCART_JWT_SECRET": self.secret,
                },
            )
        )
        initialize_users(database_path())
        self.familycart = self.enterContext(TestClient(familycart_app))

    def headers_for(self, user_id: str, *, adult: bool = True) -> dict[str, str]:
        return {"Authorization": "Bearer " + issue_token(Identity(user_id, adult), self.secret)}

    def test_primary_sees_both_seeded_carts(self) -> None:
        headers = self.headers_for("user-primary")
        response = self.familycart.get(CARTS_URL, headers=headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            [
                {
                    "id": "adults-only-cart",
                    "name": "Adults-Only Cart",
                    "adults_only": True,
                    "can_edit_items": True,
                    "can_manage_access": True,
                    "can_checkout": True,
                    "inventory_store_id": None,
                    "inventory_store_name": None,
                },
                {
                    "id": "regular-cart",
                    "name": "Regular Cart",
                    "adults_only": False,
                    "can_edit_items": True,
                    "can_manage_access": True,
                    "can_checkout": True,
                    "inventory_store_id": None,
                    "inventory_store_name": None,
                },
            ],
        )

    def test_child_is_a_member_with_no_visible_carts(self) -> None:
        headers = self.headers_for("user-child", adult=False)
        response = self.familycart.get(CARTS_URL, headers=headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), [])

    def test_missing_or_invalid_token_returns_401(self) -> None:
        identity = Identity(user_id="user-primary", is_adult=True)
        wrong_signature = issue_token(identity, secrets.token_hex(32))
        with patch("backend.shared.tokens.datetime") as clock:
            clock.now.return_value = datetime.now(timezone.utc) - timedelta(hours=1)
            expired_token = issue_token(identity, self.secret)

        cases = {
            "missing header": None,
            "wrong scheme": "Basic example",
            "malformed token": "Bearer invalid",
            "wrong signature": f"Bearer {wrong_signature}",
            "expired token": f"Bearer {expired_token}",
        }
        for case, authorization in cases.items():
            with self.subTest(case=case):
                headers = {"Authorization": authorization} if authorization else {}
                response = self.familycart.get(CARTS_URL, headers=headers)
                self.assertEqual(response.status_code, 401)
                self.assertEqual(response.headers["www-authenticate"], "Bearer")

    def test_current_membership_is_checked_with_the_same_token(self) -> None:
        headers = self.headers_for("user-primary")
        self.assertEqual(self.familycart.get(CARTS_URL, headers=headers).status_code, 200)
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.execute(
                "UPDATE household_members SET active = 0 WHERE household_id = ? AND user_id = ?",
                ("demo-household", "user-primary"),
            )
        self.assertEqual(self.familycart.get(CARTS_URL, headers=headers).status_code, 404)
