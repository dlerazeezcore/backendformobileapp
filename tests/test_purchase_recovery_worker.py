"""The in-process purchase-recovery worker.

Recovery used to be driven only by a GitHub Action. That cannot be the primary
trigger: measured over 41.6 hours against a ``*/15`` schedule, GitHub ran the job
40 times where the expression asks for 166 — median gap 52 minutes, worst 304. A
customer charged for an eSIM they never received should not wait on that. This
process is already up 24/7, so it runs the same sweep on time; the Action stays
as a backstop.

These tests pin the worker's contract:

  * it runs on its interval and delivers, without any external trigger;
  * it is on by default — a deployment that configures nothing is still covered;
  * a slow pass never stacks on itself, and a failing pass never kills the loop;
  * it starts only when it can actually work, and shuts down cleanly.
"""
from __future__ import annotations

import asyncio
import os
import tempfile
import unittest
import uuid
from datetime import timedelta
from typing import Generator

from fastapi import FastAPI
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker

from config import get_settings
from esim_access_api import (
    register_esim_access_routes,
    stop_periodic_purchase_recovery_worker,
)
from fib_payment_api import (
    CreatePaymentResponse,
    PaymentAmount,
    PaymentStatusResponse,
    _build_checkout_context_payload,
    _checkout_event_id_by_payment,
)
from supabase_store import (
    AppUser,
    Base,
    ExchangeRate,
    PaymentAttempt,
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


class _PaidFibProvider:
    def __init__(self, amount: int = 0) -> None:
        self.amount = amount
        self.calls: list[str] = []

    async def get_payment_status(self, payment_id: str) -> PaymentStatusResponse:
        self.calls.append(payment_id)
        return PaymentStatusResponse(
            paymentId=payment_id,
            status="PAID",
            paidAt=(utcnow() - timedelta(minutes=45)).isoformat(),
            amount=PaymentAmount(amount=self.amount, currency="IQD"),
        )


class PurchaseRecoveryWorkerTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        temp_db = tempfile.NamedTemporaryFile(prefix="recovery_worker_", suffix=".db", delete=False)
        temp_db.close()
        self.db_path = temp_db.name
        os.environ["AUTH_SECRET_KEY"] = "test-auth-secret"
        os.environ["ESIM_ACCESS_ACCESS_CODE"] = "test-code"
        os.environ["ESIM_ACCESS_SECRET_KEY"] = "test-secret"
        for key in (
            "PURCHASE_RECOVERY_ENABLED",
            "PURCHASE_RECOVERY_INTERVAL_SECONDS",
            "PURCHASE_RECOVERY_INITIAL_DELAY_SECONDS",
        ):
            os.environ.pop(key, None)
        get_settings.cache_clear()

        self.engine = create_engine(
            normalize_database_url(f"sqlite:///{self.db_path}"),
            connect_args={"check_same_thread": False},
            future=True,
        )
        Base.metadata.create_all(self.engine)
        self.session_factory = sessionmaker(
            bind=self.engine, autoflush=False, autocommit=False, future=True
        )
        self.user_id = str(uuid.uuid4())
        with self.session_factory() as session:
            session.add(
                AppUser(id=self.user_id, phone="+9647701230001", name="Buyer", status="active")
            )
            session.add(
                ExchangeRate(base_currency="USD", quote_currency="IQD", rate=1450.0, active=True)
            )
            session.commit()
        self.amount = self._expected_total()

    def tearDown(self) -> None:
        self.engine.dispose()
        if os.path.exists(self.db_path):
            os.remove(self.db_path)
        for key in (
            "PURCHASE_RECOVERY_ENABLED",
            "PURCHASE_RECOVERY_INTERVAL_SECONDS",
            "PURCHASE_RECOVERY_INITIAL_DELAY_SECONDS",
        ):
            os.environ.pop(key, None)
        get_settings.cache_clear()

    # -- helpers ---------------------------------------------------------------

    def _build_app(self, *, with_fib: bool = True) -> FastAPI:
        """Register routes the way app.py does, then stand in for the runtime
        state its lifespan would have populated."""
        app = FastAPI()

        def _get_db() -> Generator[Session, None, None]:
            session = self.session_factory()
            try:
                yield session
            finally:
                session.close()

        self.esim_provider = _RecordingEsimProvider()
        register_esim_access_routes(app, _get_db, lambda: self.esim_provider)
        app.state.db_session_factory = self.session_factory
        app.state.esim_access_api = self.esim_provider
        app.state.fib_payment_api = _PaidFibProvider(self.amount) if with_fib else None
        return app

    def _expected_total(self) -> int:
        with self.session_factory() as session:
            quote = SupabaseStore(session).quote_esim_sale_prices(
                [{"packageCode": "PKG-W-1", "countryCode": "US", "providerPriceMinor": 100000}],
                currency_code="IQD",
            )
        return quote["PKG-W-1"]

    def _seed_paid_checkout(self, *, payment_id: str) -> str:
        """One FIB checkout the app never turned into an order — the exact shape
        the 2026-08-25 incident left behind."""
        order_txn = f"APP-{payment_id}"
        context = _build_checkout_context_payload(
            transaction_id=f"fib-{payment_id}",
            metadata={
                "packageCode": "PKG-W-1",
                "orderIntent": {
                    "transactionId": order_txn,
                    "packageCode": "PKG-W-1",
                    "count": 1,
                    "periodNum": 7,
                    "providerPriceMinor": 100000,
                    "salePriceMinor": self.amount,
                    "countryCode": "US",
                    "countryName": "United States",
                    "packageName": "United States 5 GB · 7d",
                    "currencyCode": "IQD",
                    "providerCurrencyCode": "USD",
                    "platformCode": "tulip-mobile-app",
                    "platformName": "Tulip Mobile App",
                },
            },
            provider_payload_dict={"amount": self.amount},
            provider_response=CreatePaymentResponse(paymentId=payment_id, readableCode="RC-1"),
            provider_response_dict={"paymentId": payment_id},
            amount_minor=self.amount,
            currency_code="IQD",
            user_id=self.user_id,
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
            event.created_at = utcnow() - timedelta(hours=1)
            session.commit()
        return order_txn

    async def _start(self, app: FastAPI) -> None:
        await app.state.start_purchase_recovery_worker()

    def _payment_is_bound(self) -> bool:
        with self.session_factory() as session:
            row = session.scalar(select(PaymentAttempt))
        return row is not None and row.order_item_id is not None

    async def _wait_for(self, condition, *, timeout: float = 5.0) -> None:
        deadline = asyncio.get_running_loop().time() + timeout
        while asyncio.get_running_loop().time() < deadline:
            if condition():
                return
            await asyncio.sleep(0.01)
        raise AssertionError("condition not met before timeout")

    # -- the contract ----------------------------------------------------------

    async def test_worker_is_on_by_default(self) -> None:
        """Unlike the usage sync, this one defaults ON. A deployment that sets no
        env var is still protected — the failure mode is a customer charged with
        nothing delivered."""
        app = self._build_app()
        await self._start(app)
        try:
            task = app.state.purchase_recovery_task
            self.assertIsNotNone(task)
            self.assertFalse(task.done())
        finally:
            await stop_periodic_purchase_recovery_worker(app)

    async def test_worker_can_be_switched_off(self) -> None:
        os.environ["PURCHASE_RECOVERY_ENABLED"] = "false"
        app = self._build_app()
        await self._start(app)
        self.assertIsNone(getattr(app.state, "purchase_recovery_task", None))

    async def test_worker_delivers_with_no_external_trigger_at_all(self) -> None:
        """The whole point. No GitHub Action, no cron token, no inbound request —
        the process wakes itself up and the charged customer gets their eSIM."""
        os.environ["PURCHASE_RECOVERY_INITIAL_DELAY_SECONDS"] = "0"
        app = self._build_app()
        order_txn = self._seed_paid_checkout(payment_id="pay-worker-1")

        await self._start(app)
        try:
            # Wait for the END state, not the provider call: binding the payment
            # to the order happens after order_profiles returns, so waiting on
            # the call alone races the finalizer's own commit.
            await self._wait_for(self._payment_is_bound)
        finally:
            await stop_periodic_purchase_recovery_worker(app)

        self.assertEqual(self.esim_provider.order_calls, 1)
        self.assertEqual(
            self.esim_provider.transaction_ids,
            [order_txn],
            "must replay the app's own order id, so a late client cannot double-order",
        )
        with self.session_factory() as session:
            row = session.scalar(select(PaymentAttempt))
        self.assertIsNotNone(row, "the charge is now recorded")
        self.assertEqual(row.status, "paid")
        self.assertIsNotNone(row.order_item_id, "and bound to what it bought")

    async def test_worker_does_not_start_without_fib(self) -> None:
        """Nothing to recover against — starting a loop that can only no-op would
        just be noise in the logs."""
        app = self._build_app(with_fib=False)
        await self._start(app)
        self.assertIsNone(getattr(app.state, "purchase_recovery_task", None))

    async def test_starting_twice_does_not_stack_loops(self) -> None:
        app = self._build_app()
        await self._start(app)
        try:
            first = app.state.purchase_recovery_task
            await self._start(app)
            self.assertIs(app.state.purchase_recovery_task, first, "one loop, not two")
        finally:
            await stop_periodic_purchase_recovery_worker(app)

    async def test_shutdown_cancels_the_loop(self) -> None:
        app = self._build_app()
        await self._start(app)
        task = app.state.purchase_recovery_task

        await stop_periodic_purchase_recovery_worker(app)

        self.assertTrue(task.cancelled() or task.done())
        self.assertIsNone(app.state.purchase_recovery_task)

    async def test_shutdown_is_safe_when_never_started(self) -> None:
        app = self._build_app()
        await stop_periodic_purchase_recovery_worker(app)  # must not raise

    async def test_a_failing_pass_never_kills_the_loop(self) -> None:
        """A background worker that dies on one bad pass silently stops
        protecting every customer after it. Break the session factory AFTER the
        loop is running, so the failure happens inside a pass rather than in the
        start guard."""
        os.environ["PURCHASE_RECOVERY_INITIAL_DELAY_SECONDS"] = "0"
        app = self._build_app()
        await self._start(app)
        try:
            def _explode():
                raise RuntimeError("database is gone")

            app.state.db_session_factory = _explode
            for _ in range(50):
                await asyncio.sleep(0)
            self.assertFalse(
                app.state.purchase_recovery_task.done(),
                "the loop must survive a failing pass",
            )
        finally:
            await stop_periodic_purchase_recovery_worker(app)


if __name__ == "__main__":
    unittest.main()
