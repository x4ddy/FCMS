"""Household roles, shared addresses, live address updates and private lists."""

import os
import secrets
import sqlite3
import time
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient

from backend.services.auth_service.app import app as auth_app
from backend.services.familycart_service import live_sync
from backend.services.familycart_service.app import app, live_view
from backend.services.familycart_service.db import initialize_database, transaction
from backend.services.user_service.db import initialize_database as initialize_users
from backend.shared.tokens import Identity, issue_token

API = "/api/v1"


class FamilyCase(unittest.TestCase):
    def setUp(self) -> None:
        folder = Path(self.enterContext(TemporaryDirectory()))
        self.users = folder / "users.sqlite3"
        self.secret = secrets.token_hex(32)
        self.enterContext(patch.dict(os.environ, {
            "FAMILYCART_DB_PATH": str(folder / "family.sqlite3"), "FAMILYCART_USER_DB_PATH": str(self.users),
            "FAMILYCART_JWT_SECRET": self.secret, "FAMILYCART_REDIS_URL": "redis://127.0.0.1:1/0",
            "FAMILYCART_SYNC_INTERVAL_SECONDS": "3600",
        }))
        initialize_users(self.users)
        self.client = self.enterContext(TestClient(app))
        self.changed: list[str] = []
        live_sync._listener = self.changed.append
        self.p, self.m, self.c = self.h("p"), self.h("m"), self.h("c", adult=False)
        self.root = self.household(self.p, "Pat")
        self.join(self.root, self.p, self.m, "Morgan")
        self.join(self.root, self.p, self.c, "Casey")
        self.call("POST", f"{self.root}/addresses", self.m, 201, **self.address("Morgan"))
        self.call("POST", f"{self.root}/addresses", self.c, 201, **self.address("Casey"))
        self.adult_sku = next(sku for sku, product in app.state.products.items() if product.min_age)
        self.changed.clear()

    def h(self, user: str, *, adult: bool = True) -> dict[str, str]:
        return {"Authorization": f"Bearer {issue_token(Identity(user, adult), self.secret)}"}

    def call(self, method, path, headers, status=200, **json):
        response = self.client.request(method, API + path, headers=headers, json=json or None)
        self.assertEqual(response.status_code, status, response.text)
        return response.json() if response.content else None

    def household(self, headers, name):
        return "/households/" + self.call("POST", "/households", headers, 201, name=f"{name} home", display_name=name,
                                          address=self.address(name))["id"]

    def join(self, root, primary, headers, name, status=200):
        code = self.call("POST", f"{root}/invitations", primary, 201)["invitation_code"]
        return self.call("POST", "/household-invitations/accept", headers, status, invitation_code=code, display_name=name)

    def members(self):
        return {row["id"]: row for row in self.call("GET", f"{self.root}/members?include_roles=true", self.p)}

    def snapshot(self):
        with transaction(app.state.db_path) as db:
            snapshots, _ = live_sync.build_snapshots(db, [self.root.split("/")[-1]], lists_since={})
        return next(iter(snapshots.values()))

    def live(self, user, adult=True):
        return live_view(SimpleNamespace(app=app), self.root.split("/")[-1], Identity(user, adult), None, self.snapshot())

    def address(self, label="Home"):
        return dict(label=label, recipient_name=label, address_line1="1 Street", city="Dubai", latitude=25.2, longitude=55.27)


class HouseholdRoleTests(FamilyCase):
    def sees_adult_products(self, headers):
        rows = self.call("GET", f"/products?household_id={self.root.split('/')[-1]}", headers)
        return self.adult_sku in [row["sku"] for row in rows]

    def register_email_member(self):
        with TestClient(auth_app) as auth:
            registered = auth.post(f"{API}/auth/email/register", json={
                "email": "river@example.com", "password": "a long test password", "display_name": "River",
            }).raise_for_status().json()
        headers = {"Authorization": f"Bearer {registered['access_token']}"}
        self.join(self.root, self.p, headers, "River")
        return registered["user"]["id"], headers

    def test_email_invite_activates_primary_user_access_immediately(self):
        member, headers = self.register_email_member()
        self.assertTrue(self.members()[member]["is_adult"])
        self.assertEqual(self.members()[member]["role"], "member")
        self.assertEqual(self.call("GET", f"{self.root}/capabilities", headers), {
            "can_create_adults_only_cart": False, "is_adult": True,
        })
        self.assertTrue(self.sees_adult_products(headers))
        self.assertFalse(self.sees_adult_products(self.c))
        [shared] = self.call("GET", f"{self.root}/carts", headers)
        self.assertTrue(shared["can_checkout"])
        adults_only = self.call("POST", f"{self.root}/carts", self.p, 201, name="Party", adults_only=True)["id"]
        self.call("PUT", f"{self.root}/carts/{adults_only}/grants/{member}", self.p)
        self.call("GET", f"{self.root}/carts/{adults_only}", headers)
        self.assertTrue(self.live(member)["is_adult"])
        self.call("PUT", f"{self.root}/members/{member}/age", self.p, 404, approved=False)
        self.call("POST", f"{self.root}/child-codes", self.p, 404, member_id=member)
        self.assertTrue(self.members()[member]["is_adult"])

    def test_existing_email_members_recover_access_from_previous_household_decisions(self):
        member, _ = self.register_email_member()
        with transaction(app.state.db_path, write=True) as db:
            db.execute("UPDATE household_members SET is_adult = 0, age_status = 'REJECTED' WHERE user_id = ?", (member,))
        with TestClient(app) as restarted:
            response = restarted.get(f"{API}{self.root}/members?include_roles=true", headers=self.p).raise_for_status()
            members = {row["id"]: row for row in response.json()}
            self.assertTrue(members[member]["is_adult"])
            self.assertFalse(members["c"]["is_adult"])

    def test_people_who_were_members_before_keep_their_access(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "old.sqlite3"
            initialize_database(path)
            with closing(sqlite3.connect(path)) as raw:
                # The layout from before age checks: details in their own table, without age_status.
                raw.execute("""CREATE TABLE household_member_profiles AS
                               SELECT household_id, user_id, display_name, is_adult FROM household_members""")
                raw.execute("ALTER TABLE household_members DROP COLUMN age_status")
                raw.commit()
            initialize_database(path)
            initialize_database(path)
            with transaction(path) as db:
                self.assertEqual({row["age_status"] for row in db.execute("SELECT age_status FROM household_members")}, {"APPROVED"})
                self.assertIsNone(db.execute(
                    "SELECT name FROM sqlite_master WHERE name = 'household_member_profiles'").fetchone())


class FamilyAddressTests(FamilyCase):
    def labels(self, headers):
        return sorted(row["label"] for row in self.call("GET", f"{self.root}/addresses", headers))

    def test_invited_members_use_the_household_address(self):
        x = self.h("x")
        self.call("POST", "/households", x, 422, name="X", display_name="X")
        self.join(self.root, self.p, x, "X")
        [address] = self.call("GET", f"{self.root}/addresses", x)
        self.assertEqual((address["label"], address["created_by"]), ("Pat", "p"))
        self.assertEqual(self.live("x")["addresses"], [address])
        path = f"{self.root}/addresses/{address['id']}"
        self.call("PATCH", path, x, 403, latitude=24.0, longitude=54.0)
        self.call("DELETE", path, x, 403)
        self.call("PATCH", path, self.p, latitude=24.0, longitude=54.0)
        self.assertEqual(self.live("x")["addresses"][0]["latitude"], 24.0)

    def test_members_see_their_own_and_the_admins_addresses(self):
        self.call("POST", f"{self.root}/addresses", self.m, 201, **self.address("Office"))
        self.assertEqual(self.labels(self.m), ["Morgan", "Office", "Pat"])
        self.assertEqual(self.labels(self.c), ["Casey", "Pat"])
        self.assertEqual(self.labels(self.p), ["Casey", "Morgan", "Office", "Pat"])
        theirs = self.call("GET", f"{self.root}/addresses", self.p)
        morgan = next(row["id"] for row in theirs if row["label"] == "Morgan")
        self.call("POST", f"{self.root}/addresses/{morgan}/resolve-store", self.c, 404)
        self.call("DELETE", f"{self.root}/addresses/{morgan}", self.c, 403)

    def test_the_view_moves_with_ownership(self):
        successor = self.h("successor")
        self.join(self.root, self.p, successor, "Successor")
        [before] = self.call("GET", f"{self.root}/addresses", successor)
        self.call("PUT", f"{self.root}/members/successor/primary", self.p)
        self.assertEqual(self.labels(successor), ["Casey", "Morgan", "Pat"])
        [after] = self.call("GET", f"{self.root}/addresses", self.p)
        self.assertEqual(after, {**before, "created_by": "successor"})
        self.assertEqual(self.live("p")["addresses"], [after])

    def test_live_updates_show_each_viewer_only_what_they_may_see(self):
        self.changed.clear()
        added = self.call("POST", f"{self.root}/addresses", self.m, 201, **self.address("Flat"))
        self.call("PATCH", f"{self.root}/addresses/{added['id']}", self.m, latitude=24.0, longitude=54.0)
        live = lambda user: sorted(row["label"] for row in self.live(user)["addresses"])
        self.assertEqual((live("p"), live("m"), live("c")), (["Casey", "Flat", "Morgan", "Pat"], ["Flat", "Morgan", "Pat"], ["Casey", "Pat"]))
        self.call("DELETE", f"{self.root}/addresses/{added['id']}", self.p, 204)
        self.assertEqual(live("m"), ["Morgan", "Pat"])
        self.assertEqual(len(self.changed), 3)

    def test_only_the_last_household_address_cannot_be_removed(self):
        addresses = {row["created_by"]: row for row in self.call("GET", f"{self.root}/addresses", self.p)}
        household_address, mine = addresses["p"], addresses["m"]
        self.call("DELETE", f"{self.root}/addresses/{household_address['id']}", self.p, 409)
        self.call("DELETE", f"{self.root}/addresses/{mine['id']}", self.m, 204)
        self.assertEqual(self.labels(self.m), ["Pat"])

    def test_a_removed_members_addresses_go_with_them(self):
        self.call("DELETE", f"{self.root}/members/m", self.p, 204)
        self.assertEqual(self.labels(self.p), ["Casey", "Pat"])
        self.assertNotIn("Morgan", [row["label"] for row in self.snapshot()["addresses"]])

    def test_addresses_stay_inside_their_household(self):
        other = self.household(self.m, "Elsewhere")
        self.assertEqual([row["label"] for row in self.call("GET", f"{other}/addresses", self.m)], ["Elsewhere"])
        self.assertNotIn("Elsewhere", self.labels(self.p))

    def test_personal_addresses_are_not_reachable_through_the_gateway(self):
        from fastapi import HTTPException

        from backend.api_gateway.app import _target_for
        for path in ("addresses", "addresses/x", "addresses/x/resolve-store"):
            with self.assertRaises(HTTPException):
                _target_for(path, None)


class MyListTests(FamilyCase):
    def test_private_to_the_account_and_separate_from_household_lists(self):
        mine = self.call("POST", "/my-lists", self.m, 201, name="Mine")
        self.call("POST", f"{self.root}/lists", self.m, 201, name="Ours")
        self.assertEqual([row["name"] for row in self.call("GET", "/my-lists", self.m)], ["Mine"])
        self.assertEqual([row["name"] for row in self.call("GET", f"{self.root}/lists", self.m)], ["Ours"])
        self.assertEqual(self.call("GET", "/my-lists", self.p), [])
        for method, body in (("GET", {}), ("PATCH", {"name": "x"}), ("DELETE", {})):
            self.call(method, f"/my-lists/{mine['id']}", self.p, 404, **body)
        self.call("POST", f"/my-lists/{mine['id']}/items", self.p, 404, custom_name="x")
        self.assertNotIn("Mine", str(self.snapshot()))

    def test_items_without_any_household(self):
        solo = self.h("solo")
        path = f"/my-lists/{self.call('POST', '/my-lists', solo, 201, name='Solo')['id']}"
        detail = self.call("POST", f"{path}/items/bulk", solo, 201, items=[{"sku": "milk"}, {"custom_name": "Candles"}])
        self.assertEqual([row.get("custom_name") or row["sku"] for row in detail["items"]], ["milk", "Candles"])
        self.assertEqual(self.call("POST", f"{path}/items", solo, 201, sku="milk", quantity=2)["quantity"], 3)
        item = detail["items"][1]["id"]
        self.assertTrue(self.call("PATCH", f"{path}/items/{item}", solo, checked=True)["checked"])
        self.assertEqual(self.call("GET", "/my-lists", solo)[0]["checked_count"], 1)
        self.assertEqual(len(self.call("POST", f"{path}/items/clear-checked", solo)["items"]), 1)
        self.call("DELETE", f"{path}/items/{detail['items'][0]['id']}", solo, 204)
        self.call("DELETE", path, solo, 204)
        self.call("GET", path, solo, 404)

    def test_only_the_chosen_items_go_to_the_household_cart(self):
        cart = self.call("GET", f"{self.root}/carts", self.p)[0]["id"]
        with transaction(app.state.db_path, write=True) as db:
            db.execute("UPDATE carts SET inventory_store_id = 'uae-dubai' WHERE id = ?", (cart,))
        for base, extra in (("/my-lists", {"household_id": self.root.split("/")[-1]}), (f"{self.root}/lists", {})):
            path = f"{base}/{self.call('POST', base, self.m, 201, name='L')['id']}"
            rows = self.call("POST", f"{path}/items/bulk", self.m, 201, items=[{"sku": "milk"}, {"sku": "eggs"}, {"sku": "bread"}])["items"]
            result = self.call("POST", f"{path}/move-to-cart", self.m, target=cart, item_ids=[rows[1]["id"]], **extra)
            self.assertEqual(result["moved"], [rows[1]["id"]])
            self.assertEqual([row["checked"] for row in self.call("GET", path, self.m)["items"]], [False, True, False])
        contributions = self.call("GET", f"{self.root}/carts/{cart}", self.p)["contributions"]
        self.assertEqual(contributions, [{"sku": "eggs", "contributor_id": "m", "quantity": 2}])

    def test_many_quick_changes_are_one_request_and_one_announcement(self):
        for base in ("/my-lists", f"{self.root}/lists"):
            path = f"{base}/{self.call('POST', base, self.m, 201, name='L')['id']}"
            milk, eggs, bread = self.call("POST", f"{path}/items/bulk", self.m, 201,
                                          items=[{"sku": "milk"}, {"sku": "eggs"}, {"sku": "bread"}])["items"]
            self.changed.clear()
            result = self.call("POST", f"{path}/changes", self.m, add=[{"sku": "milk", "quantity": 2}, {"custom_name": "Tape"}, {"sku": "honey"}],
                               set=[{"id": eggs["id"], "quantity": 5}, {"id": milk["id"], "checked": True}, {"id": "gone", "quantity": 2}],
                               remove=[bread["id"], "already-gone"])
            rows = {row.get("custom_name") or row["sku"]: (row["quantity"], row["checked"]) for row in result["list"]["items"]}
            self.assertEqual(rows, {"milk": (3, True), "eggs": (5, False), "Tape": (1, False), "honey": (1, False)})
            self.assertEqual(result["skipped"], [{"id": "gone", "reason": "Item not found"}])
            self.assertLessEqual(len(self.changed), 1)
            self.assertEqual(self.call("GET", path, self.m)["items"], result["list"]["items"])

    def test_batched_changes_keep_the_rules(self):
        path = f"{self.root}/lists/{self.call('POST', self.root + '/lists', self.p, 201, name='L')['id']}"
        theirs = self.call("POST", f"{path}/items", self.p, 201, sku="milk")["id"]
        result = self.call("POST", f"{path}/changes", self.c, add=[{"sku": self.adult_sku}, {"sku": "eggs"}], remove=[theirs])
        self.assertEqual([row["sku"] for row in result["list"]["items"]], ["milk", "eggs"])
        self.assertEqual({row["reason"] for row in result["skipped"]}, {"Product not found", "You can only remove items that you added."})
        self.call("POST", f"{path}/changes", self.h("stranger"), 404, remove=[theirs])
        self.call("POST", f"{path}/changes", self.p, 422, set=[{"id": theirs, "quantity": 0}])
        mine = f"/my-lists/{self.call('POST', '/my-lists', self.m, 201, name='Mine')['id']}"
        self.call("POST", f"{mine}/changes", self.p, 404, add=[{"custom_name": "x"}])

    def test_sending_needs_membership_and_access(self):
        solo = self.h("solo")
        path = f"/my-lists/{self.call('POST', '/my-lists', solo, 201, name='Solo')['id']}"
        item = self.call("POST", f"{path}/items", solo, 201, sku="milk")["id"]
        cart = self.call("GET", f"{self.root}/carts", self.p)[0]["id"]
        self.call("POST", f"{path}/move-to-cart", solo, 404, target=cart, item_ids=[item], household_id=self.root.split("/")[-1])


if __name__ == "__main__":
    unittest.main()
