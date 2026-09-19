"""One-door auth: POST /api/v1/auth/user/continue.

A verified WhatsApp OTP either signs the account in or creates it, so the
customer never has to know whether they already have an account. These tests pin
the branch that matters most: an account that exists but is blocked or deleted
must be REFUSED, never silently recreated — otherwise a blocked user clears their
own block by requesting a fresh code.

Harness mirrors test_user_signup.py.
"""

from __future__ import annotations

import os
import tempfile
import unittest
from datetime import datetime, timezone

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app import create_app
from auth import hash_password
from config import get_settings
from phone_utils import normalize_phone
from supabase_store import AdminUser, AppUser, Base, normalize_database_url
from verifyway import _mint_verification_token

NEW_PHONE = "+9647700000300"
EXISTING_PHONE = "+9647700000002"
BLOCKED_PHONE = "+9647700000010"
DELETED_PHONE = "+9647700000011"
ADMIN_PHONE = "+9647700000001"


def _vtoken(phone: str) -> str:
    return _mint_verification_token(normalize_phone(phone))


class AuthContinueTest(unittest.TestCase):
    def setUp(self) -> None:
        temp_db = tempfile.NamedTemporaryFile(prefix="auth_continue_", suffix=".db", delete=False)
        temp_db.close()
        self.db_path = temp_db.name

        os.environ["ESIM_ACCESS_ACCESS_CODE"] = "test-code"
        os.environ["ESIM_ACCESS_SECRET_KEY"] = "test-secret"
        os.environ["DATABASE_URL"] = f"sqlite:///{self.db_path}"
        os.environ["AUTH_SECRET_KEY"] = "test-auth-secret"
        get_settings.cache_clear()

        self.engine = create_engine(
            normalize_database_url(os.environ["DATABASE_URL"]),
            connect_args={"check_same_thread": False},
            future=True,
        )
        Base.metadata.create_all(self.engine)
        self.session_factory = sessionmaker(bind=self.engine, autoflush=False, autocommit=False, future=True)
        stamp = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
        with self.session_factory() as session:
            session.add(
                AppUser(
                    phone=EXISTING_PHONE,
                    name="Existing User",
                    status="active",
                    password_hash=hash_password("StrongPass123"),
                )
            )
            session.add(
                AppUser(phone=BLOCKED_PHONE, name="Blocked User", status="blocked", blocked_at=stamp)
            )
            session.add(
                AppUser(phone=DELETED_PHONE, name="Deleted User", status="deleted", deleted_at=stamp)
            )
            session.add(
                AdminUser(
                    phone=ADMIN_PHONE,
                    name="Admin User",
                    status="active",
                    role="admin",
                    password_hash=hash_password("StrongPass123"),
                )
            )
            session.commit()

    def tearDown(self) -> None:
        self.engine.dispose()
        if os.path.exists(self.db_path):
            os.remove(self.db_path)
        get_settings.cache_clear()

    def _continue(self, client: TestClient, phone: str, token: str | None = None):
        return client.post(
            "/api/v1/auth/user/continue",
            json={"phone": phone, "verificationToken": token or _vtoken(phone)},
        )

    # ── creates when absent ──────────────────────────────────────────

    def test_unknown_phone_creates_the_account_and_signs_in(self) -> None:
        with TestClient(create_app()) as client:
            r = self._continue(client, NEW_PHONE)
            self.assertEqual(r.status_code, 200, r.text)
            body = r.json()
            self.assertTrue(body.get("accessToken"))
            self.assertEqual(body.get("phone"), NEW_PHONE)
            self.assertEqual(body.get("subjectType"), "user")
            self.assertTrue(body.get("isNewAccount"))

            me = client.get(
                "/api/v1/auth/me", headers={"Authorization": f"Bearer {body['accessToken']}"}
            )
            self.assertEqual(me.status_code, 200, me.text)

        with self.session_factory() as session:
            row = session.scalar(select(AppUser).where(AppUser.phone == NEW_PHONE))
            self.assertIsNotNone(row)
            self.assertEqual(row.status, "active")
            # Created the same way signup creates: no name, no password.
            self.assertEqual(row.name, "")
            self.assertIsNone(row.password_hash)

    # ── signs in when present ────────────────────────────────────────

    def test_known_phone_signs_in_without_creating_a_duplicate(self) -> None:
        with TestClient(create_app()) as client:
            r = self._continue(client, EXISTING_PHONE)
            self.assertEqual(r.status_code, 200, r.text)
            body = r.json()
            self.assertFalse(body.get("isNewAccount"))
            self.assertEqual(body.get("name"), "Existing User")

        with self.session_factory() as session:
            rows = session.scalars(select(AppUser).where(AppUser.phone == EXISTING_PHONE)).all()
            self.assertEqual(len(rows), 1)
            # The existing password must survive an OTP sign-in.
            self.assertIsNotNone(rows[0].password_hash)

    def test_second_call_signs_the_same_account_in(self) -> None:
        """First call creates, second must NOT create again."""
        with TestClient(create_app()) as client:
            first = self._continue(client, NEW_PHONE)
            second = self._continue(client, NEW_PHONE)
            self.assertTrue(first.json().get("isNewAccount"))
            self.assertFalse(second.json().get("isNewAccount"))
            self.assertEqual(first.json().get("userId"), second.json().get("userId"))

        with self.session_factory() as session:
            rows = session.scalars(select(AppUser).where(AppUser.phone == NEW_PHONE)).all()
            self.assertEqual(len(rows), 1)

    def test_admin_phone_signs_in_as_admin(self) -> None:
        with TestClient(create_app()) as client:
            r = self._continue(client, ADMIN_PHONE)
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(r.json().get("subjectType"), "admin")
            self.assertFalse(r.json().get("isNewAccount"))

        with self.session_factory() as session:
            # Must not have shadowed the admin with a new app user.
            self.assertIsNone(session.scalar(select(AppUser).where(AppUser.phone == ADMIN_PHONE)))

    # ── refuses inactive accounts instead of recreating them ─────────

    def test_blocked_account_is_refused_not_recreated(self) -> None:
        with TestClient(create_app()) as client:
            r = self._continue(client, BLOCKED_PHONE)
            self.assertEqual(r.status_code, 403, r.text)

        with self.session_factory() as session:
            row = session.scalar(select(AppUser).where(AppUser.phone == BLOCKED_PHONE))
            self.assertEqual(row.status, "blocked")
            self.assertIsNotNone(row.blocked_at)

    def test_deleted_account_is_refused_not_recreated(self) -> None:
        with TestClient(create_app()) as client:
            r = self._continue(client, DELETED_PHONE)
            self.assertEqual(r.status_code, 403, r.text)

        with self.session_factory() as session:
            rows = session.scalars(select(AppUser).where(AppUser.phone == DELETED_PHONE)).all()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0].status, "deleted")
            self.assertIsNotNone(rows[0].deleted_at)

    # ── OTP is still mandatory ───────────────────────────────────────

    def test_missing_otp_proof_is_rejected(self) -> None:
        with TestClient(create_app()) as client:
            r = client.post("/api/v1/auth/user/continue", json={"phone": NEW_PHONE})
            self.assertIn(r.status_code, (400, 422))
        with self.session_factory() as session:
            self.assertIsNone(session.scalar(select(AppUser).where(AppUser.phone == NEW_PHONE)))

    def test_token_minted_for_another_phone_is_rejected(self) -> None:
        with TestClient(create_app()) as client:
            r = self._continue(client, NEW_PHONE, token=_vtoken("+9647700000999"))
            self.assertEqual(r.status_code, 400, r.text)
        with self.session_factory() as session:
            self.assertIsNone(session.scalar(select(AppUser).where(AppUser.phone == NEW_PHONE)))

    def test_phone_is_normalized_before_lookup(self) -> None:
        """Local format must reach the SAME account, not create a second one."""
        local = "0" + EXISTING_PHONE[len("+964"):]  # 07700000002
        with TestClient(create_app()) as client:
            r = self._continue(client, local)
            self.assertEqual(r.status_code, 200, r.text)
            self.assertFalse(r.json().get("isNewAccount"))
        with self.session_factory() as session:
            self.assertEqual(
                len(session.scalars(select(AppUser).where(AppUser.phone == EXISTING_PHONE)).all()), 1
            )

    # ── the old endpoints still work for shipped app builds ──────────

    def test_legacy_signup_and_otp_login_still_work(self) -> None:
        with TestClient(create_app()) as client:
            signup = client.post(
                "/api/v1/auth/user/signup",
                json={"phone": "+9647700000400", "verificationToken": _vtoken("+9647700000400")},
            )
            self.assertEqual(signup.status_code, 200, signup.text)
            otp_login = client.post(
                "/api/v1/auth/user/otp-login",
                json={"phone": EXISTING_PHONE, "verificationToken": _vtoken(EXISTING_PHONE)},
            )
            self.assertEqual(otp_login.status_code, 200, otp_login.text)


if __name__ == "__main__":
    unittest.main()
