"""Webhook-independent recovery of confirmed-but-unrecorded FIB charges.

A charge only becomes deliverable once it exists in ``payment_attempts`` as
paid. Historically only two things ever wrote that row — FIB's webhook, and a
client status poll that happened to observe PAID — and neither is under our
control. On 2026-08-25 both missed the same payment: the deployment carried no
FIB_PAYMENT_WEBHOOK_SECRET so every callback was answered 503, and the app's
last poll landed two seconds before FIB's status flipped, then stopped when the
user left the screen. The customer was charged 1,000 IQD and got nothing, and
the order finalizer could not help — its candidate query starts from the very
row that was never written.

``reconcile_unrecorded_fib_checkouts`` closes that loop from our side: it walks
the checkouts WE recorded, asks FIB what became of each, and writes the missing
paid row. These tests pin the contract:

  * a checkout FIB confirms as PAID becomes a paid, owner-bound attempt, priced
    from FIB's own response — and the order sweep then delivers it end-to-end;
  * a checkout that resolved any other way never invents a payment;
  * every terminal answer is remembered, so a resolved checkout is asked about
    exactly once no matter how often the sweep runs;
  * a live checkout inside the grace window is never raced, and one unreachable
    payment never aborts the pass.
"""
from __future__ import annotations

import asyncio
import os
import tempfile
import unittest
import uuid
from datetime import timedelta
from typing import Any, Generator

from fastapi import FastAPI
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker

from config import get_settings
from esim_access_api import (
    APP_TIMEZONE,
    register_esim_access_routes,
    sweep_unprovisioned_fib_orders,
)
from fib_payment_api import (
    CreatePaymentResponse,
    FIBPaymentAPIError,
    PaymentAmount,
    PaymentStatusResponse,
    _build_checkout_context_payload,
    _checkout_event_id_by_payment,
    reconcile_unrecorded_fib_checkouts,
)
from supabase_store import (
    AppUser,
    Base,
    ExchangeRate,
    PaymentAttempt,
    PaymentProviderEvent,
    SupabaseStore,
    normalize_database_url,
    utcnow,
)


class _RecordingEsimProvider:
    def __init__(self) -> None:
        self.order_calls = 0
        self.transaction_ids: list[str] = []

    async def order_profiles(self, request):
        self.order_calls += 1
        txn = request.transaction_id
        self.transaction_ids.append(txn)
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


class _ScriptedFibProvider:
    """Answers each payment id from a script; anything unscripted 404s the way
    FIB does once a payment ages out of its retention window."""

    def __init__(self, statuses: dict[str, Any], *, paid_minutes_ago: int = 45) -> None:
        self.statuses = statuses
        self.paid_minutes_ago = paid_minutes_ago
        self.calls: list[str] = []

    async def get_payment_status(self, payment_id: str) -> PaymentStatusResponse:
        self.calls.append(payment_id)
        outcome = self.statuses.get(payment_id)
        if outcome is None:
            raise FIBPaymentAPIError(status_code=404, error_code="NOT_FOUND")
        if isinstance(outcome, Exception):
            raise outcome
        status_value, amount = outcome
        # FIB stamps every confirmed charge with when it was actually paid, and
        # the finalizer's grace window is measured against that — not against
        # when we got around to asking. Mirror it.
        paid_at = (
            (utcnow() - timedelta(minutes=self.paid_minutes_ago)).isoformat()
            if status_value.upper() == "PAID"
            else None
        )
        return PaymentStatusResponse(
            paymentId=payment_id,
            status=status_value,
            paidAt=paid_at,
            amount=PaymentAmount(amount=amount, currency="IQD"),
        )


class FibCheckoutReconcilerTest(unittest.TestCase):
    PACKAGE_CODE = "PKG-FIB-1"
    PROVIDER_PRICE_MINOR = 100000

    def setUp(self) -> None:
        temp_db = tempfile.NamedTemporaryFile(prefix="fib_reconcile_", suffix=".db", delete=False)
        temp_db.close()
        self.db_path = temp_db.name
        self.user_id = str(uuid.uuid4())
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
                AppUser(id=self.user_id, phone="+9647701230001", name="Buyer", status="active")
            )
            session.add(
                ExchangeRate(base_currency="USD", quote_currency="IQD", rate=1450.0, active=True)
            )
            session.commit()

        app = FastAPI()
        self.esim_provider = _RecordingEsimProvider()

        def _get_db() -> Generator[Session, None, None]:
            session = self.session_factory()
            try:
                yield session
            finally:
                session.close()

        register_esim_access_routes(app, _get_db, lambda: self.esim_provider)
        self.engine = engine

    def tearDown(self) -> None:
        self.engine.dispose()
        if os.path.exists(self.db_path):
            os.remove(self.db_path)
        get_settings.cache_clear()

    # -- helpers ---------------------------------------------------------------

    def _expected_total(self) -> int:
        with self.session_factory() as session:
            quote = SupabaseStore(session).quote_esim_sale_prices(
                [
                    {
                        "packageCode": self.PACKAGE_CODE,
                        "countryCode": "US",
                        "providerPriceMinor": self.PROVIDER_PRICE_MINOR,
                    }
                ],
                currency_code="IQD",
            )
        return quote[self.PACKAGE_CODE]

    def _seed_checkout(
        self,
        *,
        payment_id: str,
        amount_minor: int,
        created_minutes_ago: int = 60,
        user_id: str | None = "",
        with_order_intent: bool = True,
    ) -> str:
        """Record a checkout exactly as the create endpoint does — same builder,
        same marker key — so these tests break if that shape ever drifts."""
        transaction_id = f"fib-{payment_id}"
        order_transaction_id = f"APP-{payment_id}"
        metadata: dict[str, Any] = {"packageCode": self.PACKAGE_CODE, "place": "United States"}
        if with_order_intent:
            metadata["orderIntent"] = {
                "transactionId": order_transaction_id,
                "packageCode": self.PACKAGE_CODE,
                "count": 1,
                "periodNum": 7,
                "providerPriceMinor": self.PROVIDER_PRICE_MINOR,
                "salePriceMinor": amount_minor,
                "countryCode": "US",
                "countryName": "United States",
                "packageName": "United States 5 GB · 7d",
                "currencyCode": "IQD",
                "providerCurrencyCode": "USD",
                "platformCode": "tulip-mobile-app",
                "platformName": "Tulip Mobile App",
            }
        owner = self.user_id if user_id == "" else user_id
        context = _build_checkout_context_payload(
            transaction_id=transaction_id,
            metadata=metadata,
            provider_payload_dict={"amount": amount_minor},
            provider_response=CreatePaymentResponse(paymentId=payment_id, readableCode="RC-1"),
            provider_response_dict={"paymentId": payment_id},
            amount_minor=amount_minor,
            currency_code="IQD",
            user_id=owner,
            admin_user_id=None,
            external_user_ref="+9647701230001",
        )
        with self.session_factory() as session:
            store = SupabaseStore(session)
            event = store.create_payment_provider_event(
                provider="fib",
                event_type="fib.checkout_created",
                provider_event_id=_checkout_event_id_by_payment(payment_id),
                raw_payload=context,
                processed=True,
            )
            event.created_at = utcnow() - timedelta(minutes=created_minutes_ago)
            session.commit()
        return order_transaction_id

    def _reconcile(self, provider: _ScriptedFibProvider, **kwargs: Any) -> dict[str, Any]:
        with self.session_factory() as session:
            return asyncio.run(
                reconcile_unrecorded_fib_checkouts(fib_provider=provider, db=session, **kwargs)
            )

    def _sweep(self, provider: _ScriptedFibProvider, **kwargs: Any) -> dict[str, Any]:
        with self.session_factory() as session:
            return asyncio.run(
                sweep_unprovisioned_fib_orders(
                    esim_provider=self.esim_provider,
                    fib_provider=provider,
                    db=session,
                    **kwargs,
                )
            )

    def _attempt(self, payment_id: str) -> PaymentAttempt | None:
        with self.session_factory() as session:
            return session.scalar(
                select(PaymentAttempt).where(PaymentAttempt.provider_payment_id == payment_id)
            )

    def _verdict(self, payment_id: str) -> str | None:
        with self.session_factory() as session:
            event = session.scalar(
                select(PaymentProviderEvent).where(
                    PaymentProviderEvent.provider_event_id
                    == _checkout_event_id_by_payment(payment_id)
                )
            )
            marker = (event.raw_payload or {}).get("reconcile") if event else None
            return marker.get("status") if isinstance(marker, dict) else None

    # -- the incident ----------------------------------------------------------

    def test_paid_checkout_never_recorded_becomes_a_paid_attempt(self) -> None:
        """The 2026-08-25 case: FIB took the money, nothing on our side saw it."""
        total = self._expected_total()
        self._seed_checkout(payment_id="pay-1", amount_minor=total)
        self.assertIsNone(self._attempt("pay-1"), "precondition: the charge is invisible to us")

        result = self._reconcile(_ScriptedFibProvider({"pay-1": ("PAID", total)}))

        self.assertEqual(result["scanned"], 1)
        self.assertEqual(len(result["recovered"]), 1)
        row = self._attempt("pay-1")
        self.assertIsNotNone(row)
        self.assertEqual(row.status, "paid")
        self.assertEqual(row.user_id, self.user_id, "must be bound to the buyer, not orphaned")
        self.assertEqual(row.amount_minor, total)
        self.assertEqual(row.currency_code, "IQD")
        self.assertIsNone(row.order_item_id, "reconciling records the charge, it does not deliver")

    def test_recorded_charge_keeps_fibs_own_paid_at(self) -> None:
        """Not cosmetic: the delivery grace window is measured against paid_at.
        Stamping "now" would make every recovered charge look brand new and sit
        out another window before reaching a customer already waiting."""
        total = self._expected_total()
        self._seed_checkout(payment_id="pay-1", amount_minor=total)

        self._reconcile(_ScriptedFibProvider({"pay-1": ("PAID", total)}, paid_minutes_ago=45))

        row = self._attempt("pay-1")
        paid_at = row.paid_at
        reference = paid_at if paid_at.tzinfo is not None else paid_at.replace(tzinfo=APP_TIMEZONE)
        age_minutes = (utcnow() - reference).total_seconds() / 60
        self.assertGreater(age_minutes, 40, "paid_at must be when FIB says the customer paid")

    def test_reconcile_then_sweep_delivers_the_esim(self) -> None:
        """End to end: the charge the webhook lost still reaches the customer."""
        total = self._expected_total()
        order_txn = self._seed_checkout(payment_id="pay-1", amount_minor=total)
        provider = _ScriptedFibProvider({"pay-1": ("PAID", total)})

        result = self._sweep(provider)

        self.assertEqual(result["reconciled"]["scanned"], 1)
        self.assertEqual(len(result["reconciled"]["recovered"]), 1)
        self.assertEqual(len(result["finalized"]), 1)
        self.assertEqual(self.esim_provider.order_calls, 1)
        self.assertEqual(
            self.esim_provider.transaction_ids,
            [order_txn],
            "must replay the app's own order id so a late client cannot double-order",
        )
        row = self._attempt("pay-1")
        self.assertIsNotNone(row.order_item_id, "the payment ends up bound to what it bought")

    def test_recovered_charge_still_respects_the_delivery_grace_window(self) -> None:
        """Recovery records the charge immediately but must not deliver a charge
        the customer's own app may still be finishing — the grace window is
        measured against FIB's paidAt, so a fresh charge waits a cycle."""
        total = self._expected_total()
        self._seed_checkout(payment_id="pay-1", amount_minor=total)
        provider = _ScriptedFibProvider({"pay-1": ("PAID", total)}, paid_minutes_ago=0)

        result = self._sweep(provider)

        self.assertEqual(len(result["reconciled"]["recovered"]), 1, "the charge is recorded now")
        self.assertEqual(result["finalized"], [], "but delivery waits out the grace window")
        self.assertEqual(self.esim_provider.order_calls, 0)

    def test_second_sweep_is_a_no_op(self) -> None:
        total = self._expected_total()
        self._seed_checkout(payment_id="pay-1", amount_minor=total)
        provider = _ScriptedFibProvider({"pay-1": ("PAID", total)})

        self._sweep(provider)
        self.esim_provider.order_calls = 0
        second = self._sweep(provider)

        self.assertEqual(self.esim_provider.order_calls, 0, "never provision the same charge twice")
        self.assertEqual(second["reconciled"]["recovered"], [])

    # -- never invent a payment ------------------------------------------------

    def test_unpaid_outcomes_never_create_a_payment(self) -> None:
        """An expired checkout is the common case — 21 of our first 23."""
        for label, status_value in (
            ("expired", "DECLINED"),
            ("cancelled", "CANCELLED"),
            ("failed", "FAILED"),
            ("still waiting", "UNPAID"),
        ):
            with self.subTest(label):
                payment_id = f"pay-{label.replace(' ', '-')}"
                self._seed_checkout(payment_id=payment_id, amount_minor=5000)
                result = self._reconcile(
                    _ScriptedFibProvider({payment_id: (status_value, 5000)})
                )
                self.assertEqual(result["recovered"], [])
                self.assertIsNone(self._attempt(payment_id))

    def test_paid_but_unowned_checkout_is_never_attributed(self) -> None:
        """No owner means nobody to deliver to. Inventing one would hand a
        stranger's eSIM to whoever the guess landed on."""
        self._seed_checkout(payment_id="pay-1", amount_minor=5000, user_id=None)

        result = self._reconcile(_ScriptedFibProvider({"pay-1": ("PAID", 5000)}))

        self.assertEqual(result["recovered"], [])
        self.assertIsNone(self._attempt("pay-1"))
        self.assertIsNone(
            self._verdict("pay-1"), "stays eligible — an owner may still be resolvable"
        )

    def test_already_recorded_checkout_is_not_re_asked(self) -> None:
        """The webhook or a client poll got there first."""
        total = self._expected_total()
        self._seed_checkout(payment_id="pay-1", amount_minor=total)
        self._reconcile(_ScriptedFibProvider({"pay-1": ("PAID", total)}))

        provider = _ScriptedFibProvider({"pay-1": ("PAID", total)})
        result = self._reconcile(provider)

        self.assertEqual(result["scanned"], 0)
        self.assertEqual(provider.calls, [], "no FIB call for a charge we already hold")

    # -- bounds ----------------------------------------------------------------

    def test_live_checkout_inside_the_grace_window_is_left_alone(self) -> None:
        self._seed_checkout(payment_id="pay-1", amount_minor=5000, created_minutes_ago=1)

        provider = _ScriptedFibProvider({"pay-1": ("PAID", 5000)})
        result = self._reconcile(provider, grace_seconds=300)

        self.assertEqual(result["scanned"], 0)
        self.assertEqual(provider.calls, [], "an app finishing its own checkout is never raced")

    def test_checkout_older_than_the_window_is_left_to_ops(self) -> None:
        self._seed_checkout(payment_id="pay-1", amount_minor=5000, created_minutes_ago=60 * 24 * 90)

        provider = _ScriptedFibProvider({"pay-1": ("PAID", 5000)})
        result = self._reconcile(provider)

        self.assertEqual(result["scanned"], 0)
        self.assertEqual(provider.calls, [])

    # -- ask once --------------------------------------------------------------

    def test_terminal_outcomes_are_remembered_and_not_re_asked(self) -> None:
        for label, status_value, verdict in (
            ("declined", "DECLINED", "declined"),
            ("cancelled", "CANCELLED", "declined"),
        ):
            with self.subTest(label):
                payment_id = f"pay-{label}"
                self._seed_checkout(payment_id=payment_id, amount_minor=5000)
                self._reconcile(_ScriptedFibProvider({payment_id: (status_value, 5000)}))
                self.assertEqual(self._verdict(payment_id), verdict)

                provider = _ScriptedFibProvider({payment_id: (status_value, 5000)})
                result = self._reconcile(provider)
                self.assertEqual(result["scanned"], 0)
                self.assertEqual(provider.calls, [])

    def test_payment_fib_no_longer_knows_is_remembered_and_not_re_asked(self) -> None:
        """FIB 404s payments past its retention. Without a marker the sweep would
        re-ask about every long-dead checkout forever."""
        self._seed_checkout(payment_id="pay-gone", amount_minor=5000)

        result = self._reconcile(_ScriptedFibProvider({}))

        self.assertEqual(result["recovered"], [])
        self.assertEqual(result["failed"], [], "a 404 is an answer, not a failure")
        self.assertEqual(self._verdict("pay-gone"), "not_found")

        provider = _ScriptedFibProvider({})
        self.assertEqual(self._reconcile(provider)["scanned"], 0)
        self.assertEqual(provider.calls, [])

    def test_a_checkout_still_waiting_stays_eligible(self) -> None:
        self._seed_checkout(payment_id="pay-1", amount_minor=5000)
        self._reconcile(_ScriptedFibProvider({"pay-1": ("UNPAID", 5000)}))
        self.assertIsNone(self._verdict("pay-1"))

        # ...and is recovered once the customer actually pays.
        result = self._reconcile(_ScriptedFibProvider({"pay-1": ("PAID", 5000)}))
        self.assertEqual(len(result["recovered"]), 1)

    # -- resilience ------------------------------------------------------------

    def test_finished_checkouts_do_not_use_up_the_limit(self) -> None:
        self._seed_checkout(payment_id="pay-old", amount_minor=5000, created_minutes_ago=90)
        self._reconcile(_ScriptedFibProvider({"pay-old": ("DECLINED", 5000)}))
        self._seed_checkout(payment_id="pay-new", amount_minor=5000, created_minutes_ago=60)

        result = self._reconcile(_ScriptedFibProvider({"pay-new": ("PAID", 5000)}), limit=1)
        self.assertEqual(len(result["recovered"]), 1)

    def test_one_unreachable_payment_does_not_abort_the_pass(self) -> None:
        total = self._expected_total()
        self._seed_checkout(payment_id="pay-broken", amount_minor=total, created_minutes_ago=90)
        self._seed_checkout(payment_id="pay-good", amount_minor=total, created_minutes_ago=60)

        result = self._reconcile(
            _ScriptedFibProvider(
                {
                    "pay-broken": FIBPaymentAPIError(status_code=502, error_code="UPSTREAM"),
                    "pay-good": ("PAID", total),
                }
            )
        )

        self.assertEqual(len(result["failed"]), 1)
        self.assertEqual(len(result["recovered"]), 1)
        self.assertIsNotNone(self._attempt("pay-good"))
        self.assertIsNone(
            self._verdict("pay-broken"), "an outage is not a verdict — retry next run"
        )

    def test_reconcile_failure_never_blocks_delivery(self) -> None:
        """The sweep's own job must survive a reconciler that cannot run."""

        class _Exploding:
            async def get_payment_status(self, payment_id: str):
                raise RuntimeError("FIB unreachable")

        self._seed_checkout(payment_id="pay-1", amount_minor=5000)
        result = self._sweep(_Exploding())

        self.assertEqual(result["finalized"], [])
        self.assertIn("reconciled", result)


if __name__ == "__main__":
    unittest.main()
