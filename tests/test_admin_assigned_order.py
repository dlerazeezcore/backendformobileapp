"""Admin-assigned ("concierge") eSIM orders.

An admin buys an eSIM on a registered customer's behalf and it is attributed to
that customer, who then sees it exactly as if they had bought it themselves.
These tests pin the security properties that make that safe:

  * ownership follows ``targetUserId`` and nothing else,
  * an admin can never book against a customer's card,
  * an app user can never order for somebody else,
  * assigning an order never rewrites the customer's account row,
  * provenance is server-written and cannot be forged by a client.

Harness mirrors ``test_managed_order_auth_binding.py``.
"""

from __future__ import annotations

import os
import tempfile
import unittest
import uuid
from datetime import datetime, timezone
from typing import Generator

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker

from auth import create_access_token
from config import get_settings
from esim_access_api import register_esim_access_routes
from supabase_store import (
    AdminUser,
    AppUser,
    Base,
    CustomerOrder,
    ESimLifecycleEvent,
    ExchangeRate,
    OrderItem,
    normalize_database_url,
)

ADMIN_ID = "11111111-1111-1111-1111-111111111111"
ADMIN_PHONE = "+9647700000001"
WEAK_ADMIN_ID = "22222222-2222-2222-2222-222222222222"
WEAK_ADMIN_PHONE = "+9647700000002"
OWNER_ADMIN_ID = "33333333-3333-3333-3333-333333333333"
OWNER_ADMIN_PHONE = "+9647700000003"


class _ManagedOrderProvider:
    """Echoes the request transactionId like the real provider does."""

    def __init__(self) -> None:
        self.orders: list[object] = []

    async def order_profiles(self, payload):
        self.orders.append(payload)
        txn = payload.transaction_id
        return type(
            "ProviderResponse",
            (),
            {
                "model_dump": staticmethod(
                    lambda **_: {
                        "success": True,
                        "errorCode": "0",
                        "obj": {"orderNo": "ORD-PROVIDER-1", "transactionId": txn},
                    }
                )
            },
        )()


class _ExplodingFibProvider:
    """Any call here means the FIB branch was reachable — it must not be."""

    def __init__(self) -> None:
        self.calls = 0

    async def get_payment_status(self, payment_id: str):
        self.calls += 1
        raise AssertionError("FIB verification must be unreachable on the admin path")


class AdminAssignedOrderTest(unittest.TestCase):
    def setUp(self) -> None:
        temp_db = tempfile.NamedTemporaryFile(prefix="admin_assign_", suffix=".db", delete=False)
        temp_db.close()
        self.db_path = temp_db.name

        self.customer_id = str(uuid.uuid4())
        self.customer_phone = "+9647701230001"
        self.other_user_id = str(uuid.uuid4())
        self.other_user_phone = "+9647701230002"
        self.blocked_user_id = str(uuid.uuid4())
        self.blocked_user_phone = "+9647701230003"
        self.deleted_user_id = str(uuid.uuid4())
        self.deleted_user_phone = "+9647701230004"

        # A distinctive account state we assert survives the assignment.
        self.last_login = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)

        os.environ["AUTH_SECRET_KEY"] = "test-auth-secret"
        os.environ["ESIM_ACCESS_ACCESS_CODE"] = "test-code"
        os.environ["ESIM_ACCESS_SECRET_KEY"] = "test-secret"
        get_settings.cache_clear()

        engine = create_engine(
            normalize_database_url(f"sqlite:///{self.db_path}"),
            connect_args={"check_same_thread": False},
            future=True,
        )
        Base.metadata.create_all(engine)
        self.session_factory = sessionmaker(bind=engine, autoflush=False, autocommit=False, future=True)

        with self.session_factory() as session:
            session.add(
                AppUser(
                    id=self.customer_id,
                    phone=self.customer_phone,
                    name="Concierge Customer",
                    email="customer@example.com",
                    status="active",
                    is_loyalty=False,
                    notes="VIP walk-in",
                    last_login_at=self.last_login,
                )
            )
            session.add(
                AppUser(
                    id=self.other_user_id,
                    phone=self.other_user_phone,
                    name="Somebody Else",
                    status="active",
                )
            )
            session.add(
                AppUser(
                    id=self.blocked_user_id,
                    phone=self.blocked_user_phone,
                    name="Blocked User",
                    status="blocked",
                    blocked_at=self.last_login,
                )
            )
            session.add(
                AppUser(
                    id=self.deleted_user_id,
                    phone=self.deleted_user_phone,
                    name="Deleted User",
                    status="active",
                    deleted_at=self.last_login,
                )
            )
            session.add(
                AdminUser(
                    id=ADMIN_ID,
                    phone=ADMIN_PHONE,
                    name="Orders Admin",
                    status="active",
                    role="admin",
                    can_manage_orders=True,
                )
            )
            # SEC-3: an admin WITHOUT can_manage_orders must be refused.
            session.add(
                AdminUser(
                    id=WEAK_ADMIN_ID,
                    phone=WEAK_ADMIN_PHONE,
                    name="Content Only Admin",
                    status="active",
                    role="admin",
                    can_manage_content=True,
                )
            )
            # ...but an owner with no granular flags still bypasses them.
            session.add(
                AdminUser(
                    id=OWNER_ADMIN_ID,
                    phone=OWNER_ADMIN_PHONE,
                    name="Owner",
                    status="active",
                    role="owner",
                )
            )
            session.add(
                ExchangeRate(base_currency="USD", quote_currency="IQD", rate=1450.0, active=True)
            )
            session.commit()

        app = FastAPI()

        def _get_db() -> Generator[Session, None, None]:
            session = self.session_factory()
            try:
                yield session
            finally:
                session.close()

        self.provider = _ManagedOrderProvider()

        def _get_provider() -> _ManagedOrderProvider:
            return self.provider

        register_esim_access_routes(app, _get_db, _get_provider)
        self.fib = _ExplodingFibProvider()
        app.state.fib_payment_api = self.fib
        self.app = app
        self.client = TestClient(app)
        self.engine = engine

    def tearDown(self) -> None:
        self.engine.dispose()
        if os.path.exists(self.db_path):
            os.remove(self.db_path)
        get_settings.cache_clear()

    # ── helpers ──────────────────────────────────────────────────────

    def _auth(self, subject_id: str, phone: str, subject_type: str) -> dict[str, str]:
        token = create_access_token(
            subject_id=subject_id,
            phone=phone,
            subject_type=subject_type,
            secret_key="test-auth-secret",
            ttl_seconds=3600,
        )
        return {"Authorization": f"Bearer {token}"}

    def _admin_auth(self) -> dict[str, str]:
        return self._auth(ADMIN_ID, ADMIN_PHONE, "admin")

    def _customer_auth(self) -> dict[str, str]:
        return self._auth(self.customer_id, self.customer_phone, "user")

    def _assign_body(self, **overrides) -> dict:
        body = {
            "providerRequest": {
                "transactionId": f"ADMIN-{uuid.uuid4().hex[:10]}",
                "packageInfoList": [{"packageCode": "PKG-001", "count": 1, "price": 1000}],
            },
            # Deliberately NOT the target's details — the server must ignore this.
            "user": {"phone": "+9647709999999", "name": "Spoofed Payload User"},
            "targetUserId": self.customer_id,
            "platformCode": "tulip-admin",
            "platformName": "Tulip Admin",
            "packageCode": "PKG-001",
            "countryCode": "IQ",
            "countryName": "Iraq",
            "currencyCode": "IQD",
            "providerCurrencyCode": "USD",
            "paymentMethod": "loyalty",
            "paymentStatus": "paid",
        }
        body.update(overrides)
        return body

    def _post(self, body: dict, headers: dict[str, str]):
        return self.client.post("/api/v1/esim-access/orders/managed", json=body, headers=headers)

    # ── the happy path ───────────────────────────────────────────────

    def test_admin_assigns_order_to_target_user(self) -> None:
        response = self._post(self._assign_body(), self._admin_auth())
        self.assertEqual(response.status_code, 200, response.text)

        with self.session_factory() as session:
            order = session.scalar(select(CustomerOrder))
            item = session.scalar(select(OrderItem))
            self.assertIsNotNone(order)
            self.assertIsNotNone(item)
            # Ownership follows targetUserId, NOT the spoofed payload phone.
            self.assertEqual(order.user_id, self.customer_id)
            self.assertEqual(order.payment_method, "loyalty")
            self.assertEqual(item.provider_order_no, "ORD-PROVIDER-1")
            # Retail price, not zero — this is a sale, not a giveaway.
            self.assertGreater(item.sale_price_minor or 0, 0)
            # The spoofed payload user must not have been created.
            self.assertIsNone(
                session.scalar(select(AppUser).where(AppUser.phone == "+9647709999999"))
            )

    def test_assigned_profile_is_visible_to_the_target_user(self) -> None:
        self._post(self._assign_body(), self._admin_auth())
        response = self.client.get(
            "/api/v1/esim-access/profiles/my", headers=self._customer_auth()
        )
        self.assertEqual(response.status_code, 200, response.text)
        profiles = (response.json().get("data") or {}).get("profiles") or []
        self.assertEqual(len(profiles), 1)
        self.assertEqual(profiles[0]["userId"], self.customer_id)
        self.assertEqual(profiles[0]["packageCode"], "PKG-001")

    def test_admin_can_read_the_assigned_profile_via_user_id(self) -> None:
        self._post(self._assign_body(), self._admin_auth())
        response = self.client.get(
            f"/api/v1/esim-access/profiles/my?userId={self.customer_id}",
            headers=self._admin_auth(),
        )
        self.assertEqual(response.status_code, 200, response.text)
        profiles = (response.json().get("data") or {}).get("profiles") or []
        self.assertEqual(len(profiles), 1)
        self.assertEqual(profiles[0]["userId"], self.customer_id)

    def test_owner_role_bypasses_the_granular_permission(self) -> None:
        response = self._post(
            self._assign_body(), self._auth(OWNER_ADMIN_ID, OWNER_ADMIN_PHONE, "admin")
        )
        self.assertEqual(response.status_code, 200, response.text)

    # ── payment safety ───────────────────────────────────────────────

    def test_admin_fib_request_is_coerced_to_loyalty_and_never_verified(self) -> None:
        """An admin must never be able to book against the customer's card."""
        body = self._assign_body(
            paymentMethod="fib",
            paymentProvider="fib",
            paymentProviderPaymentId="fib-should-not-be-used",
        )
        response = self._post(body, self._admin_auth())
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.fib.calls, 0)
        with self.session_factory() as session:
            order = session.scalar(select(CustomerOrder))
            self.assertEqual(order.payment_method, "loyalty")

    def test_customfields_payment_override_cannot_reach_fib(self) -> None:
        body = self._assign_body(customFields={"paymentMethod": "fib"})
        response = self._post(body, self._admin_auth())
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.fib.calls, 0)
        with self.session_factory() as session:
            self.assertEqual(session.scalar(select(CustomerOrder)).payment_method, "loyalty")

    def test_target_does_not_need_the_loyalty_flag(self) -> None:
        """The ADMIN comps it; the customer is an ordinary non-loyalty account."""
        with self.session_factory() as session:
            self.assertFalse(session.get(AppUser, self.customer_id).is_loyalty)
        self.assertEqual(self._post(self._assign_body(), self._admin_auth()).status_code, 200)

    # ── authorization ────────────────────────────────────────────────

    def test_admin_without_can_manage_orders_is_refused(self) -> None:
        response = self._post(
            self._assign_body(), self._auth(WEAK_ADMIN_ID, WEAK_ADMIN_PHONE, "admin")
        )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(len(self.provider.orders), 0)

    def test_admin_without_target_user_id_is_rejected(self) -> None:
        body = self._assign_body()
        body.pop("targetUserId")
        response = self._post(body, self._admin_auth())
        self.assertEqual(response.status_code, 422)
        self.assertEqual(len(self.provider.orders), 0)

    def test_unknown_target_user_is_404(self) -> None:
        response = self._post(
            self._assign_body(targetUserId=str(uuid.uuid4())), self._admin_auth()
        )
        self.assertEqual(response.status_code, 404)
        self.assertEqual(len(self.provider.orders), 0)

    def test_blocked_target_user_is_refused(self) -> None:
        response = self._post(
            self._assign_body(targetUserId=self.blocked_user_id), self._admin_auth()
        )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(len(self.provider.orders), 0)

    def test_soft_deleted_target_user_is_refused(self) -> None:
        response = self._post(
            self._assign_body(targetUserId=self.deleted_user_id), self._admin_auth()
        )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(len(self.provider.orders), 0)

    def test_app_user_cannot_order_for_someone_else(self) -> None:
        body = self._assign_body(targetUserId=self.other_user_id, paymentMethod="fib")
        response = self._post(body, self._customer_auth())
        self.assertEqual(response.status_code, 403)
        self.assertEqual(len(self.provider.orders), 0)

    def test_app_user_may_name_themselves(self) -> None:
        """Self-targeting is harmless and must not break normal checkout."""
        body = self._assign_body(targetUserId=self.customer_id, paymentMethod="loyalty")
        response = self._post(body, self._customer_auth())
        # Refused for lacking the loyalty flag, NOT for the targetUserId —
        # i.e. it got past the ownership check to the ordinary comp gate.
        self.assertEqual(response.status_code, 403)
        self.assertIn("Loyalty checkout", response.json().get("detail", ""))

    # ── account integrity ────────────────────────────────────────────

    def test_assignment_does_not_rewrite_the_customer_account(self) -> None:
        self._post(self._assign_body(), self._admin_auth())
        with self.session_factory() as session:
            customer = session.get(AppUser, self.customer_id)
            self.assertEqual(customer.phone, self.customer_phone)
            self.assertEqual(customer.name, "Concierge Customer")
            self.assertEqual(customer.email, "customer@example.com")
            self.assertEqual(customer.notes, "VIP walk-in")
            self.assertFalse(customer.is_loyalty)
            self.assertEqual(customer.status, "active")
            self.assertIsNone(customer.blocked_at)
            self.assertIsNone(customer.deleted_at)
            # The regression that motivated the user_id kwarg: ensure_user used
            # to null last_login_at on every order.
            self.assertIsNotNone(customer.last_login_at)

    # ── provenance & audit ───────────────────────────────────────────

    def test_provenance_is_recorded_on_the_order_item(self) -> None:
        self._post(self._assign_body(), self._admin_auth())
        with self.session_factory() as session:
            item = session.scalar(select(OrderItem))
            self.assertEqual(item.custom_fields.get("assignmentSource"), "admin_assign")
            self.assertEqual(item.custom_fields.get("assignedByAdminId"), ADMIN_ID)
            self.assertEqual(item.custom_fields.get("assignedByAdminPhone"), ADMIN_PHONE)

    def test_app_user_cannot_forge_admin_provenance(self) -> None:
        """customFields is client-supplied — the reserved keys must be stripped."""
        with self.session_factory() as session:
            session.get(AppUser, self.customer_id).is_loyalty = True
            session.commit()
        body = self._assign_body(
            customFields={
                "assignmentSource": "admin_assign",
                "assignedByAdminId": "not-a-real-admin",
                "assignedByAdminPhone": "+9640000000000",
                "keepMe": "yes",
            },
        )
        body.pop("targetUserId")
        response = self._post(body, self._customer_auth())
        self.assertEqual(response.status_code, 200, response.text)
        with self.session_factory() as session:
            item = session.scalar(select(OrderItem))
            self.assertNotIn("assignmentSource", item.custom_fields)
            self.assertNotIn("assignedByAdminId", item.custom_fields)
            self.assertNotIn("assignedByAdminPhone", item.custom_fields)
            # Unreserved keys are left alone.
            self.assertEqual(item.custom_fields.get("keepMe"), "yes")

    def test_lifecycle_events_name_the_acting_admin(self) -> None:
        self._post(self._assign_body(), self._admin_auth())
        with self.session_factory() as session:
            events = session.scalars(select(ESimLifecycleEvent)).all()
            by_type = {e.event_type: e for e in events}

            booked = by_type.get("BOOKED")
            self.assertIsNotNone(booked)
            # The BOOKED row records who PLACED it, not who owns it.
            self.assertEqual(booked.actor_type, "admin")
            self.assertEqual(booked.actor_phone, ADMIN_PHONE)
            self.assertEqual(booked.source, "admin_assign")

            assigned = by_type.get("order.admin_assigned")
            self.assertIsNotNone(assigned)
            self.assertEqual(assigned.actor_type, "admin")
            self.assertEqual(assigned.actor_phone, ADMIN_PHONE)
            self.assertEqual(assigned.payload.get("targetUserId"), self.customer_id)
            self.assertEqual(assigned.payload.get("assignedByAdminId"), ADMIN_ID)

    def test_normal_self_purchase_still_books_as_the_user(self) -> None:
        """Regression: the shared path must not start claiming 'admin'."""
        with self.session_factory() as session:
            session.get(AppUser, self.customer_id).is_loyalty = True
            session.commit()
        body = self._assign_body()
        body.pop("targetUserId")
        response = self._post(body, self._customer_auth())
        self.assertEqual(response.status_code, 200, response.text)
        with self.session_factory() as session:
            booked = session.scalar(
                select(ESimLifecycleEvent).where(ESimLifecycleEvent.event_type == "BOOKED")
            )
            self.assertEqual(booked.actor_type, "user")
            self.assertEqual(booked.actor_phone, self.customer_phone)
            self.assertEqual(booked.source, "internal_api")
            self.assertIsNone(
                session.scalar(
                    select(ESimLifecycleEvent).where(
                        ESimLifecycleEvent.event_type == "order.admin_assigned"
                    )
                )
            )


if __name__ == "__main__":
    unittest.main()
