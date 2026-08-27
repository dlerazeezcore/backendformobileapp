from __future__ import annotations

import asyncio
import json
import logging
import uuid
from datetime import timedelta
from time import time
from typing import Any, Callable

import httpx
from fastapi import Depends, FastAPI, Request, status
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from auth import get_token_claims, require_active_subject
from supabase_store import (
    AdminUser,
    AppUser,
    PaymentAttempt,
    PaymentProviderEvent,
    SupabaseStore,
    parse_provider_datetime,
    utcnow,
)


logger = logging.getLogger(__name__)


class FIBPaymentError(Exception):
    pass


class FIBPaymentHTTPError(FIBPaymentError):
    def __init__(self, message: str, *, status_code: int | None = None, payload: dict[str, Any] | None = None) -> None:
        self.status_code = status_code
        self.payload = payload
        super().__init__(message)


class FIBPaymentAPIError(FIBPaymentError):
    def __init__(
        self,
        *,
        status_code: int,
        error_code: str | None = None,
        error_message: str | None = None,
        payload: dict[str, Any] | None = None,
    ) -> None:
        self.status_code = status_code
        self.error_code = error_code
        self.error_message = error_message
        self.payload = payload
        message = f"FIB API error {status_code}"
        if error_message:
            message = f"{message}: {error_message}"
        super().__init__(message)


class Model(BaseModel):
    model_config = ConfigDict(extra="allow", populate_by_name=True)


class MonetaryValue(Model):
    amount: str | int | float
    currency: str = "IQD"


class TokenResponse(Model):
    access_token: str = Field(alias="access_token")
    expires_in: int = Field(alias="expires_in")
    refresh_expires_in: int | None = Field(default=None, alias="refresh_expires_in")
    token_type: str = Field(alias="token_type")
    scope: str | None = None


class CreatePaymentRequest(Model):
    monetary_value: MonetaryValue = Field(alias="monetaryValue")
    description: str | None = Field(default=None, max_length=50)
    redirect_uri: str | None = Field(default=None, alias="redirectUri")
    expires_in: str | None = Field(default=None, alias="expiresIn")
    category: str | None = None
    refundable_for: str | None = Field(default=None, alias="refundableFor")


class CreatePaymentResponse(Model):
    payment_id: str = Field(alias="paymentId")
    readable_code: str | None = Field(default=None, alias="readableCode")
    qr_code: str | None = Field(default=None, alias="qrCode")
    valid_until: str | None = Field(default=None, alias="validUntil")
    personal_app_link: str | None = Field(default=None, alias="personalAppLink")
    business_app_link: str | None = Field(default=None, alias="businessAppLink")
    corporate_app_link: str | None = Field(default=None, alias="corporateAppLink")


class PaymentAmount(Model):
    amount: int | float | str | None = None
    currency: str | None = None


class PaymentPayer(Model):
    name: str | None = None
    iban: str | None = None


class PaymentStatusResponse(Model):
    payment_id: str = Field(alias="paymentId")
    status: str
    valid_until: str | None = Field(default=None, alias="validUntil")
    paid_at: str | None = Field(default=None, alias="paidAt")
    amount: PaymentAmount | None = None
    declining_reason: str | None = Field(default=None, alias="decliningReason")
    declined_at: str | None = Field(default=None, alias="declinedAt")
    paid_by: PaymentPayer | None = Field(default=None, alias="paidBy")


class FIBCheckoutRequest(Model):
    amount: str | int | float
    currency: str = "IQD"
    description: str | None = None
    return_url: str | None = Field(default=None, alias="returnUrl")
    success_url: str | None = Field(default=None, alias="successUrl")
    cancel_url: str | None = Field(default=None, alias="cancelUrl")
    metadata: dict[str, Any] = Field(default_factory=dict)


class FIBConfirmRequest(Model):
    payment_id: str | None = Field(default=None, alias="paymentId")
    transaction_id: str | None = Field(default=None, alias="transactionId")


class AsyncRateLimiter:
    def __init__(self, per_second: float) -> None:
        self.per_second = per_second
        self.lock = asyncio.Lock()
        self.next_allowed = 0.0

    async def acquire(self) -> None:
        if self.per_second <= 0:
            return
        interval = 1.0 / self.per_second
        loop = asyncio.get_running_loop()
        async with self.lock:
            now = loop.time()
            wait_for = self.next_allowed - now
            if wait_for > 0:
                await asyncio.sleep(wait_for)
                now = loop.time()
            self.next_allowed = max(self.next_allowed, now) + interval


class FIBPaymentAPI:
    def __init__(
        self,
        *,
        client_id: str,
        client_secret: str,
        base_url: str = "https://fib.prod.fib.iq",
        timeout: float = 30.0,
        rate_limit_per_second: float = 8.0,
        default_redirect_uri: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        # Strip the credentials. A stray space around either value is invisible
        # in a dashboard env-var field but fatal: FIB's Keycloak compares the
        # raw string and answers `invalid_client`, so EVERY token call fails and
        # with it checkout create, status polling and recovery — the whole FIB
        # payment path goes dark while the deployment looks healthy. Production
        # shipped with a leading space on FIB_PAYMENT_CLIENT_ID for months
        # (2026-08 incident); this makes the class immune to the next one.
        self.client_id = (client_id or "").strip()
        self.client_secret = (client_secret or "").strip()
        self.default_redirect_uri = default_redirect_uri
        self.rate_limiter = AsyncRateLimiter(rate_limit_per_second)
        self.client = httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            timeout=timeout,
            transport=transport,
            headers={"Accept": "application/json"},
        )
        self._token_lock = asyncio.Lock()
        self._access_token: str | None = None
        self._access_token_expires_at_epoch: float = 0.0

    async def close(self) -> None:
        await self.client.aclose()

    async def get_access_token(self, *, force_refresh: bool = False) -> TokenResponse:
        now = time()
        if (
            not force_refresh
            and self._access_token is not None
            and now < self._access_token_expires_at_epoch - 10
        ):
            return TokenResponse(
                access_token=self._access_token,
                expires_in=max(1, int(self._access_token_expires_at_epoch - now)),
                token_type="Bearer",
            )
        async with self._token_lock:
            now = time()
            if (
                not force_refresh
                and self._access_token is not None
                and now < self._access_token_expires_at_epoch - 10
            ):
                return TokenResponse(
                    access_token=self._access_token,
                    expires_in=max(1, int(self._access_token_expires_at_epoch - now)),
                    token_type="Bearer",
                )
            payload = {
                "grant_type": "client_credentials",
                "client_id": self.client_id,
                "client_secret": self.client_secret,
            }
            await self.rate_limiter.acquire()
            try:
                response = await self.client.post(
                    "/auth/realms/fib-online-shop/protocol/openid-connect/token",
                    data=payload,
                    headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
                )
            except httpx.HTTPError as exc:
                raise FIBPaymentHTTPError(str(exc)) from exc
            parsed_payload = _safe_json(response)
            if response.status_code >= 400:
                raise FIBPaymentAPIError(
                    status_code=response.status_code,
                    error_code=_extract_error_code(parsed_payload),
                    error_message=_extract_error_message(parsed_payload, response.text),
                    payload=parsed_payload,
                )
            try:
                token_response = TokenResponse.model_validate(parsed_payload)
            except Exception as exc:
                raise FIBPaymentHTTPError(
                    f"Invalid FIB auth response: {response.text}",
                    status_code=response.status_code,
                    payload=parsed_payload,
                ) from exc
            self._access_token = token_response.access_token
            self._access_token_expires_at_epoch = time() + max(1, token_response.expires_in)
            return token_response

    async def create_payment(self, payload: CreatePaymentRequest) -> CreatePaymentResponse:
        request_payload = payload.model_dump(by_alias=True, exclude_none=True)
        if request_payload.get("redirectUri") is None and self.default_redirect_uri:
            request_payload["redirectUri"] = self.default_redirect_uri
        return await self._request_json(
            method="POST",
            path="/protected/v1/payments",
            expected_statuses={201},
            response_model=CreatePaymentResponse,
            json_payload=request_payload,
        )

    async def get_payment_status(self, payment_id: str) -> PaymentStatusResponse:
        return await self._request_json(
            method="GET",
            path=f"/protected/v1/payments/{payment_id}/status",
            expected_statuses={200},
            response_model=PaymentStatusResponse,
        )

    async def cancel_payment(self, payment_id: str) -> None:
        await self._request_json(
            method="POST",
            path=f"/protected/v1/payments/{payment_id}/cancel",
            expected_statuses={204},
            response_model=None,
        )

    async def refund_payment(self, payment_id: str) -> None:
        await self._request_json(
            method="POST",
            path=f"/protected/v1/payments/{payment_id}/refund",
            expected_statuses={202, 204},
            response_model=None,
        )

    async def _request_json(
        self,
        *,
        method: str,
        path: str,
        expected_statuses: set[int],
        response_model: type[Model] | None,
        json_payload: dict[str, Any] | None = None,
    ) -> Any:
        token_response = await self.get_access_token()
        headers = {"Authorization": f"Bearer {token_response.access_token}", "Accept": "application/json"}
        retry_on_unauthorized = True
        while True:
            await self.rate_limiter.acquire()
            try:
                response = await self.client.request(method, path, json=json_payload, headers=headers)
            except httpx.HTTPError as exc:
                raise FIBPaymentHTTPError(str(exc)) from exc
            if response.status_code == 401 and retry_on_unauthorized:
                retry_on_unauthorized = False
                refreshed_token = await self.get_access_token(force_refresh=True)
                headers["Authorization"] = f"Bearer {refreshed_token.access_token}"
                continue
            parsed_payload = _safe_json(response)
            if response.status_code not in expected_statuses:
                raise FIBPaymentAPIError(
                    status_code=response.status_code,
                    error_code=_extract_error_code(parsed_payload),
                    error_message=_extract_error_message(parsed_payload, response.text),
                    payload=parsed_payload,
                )
            if response_model is None:
                return None
            try:
                return response_model.model_validate(parsed_payload)
            except Exception as exc:
                raise FIBPaymentHTTPError(
                    f"Invalid FIB response: {response.text}",
                    status_code=response.status_code,
                    payload=parsed_payload,
                ) from exc


def _safe_json(response: httpx.Response) -> dict[str, Any]:
    try:
        raw = response.json()
        if isinstance(raw, dict):
            return raw
        return {"raw": raw}
    except Exception:
        return {"raw": response.text}


def _extract_error_code(payload: dict[str, Any]) -> str | None:
    for key in ("errorCode", "error_code", "code", "error"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _extract_error_message(payload: dict[str, Any], fallback: str) -> str:
    for key in ("errorMessage", "error_description", "message", "error"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    raw_value = payload.get("raw")
    if isinstance(raw_value, str) and raw_value.strip():
        return raw_value.strip()
    if fallback.strip():
        return fallback.strip()
    return "FIB request failed"


def _normalize_payment_status(raw_status: str | None) -> str:
    value = (raw_status or "").strip().upper()
    if value == "REFUNDED":
        # Track refunds as a distinct terminal state (the store models the paid -> refunded
        # transition). REFUND_REQUESTED intentionally falls through to "pending" below so an
        # already-paid attempt keeps its "paid" status until the final REFUNDED arrives — the DB
        # only permits paid/refunded as persisted terminal payment states.
        return "refunded"
    if value in {"PAID", "SUCCESS", "COMPLETED", "SETTLED"}:
        return "paid"
    if value in {"FAILED", "DECLINED", "REJECTED", "ERROR"}:
        return "failed"
    if value in {"CANCELLED", "CANCELED", "VOIDED"}:
        return "canceled"
    if value in {"EXPIRED", "TIMEOUT", "TIMED_OUT"}:
        return "expired"
    return "pending"


def _coerce_amount_minor(value: str | int | float) -> int:
    if isinstance(value, bool):
        raise ValueError("amount must be numeric")
    if isinstance(value, int):
        amount = value
    elif isinstance(value, float):
        amount = int(round(value))
    elif isinstance(value, str):
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("amount must be provided")
        try:
            amount = int(cleaned)
        except ValueError:
            amount = int(round(float(cleaned)))
    else:
        raise ValueError("amount must be numeric")
    if amount <= 0:
        raise ValueError("amount must be greater than zero")
    return amount


def _clean_none(value: Any) -> Any:
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for key, nested in value.items():
            cleaned = _clean_none(nested)
            if cleaned is None:
                continue
            result[key] = cleaned
        return result
    if isinstance(value, list):
        return [_clean_none(item) for item in value]
    return value


def _extract_transaction_id(metadata: dict[str, Any]) -> str:
    for key in ("transactionId", "transaction_id", "idempotencyKey", "idempotency_key"):
        raw = metadata.get(key)
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    return f"fib-{uuid.uuid4().hex}"


def _extract_provider_payment_id(payload: dict[str, Any]) -> str | None:
    candidates: list[Any] = [
        payload.get("paymentId"),
        payload.get("payment_id"),
        payload.get("id"),
    ]
    nested = payload.get("status")
    if isinstance(nested, dict):
        candidates.extend([nested.get("paymentId"), nested.get("payment_id"), nested.get("id")])
    for raw in candidates:
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    return None


def _extract_provider_status(payload: dict[str, Any]) -> str | None:
    raw_status = payload.get("status")
    if isinstance(raw_status, str) and raw_status.strip():
        return raw_status.strip()
    if isinstance(raw_status, dict):
        nested = raw_status.get("status")
        if isinstance(nested, str) and nested.strip():
            return nested.strip()
    for key in ("paymentStatus", "state"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _extract_provider_event_id(payload: dict[str, Any]) -> str | None:
    for key in ("eventId", "event_id", "notificationId", "webhookId", "id"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _extract_explicit_event_id(payload: dict[str, Any]) -> str | None:
    # Only dedicated event-id fields count as a globally-unique webhook id. Unlike
    # _extract_provider_event_id this does NOT fall back to "id" (FIB's status callback carries the
    # paymentId in "id"), so distinct status changes for the same payment are not collapsed.
    for key in ("eventId", "event_id", "notificationId", "webhookId"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _extract_paid_at(payload: dict[str, Any]) -> str | None:
    raw_status = payload.get("status")
    if isinstance(raw_status, dict):
        paid_at = raw_status.get("paidAt") or raw_status.get("paid_at")
        if isinstance(paid_at, str) and paid_at.strip():
            return paid_at.strip()
    paid_at = payload.get("paidAt") or payload.get("paid_at")
    if isinstance(paid_at, str) and paid_at.strip():
        return paid_at.strip()
    return None


def _payment_link_from_create(result: CreatePaymentResponse) -> str | None:
    return result.personal_app_link or result.business_app_link or result.corporate_app_link


PERSISTED_PAYMENT_STATUSES = {"paid", "refunded"}


def _checkout_event_id_by_transaction(transaction_id: str) -> str:
    return f"checkout_tx:{transaction_id}"


def _checkout_event_id_by_payment(payment_id: str) -> str:
    return f"checkout_payment:{payment_id}"


def _as_int(value: Any, *, default: int = 0) -> int:
    if isinstance(value, bool) or value is None:
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        cleaned = value.strip()
        if not cleaned:
            return default
        try:
            return int(cleaned)
        except ValueError:
            try:
                return int(float(cleaned))
            except ValueError:
                return default
    return default


def _to_checkout_response_from_context(context: dict[str, Any]) -> dict[str, Any]:
    provider_payment_id = _metadata_string(context, ("providerPaymentId", "paymentId"))
    transaction_id = _metadata_string(context, ("transactionId", "transaction_id")) or f"fib-{uuid.uuid4().hex}"
    raw_provider_status = _metadata_string(context, ("providerStatus",)) or "UNPAID"
    normalized_status = _metadata_string(context, ("normalizedStatus",)) or _normalize_payment_status(raw_provider_status)
    response = {
        "paymentAttemptId": _metadata_string(context, ("paymentAttemptId", "payment_attempt_id")),
        "paymentId": provider_payment_id or transaction_id,
        "providerPaymentId": provider_payment_id,
        "transactionId": transaction_id,
        "paymentMethod": "fib",
        "provider": "fib",
        "userId": _metadata_string(context, ("userId", "user_id")),
        "adminUserId": _metadata_string(context, ("adminUserId", "admin_user_id")),
        "externalUserRef": _metadata_string(context, ("externalUserRef", "external_user_ref")),
        "status": normalized_status,
        "amountMinor": _as_int(context.get("amountMinor"), default=0),
        "currencyCode": (_metadata_string(context, ("currencyCode", "currency_code")) or "IQD").upper(),
        "customerOrderId": _metadata_int(context, ("customerOrderId", "customer_order_id")),
        "orderItemId": _metadata_int(context, ("orderItemId", "order_item_id")),
        "paymentLink": _metadata_string(context, ("paymentLink",)),
        "qrCodeUrl": _metadata_string(context, ("qrCodeUrl",)),
        "expiresAt": _metadata_string(context, ("expiresAt",)),
        "providerInfo": {
            "name": "fib",
            "paymentId": provider_payment_id,
            "reference": _metadata_string(context, ("providerReference", "readableCode")),
            "status": raw_provider_status,
            "refs": {
                "providerPaymentId": provider_payment_id,
                "readableCode": _metadata_string(context, ("providerReference", "readableCode")),
            },
        },
    }
    return _clean_none(response)


def _resolve_checkout_context(
    *,
    store: SupabaseStore,
    transaction_id: str | None = None,
    provider_payment_id: str | None = None,
) -> dict[str, Any] | None:
    event = None
    if transaction_id:
        event = store.get_payment_provider_event(provider="fib", provider_event_id=_checkout_event_id_by_transaction(transaction_id))
    if event is None and provider_payment_id:
        event = store.get_payment_provider_event(provider="fib", provider_event_id=_checkout_event_id_by_payment(provider_payment_id))
    if event is None:
        return None
    payload = event.raw_payload if isinstance(event.raw_payload, dict) else None
    return payload


def _build_checkout_context_payload(
    *,
    transaction_id: str,
    metadata: dict[str, Any],
    provider_payload_dict: dict[str, Any],
    provider_response: CreatePaymentResponse,
    provider_response_dict: dict[str, Any],
    amount_minor: int,
    currency_code: str,
    user_id: str | None,
    admin_user_id: str | None,
    external_user_ref: str | None,
) -> dict[str, Any]:
    return {
        "paymentAttemptId": str(uuid.uuid5(uuid.NAMESPACE_URL, f"fib:{transaction_id}")),
        "transactionId": transaction_id,
        "providerPaymentId": provider_response.payment_id,
        "providerReference": provider_response.readable_code,
        "paymentMethod": "fib",
        "provider": "fib",
        "providerStatus": "UNPAID",
        "normalizedStatus": "pending",
        "amountMinor": amount_minor,
        "currencyCode": currency_code,
        "paymentLink": _payment_link_from_create(provider_response),
        "qrCodeUrl": provider_response.qr_code,
        "expiresAt": provider_response.valid_until,
        "serviceType": _metadata_string(metadata, ("serviceType", "service_type")) or "esim",
        "customerOrderId": _metadata_int(metadata, ("customerOrderId", "customer_order_id")),
        "orderItemId": _metadata_int(metadata, ("orderItemId", "order_item_id")),
        "idempotencyKey": _metadata_string(metadata, ("idempotencyKey", "idempotency_key")),
        "userId": user_id,
        "adminUserId": admin_user_id,
        "externalUserRef": external_user_ref,
        "metadata": metadata,
        "providerRequest": provider_payload_dict,
        "providerCreatePayload": provider_response_dict,
    }


def _actor_matches_payment_context(
    *,
    owner_user_id: str | None,
    owner_admin_user_id: str | None,
    row: PaymentAttempt | None = None,
    context: dict[str, Any] | None = None,
) -> bool:
    if row is not None:
        subject_user_id = row.user_id
        subject_admin_id = row.admin_user_id
    else:
        context_payload = context or {}
        subject_user_id = _metadata_string(context_payload, ("userId", "user_id"))
        subject_admin_id = _metadata_string(context_payload, ("adminUserId", "admin_user_id"))
    if owner_user_id:
        return owner_user_id == subject_user_id
    if owner_admin_user_id:
        return owner_admin_user_id == subject_admin_id
    return False


def _upsert_successful_attempt_from_provider_status(
    *,
    db: Session,
    store: SupabaseStore,
    provider_payment_id: str,
    provider_status: PaymentStatusResponse | dict[str, Any],
    transaction_id_hint: str | None = None,
) -> PaymentAttempt | None:
    row = store.get_payment_attempt_by_provider_payment_id(
        provider="fib",
        provider_payment_id=provider_payment_id,
        for_update=True,
    )
    payload = (
        provider_status.model_dump(by_alias=True, exclude_none=True)
        if isinstance(provider_status, PaymentStatusResponse)
        else provider_status
    )
    raw_status = provider_status.status if isinstance(provider_status, PaymentStatusResponse) else _extract_provider_status(payload)
    normalized_status = _normalize_payment_status(raw_status)
    if row is not None:
        _apply_verified_status(store=store, row=row, provider_payment_id=provider_payment_id, provider_status=provider_status)
        return row

    if normalized_status not in PERSISTED_PAYMENT_STATUSES:
        return None

    context_payload = _resolve_checkout_context(
        store=store,
        transaction_id=transaction_id_hint,
        provider_payment_id=provider_payment_id,
    ) or {}
    user_id = _metadata_string(context_payload, ("userId", "user_id"))
    admin_user_id = _metadata_string(context_payload, ("adminUserId", "admin_user_id"))
    if not user_id and not admin_user_id:
        return None

    transaction_id = (
        _metadata_string(context_payload, ("transactionId", "transaction_id"))
        or transaction_id_hint
        or f"fib-{provider_payment_id}"
    )
    amount_minor = _as_int(context_payload.get("amountMinor"), default=0)
    currency_code = (_metadata_string(context_payload, ("currencyCode", "currency_code")) or "IQD").upper()
    if isinstance(provider_status, PaymentStatusResponse) and provider_status.amount:
        amount_minor = _as_int(provider_status.amount.amount, default=amount_minor)
        currency_code = (provider_status.amount.currency or currency_code).upper()
    elif isinstance(payload, dict):
        amount_payload = payload.get("amount")
        if isinstance(amount_payload, dict):
            amount_minor = _as_int(amount_payload.get("amount"), default=amount_minor)
            currency_code = (str(amount_payload.get("currency") or currency_code)).upper()

    # Carry FIB's own paidAt onto the new row. apply_payment_status_transition
    # is a no-op when the row is already in the target state, so a row CREATED
    # as paid never receives it afterwards and silently falls back to "now".
    # That matters: the finalizer's grace window is measured against paid_at, so
    # a recovered charge would look like it had just happened and wait out
    # another full window before delivery — the opposite of what a customer
    # already charged and waiting needs.
    paid_at = parse_provider_datetime(
        provider_status.paid_at
        if isinstance(provider_status, PaymentStatusResponse)
        else _extract_paid_at(payload)
    )

    row = store.create_payment_attempt(
        transaction_id=transaction_id,
        payment_method="fib",
        provider="fib",
        paid_at=paid_at,
        provider_payment_id=provider_payment_id,
        provider_reference=_extract_provider_event_id(payload) or _metadata_string(context_payload, ("providerReference",)),
        external_user_ref=_metadata_string(context_payload, ("externalUserRef", "external_user_ref")),
        status=normalized_status,
        amount_minor=amount_minor,
        currency_code=currency_code,
        customer_order_id=_metadata_int(context_payload, ("customerOrderId", "customer_order_id")),
        user_id=user_id,
        admin_user_id=admin_user_id,
        service_type=_metadata_string(context_payload, ("serviceType", "service_type")) or "esim",
        order_item_id=_metadata_int(context_payload, ("orderItemId", "order_item_id")),
        idempotency_key=_metadata_string(context_payload, ("idempotencyKey", "idempotency_key")),
        metadata=dict(context_payload.get("metadata") or {}),
        provider_request=dict(context_payload.get("providerRequest") or {}),
        provider_response={
            "providerStatus": raw_status,
            "providerStatusPayload": payload,
            "paymentLink": _metadata_string(context_payload, ("paymentLink",)),
            "qrCodeUrl": _metadata_string(context_payload, ("qrCodeUrl",)),
            "expiresAt": _metadata_string(context_payload, ("expiresAt",)),
            "providerRefs": {
                "providerPaymentId": provider_payment_id,
                "providerReference": _extract_provider_event_id(payload),
            },
        },
    )
    _apply_verified_status(
        store=store,
        row=row,
        provider_payment_id=provider_payment_id,
        provider_status=provider_status,
    )
    db.flush()
    return row


# ---------------------------------------------------------------------------
# Checkout reconciliation — recovery that does NOT depend on the webhook.
#
# A `payment_attempts` row with status='paid' is what makes a charge visible to
# the order/top-up finalizer. Until now only two things ever wrote that row: the
# FIB webhook, and a client status poll that happened to observe PAID. Both are
# outside our control, and on 2026-08-25 both missed the same payment — the
# webhook was rejected (the deployment had no FIB_PAYMENT_WEBHOOK_SECRET, so
# every callback got 503) and the app's last poll landed two seconds before
# FIB's status flipped, then stopped when the user left the screen. The customer
# was charged 1,000 IQD and received nothing, and the finalizer could not help:
# its candidate query starts from the very row that was never written.
#
# This closes that loop from OUR side. Every checkout we create already writes a
# `checkout_payment:<provider_payment_id>` event carrying the full checkout
# context (owner, amount, and the app's orderIntent / topupIntent). So we can
# walk our own checkouts, ask FIB what actually happened to each one, and
# materialize the paid row ourselves. FIB never has to call us, and the app
# never has to survive long enough to ask.
#
# It is deliberately only a *reconciler*: it writes the payment row and stops.
# Delivery stays with the existing finalizers, which re-verify against FIB and
# take a single-use claim before any provider spend — so this cannot
# double-provision, and it inherits every guard already audited there.
# ---------------------------------------------------------------------------

# Checkouts older than this are left to manual ops. FIB expires an unpaid
# checkout within ~15 minutes and eventually 404s old payments entirely, so an
# unbounded window would just re-ask about long-dead ids on every run.
DEFAULT_CHECKOUT_RECONCILE_MAX_AGE_SECONDS = 30 * 24 * 60 * 60

# Terminal verdicts stamped onto the checkout event so later runs skip it. A
# checkout still awaiting payment is never stamped, so it stays eligible until
# it resolves one way or the other.
_RECONCILE_TERMINAL_VERDICTS = {"paid", "declined", "not_found"}

# Non-paid states FIB will never move away from — "declined" here is the verdict
# bucket, not FIB's DECLINED specifically (an expired checkout arrives as
# DECLINED/PAYMENT_EXPIRATION and is equally final). "refunded" is absent on
# purpose: a refund only happens after a charge we would already have recorded.
_TERMINAL_UNPAID_STATUSES = {"failed", "canceled", "expired"}


def _reconcile_verdict(event: PaymentProviderEvent) -> str | None:
    payload = event.raw_payload if isinstance(event.raw_payload, dict) else {}
    marker = payload.get("reconcile")
    if not isinstance(marker, dict):
        return None
    verdict = marker.get("status")
    return verdict if isinstance(verdict, str) else None


def _stamp_reconcile_verdict(event: PaymentProviderEvent, verdict: str) -> None:
    """Record what FIB said about this checkout, on the checkout event itself.

    Reassigns `raw_payload` rather than mutating it in place so SQLAlchemy sees
    the change on a JSON column. The marker is an additive key — every reader of
    the checkout context looks up named fields, so nothing downstream sees it.
    """
    payload = dict(event.raw_payload) if isinstance(event.raw_payload, dict) else {}
    payload["reconcile"] = {
        "status": verdict,
        "checkedAt": utcnow().isoformat(),
    }
    event.raw_payload = payload


async def reconcile_unrecorded_fib_checkouts(
    *,
    fib_provider: Any,
    db: Session,
    grace_seconds: int = 300,
    limit: int = 50,
    max_age_seconds: int = DEFAULT_CHECKOUT_RECONCILE_MAX_AGE_SECONDS,
) -> dict[str, Any]:
    """Ask FIB about every checkout we created but never recorded a payment for,
    and write the paid row for the ones FIB confirms as PAID.

    This is the webhook-independent half of purchase recovery: it needs nothing
    from FIB except an answer to a question we ask, and nothing from the app at
    all. Delivery is left to ``sweep_unprovisioned_fib_orders``.

    Bounded on both ends — checkouts inside ``grace_seconds`` are skipped so a
    live checkout is never raced, and checkouts older than ``max_age_seconds``
    are left to manual ops. One unreachable payment never aborts the pass.
    """

    def _candidates() -> list[tuple[int, str]]:
        oldest = utcnow() - timedelta(seconds=max(0, max_age_seconds))
        newest = utcnow() - timedelta(seconds=max(0, grace_seconds))
        rows = db.scalars(
            select(PaymentProviderEvent)
            .where(
                PaymentProviderEvent.provider == "fib",
                PaymentProviderEvent.provider_event_id.like("checkout_payment:%"),
                PaymentProviderEvent.created_at >= oldest,
                PaymentProviderEvent.created_at <= newest,
            )
            .order_by(PaymentProviderEvent.created_at.asc())
            .limit(max(1, limit))
        ).all()
        pending: list[tuple[int, str]] = []
        store = SupabaseStore(db)
        for row in rows:
            if _reconcile_verdict(row) in _RECONCILE_TERMINAL_VERDICTS:
                continue
            payment_id = (row.provider_event_id or "").split("checkout_payment:", 1)[-1].strip()
            if not payment_id:
                continue
            # Already recorded — by the webhook, a client poll, or an earlier
            # pass. Nothing to reconcile.
            if store.get_payment_attempt_by_provider_payment_id(
                provider="fib", provider_payment_id=payment_id
            ) is not None:
                continue
            pending.append((row.id, payment_id))
        db.close()
        return pending

    candidates = await asyncio.to_thread(_candidates)
    recovered: list[dict[str, Any]] = []
    failed: list[dict[str, str]] = []
    for event_id, payment_id in candidates:
        verdict = "pending"
        try:
            try:
                provider_status = await fib_provider.get_payment_status(payment_id)
            except FIBPaymentAPIError as exc:
                if exc.status_code != 404:
                    raise
                # FIB no longer knows this payment (retention). It can never be
                # resolved now — stop asking.
                verdict = "not_found"
                provider_status = None

            def _persist() -> dict[str, Any] | None:
                store = SupabaseStore(db)
                event = store.get_payment_provider_event_by_id(event_id)
                outcome: dict[str, Any] | None = None
                local_verdict = verdict
                if provider_status is not None:
                    normalized = _normalize_payment_status(provider_status.status)
                    if normalized == "paid":
                        row = _upsert_successful_attempt_from_provider_status(
                            db=db,
                            store=store,
                            provider_payment_id=payment_id,
                            provider_status=provider_status,
                        )
                        if row is None:
                            # PAID but unattributable — the checkout context has
                            # no owner, so we must not invent one. Leave it for
                            # ops and keep re-checking. This is money taken with
                            # nobody to deliver to; it must be loud.
                            local_verdict = "pending"
                            logger.error(
                                "fib.checkout_paid_but_unowned payment=%s — FIB confirms this "
                                "charge but the checkout context names no user; manual review",
                                payment_id,
                            )
                        else:
                            local_verdict = "paid"
                            outcome = {
                                "providerPaymentId": payment_id,
                                "paymentAttemptId": row.id,
                                "amountMinor": row.amount_minor,
                                "currencyCode": row.currency_code,
                            }
                            if event is not None:
                                event.payment_attempt_id = row.id
                    elif normalized in _TERMINAL_UNPAID_STATUSES:
                        local_verdict = "declined"
                    else:
                        local_verdict = "pending"
                if event is not None and local_verdict in _RECONCILE_TERMINAL_VERDICTS:
                    _stamp_reconcile_verdict(event, local_verdict)
                db.commit()
                return outcome

            result = await asyncio.to_thread(_persist)
            if result is not None:
                recovered.append(result)
                logger.warning(
                    "fib.checkout_reconciled_paid payment=%s attempt=%s — charge was "
                    "confirmed by FIB but never recorded; delivery follows",
                    payment_id,
                    result.get("paymentAttemptId"),
                )
        except Exception as exc:  # one unreachable payment must not stop the rest
            logger.warning(
                "fib.checkout_reconcile_failed payment=%s", payment_id, exc_info=True
            )
            failed.append({"providerPaymentId": payment_id, "error": str(exc)})
            try:
                db.rollback()
            except Exception:
                logger.warning("fib.checkout_reconcile_rollback_failed payment=%s", payment_id)
            continue
    return {
        "scanned": len(candidates),
        "recovered": recovered,
        "failed": failed,
    }


def _error_response(
    *,
    status_code: int,
    error_code: str,
    message: str,
    request_id: str | None = None,
    provider_message: str | None = None,
    details: dict[str, Any] | None = None,
) -> JSONResponse:
    trace_id = request_id or str(uuid.uuid4())
    payload: dict[str, Any] = {
        "success": False,
        "errorCode": error_code,
        "message": message,
        "requestId": trace_id,
        "traceId": trace_id,
    }
    if provider_message:
        payload["providerMessage"] = provider_message
    if details:
        payload["details"] = details
    return JSONResponse(status_code=status_code, content=payload)


def _map_fib_exception(exc: Exception) -> JSONResponse:
    if isinstance(exc, FIBPaymentAPIError):
        status_code = exc.status_code if 400 <= exc.status_code < 600 else 502
        if status_code >= 500:
            error_code = exc.error_code or "FIB_UPSTREAM_ERROR"
            message = "Payment provider is temporarily unavailable."
        elif status_code == 404:
            error_code = exc.error_code or "FIB_PAYMENT_NOT_FOUND"
            message = "Payment was not found at provider."
        else:
            error_code = exc.error_code or "FIB_PROVIDER_REJECTED"
            message = "Payment request was rejected by provider."
        # Log provider-supplied detail server-side only; never leak it to clients.
        logger.warning(
            "FIB provider error (status=%s, errorCode=%s): providerMessage=%r providerPayload=%r",
            status_code,
            error_code,
            exc.error_message,
            exc.payload,
        )
        return _error_response(
            status_code=status_code,
            error_code=error_code,
            message=message,
        )
    if isinstance(exc, FIBPaymentHTTPError):
        logger.warning("FIB upstream HTTP error: %s", exc)
        return _error_response(
            status_code=502,
            error_code="FIB_UPSTREAM_UNAVAILABLE",
            message="Unable to reach payment provider.",
        )
    logger.exception("Unexpected FIB payment error")
    return _error_response(
        status_code=500,
        error_code="INTERNAL_ERROR",
        message="Payment request failed unexpectedly.",
    )


def _to_checkout_response(row: PaymentAttempt) -> dict[str, Any]:
    provider_response = row.provider_response or {}
    response = {
        "paymentAttemptId": row.id,
        "paymentId": row.provider_payment_id or row.transaction_id,
        "providerPaymentId": row.provider_payment_id,
        "transactionId": row.transaction_id,
        "paymentMethod": row.payment_method,
        "provider": row.provider,
        "userId": row.user_id,
        "adminUserId": row.admin_user_id,
        "externalUserRef": row.external_user_ref,
        "status": row.status,
        "amountMinor": row.amount_minor,
        "currencyCode": row.currency_code,
        "customerOrderId": row.customer_order_id,
        "orderItemId": row.order_item_id,
        "paymentLink": provider_response.get("paymentLink"),
        "qrCodeUrl": provider_response.get("qrCodeUrl"),
        "expiresAt": provider_response.get("expiresAt"),
        "paidAt": row.paid_at.isoformat() if row.paid_at else None,
        "failedAt": row.failed_at.isoformat() if row.failed_at else None,
        "canceledAt": row.canceled_at.isoformat() if row.canceled_at else None,
        "failureReason": row.failure_reason,
        "providerInfo": {
            "name": row.provider,
            "paymentId": row.provider_payment_id,
            "reference": row.provider_reference,
            "status": provider_response.get("providerStatus"),
            "refs": provider_response.get("providerRefs"),
        },
    }
    return _clean_none(response)


def _metadata_string(metadata: dict[str, Any], keys: tuple[str, ...]) -> str | None:
    for key in keys:
        value = metadata.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _metadata_int(metadata: dict[str, Any], keys: tuple[str, ...]) -> int | None:
    for key in keys:
        value = metadata.get(key)
        if isinstance(value, bool) or value is None:
            continue
        if isinstance(value, int):
            return value
        if isinstance(value, float):
            return int(value)
        if isinstance(value, str):
            cleaned = value.strip()
            if not cleaned:
                continue
            try:
                return int(cleaned)
            except ValueError:
                continue
    return None


def _extract_checkout_user_ref(metadata: dict[str, Any]) -> tuple[str | None, str | None]:
    ordered_keys = ("customerUserId", "customer_user_id", "userId", "user_id")
    for key in ordered_keys:
        raw_value = metadata.get(key)
        if raw_value is None:
            continue
        if isinstance(raw_value, str):
            cleaned = raw_value.strip()
            if cleaned:
                return key, cleaned
            continue
        return key, str(raw_value)
    return None, None


def _apply_verified_status(
    *,
    store: SupabaseStore,
    row: PaymentAttempt,
    provider_payment_id: str,
    provider_status: PaymentStatusResponse | dict[str, Any],
) -> None:
    if isinstance(provider_status, PaymentStatusResponse):
        raw_status = provider_status.status
        payload = provider_status.model_dump(by_alias=True, exclude_none=True)
        paid_at = parse_provider_datetime(provider_status.paid_at)
    else:
        raw_status = _extract_provider_status(provider_status)
        payload = provider_status
        paid_at = parse_provider_datetime(_extract_paid_at(provider_status))

    normalized_status = _normalize_payment_status(raw_status)
    store.update_payment_attempt(
        row,
        provider_payment_id=provider_payment_id,
        provider_reference=_extract_provider_event_id(payload),
        provider_response={
            "providerStatus": raw_status,
            "providerStatusPayload": payload,
            "providerRefs": {
                "providerPaymentId": provider_payment_id,
            },
        },
    )
    if normalized_status in PERSISTED_PAYMENT_STATUSES:
        store.apply_payment_status_transition(
            row,
            new_status=normalized_status,
            paid_at=paid_at,
        )


async def _create_checkout_attempt(
    *,
    payload: FIBCheckoutRequest,
    provider: FIBPaymentAPI,
    db: Session,
    owner_user_id: str | None,
    owner_admin_user_id: str | None,
    owner_external_user_ref: str | None,
) -> PaymentAttempt:
    store = SupabaseStore(db)
    metadata = dict(payload.metadata or {})
    transaction_id = _extract_transaction_id(metadata)

    def _read_existing_attempt() -> PaymentAttempt | None:
        return store.get_payment_attempt_by_transaction_id(transaction_id)

    existing_success = await asyncio.to_thread(_read_existing_attempt)
    if existing_success is not None:
        return existing_success

    def _read_existing_context() -> dict[str, Any] | None:
        return _resolve_checkout_context(store=store, transaction_id=transaction_id)

    existing_context = await asyncio.to_thread(_read_existing_context)
    if existing_context is not None:
        if not _actor_matches_payment_context(
            owner_user_id=owner_user_id,
            owner_admin_user_id=owner_admin_user_id,
            context=existing_context,
        ):
            raise ValueError("Transaction ID already exists for another account.")
        return PaymentAttempt(
            id=_metadata_string(existing_context, ("paymentAttemptId", "payment_attempt_id")) or str(uuid.uuid4()),
            transaction_id=transaction_id,
            payment_method="fib",
            provider="fib",
            status=_metadata_string(existing_context, ("normalizedStatus", "status")) or "pending",
            amount_minor=_as_int(existing_context.get("amountMinor"), default=0),
            currency_code=(_metadata_string(existing_context, ("currencyCode",)) or "IQD").upper(),
            provider_payment_id=_metadata_string(existing_context, ("providerPaymentId", "paymentId")),
            provider_reference=_metadata_string(existing_context, ("providerReference",)),
            external_user_ref=_metadata_string(existing_context, ("externalUserRef", "external_user_ref")),
            user_id=_metadata_string(existing_context, ("userId", "user_id")),
            admin_user_id=_metadata_string(existing_context, ("adminUserId", "admin_user_id")),
            service_type=_metadata_string(existing_context, ("serviceType", "service_type")) or "esim",
            customer_order_id=_metadata_int(existing_context, ("customerOrderId", "customer_order_id")),
            order_item_id=_metadata_int(existing_context, ("orderItemId", "order_item_id")),
            idempotency_key=_metadata_string(existing_context, ("idempotencyKey", "idempotency_key")),
            metadata_payload=dict(existing_context.get("metadata") or {}),
            provider_request=dict(existing_context.get("providerRequest") or {}),
            provider_response={
                "providerStatus": _metadata_string(existing_context, ("providerStatus",)) or "UNPAID",
                "providerCreatePayload": existing_context.get("providerCreatePayload"),
                "paymentLink": _metadata_string(existing_context, ("paymentLink",)),
                "qrCodeUrl": _metadata_string(existing_context, ("qrCodeUrl",)),
                "expiresAt": _metadata_string(existing_context, ("expiresAt",)),
                "providerRefs": {
                    "providerPaymentId": _metadata_string(existing_context, ("providerPaymentId", "paymentId")),
                    "readableCode": _metadata_string(existing_context, ("providerReference",)),
                },
            },
        )

    amount_minor = _coerce_amount_minor(payload.amount)
    currency_code = payload.currency.strip().upper() if payload.currency else "IQD"
    redirect_uri = payload.success_url or payload.return_url or payload.cancel_url

    description = payload.description
    if description is not None and len(description) > 50:
        # FIB caps the payment description at 50 chars. Surface a clean 422 (via the ValueError ->
        # INVALID_PAYMENT_REQUEST path) instead of letting the downstream CreatePaymentRequest raise a
        # pydantic ValidationError that would fall through to a generic 500.
        raise ValueError("description must be 50 characters or fewer")

    provider_payload = CreatePaymentRequest(
        monetaryValue={"amount": str(amount_minor), "currency": currency_code},
        description=description,
        redirectUri=redirect_uri,
    )

    provider_response = await provider.create_payment(provider_payload)
    provider_payload_dict = provider_payload.model_dump(by_alias=True, exclude_none=True)
    provider_response_dict = provider_response.model_dump(by_alias=True, exclude_none=True)
    user_ref_source, metadata_user_ref = _extract_checkout_user_ref(metadata)
    external_user_ref = metadata_user_ref or owner_external_user_ref
    linked_user_id = owner_user_id
    linked_admin_user_id = owner_admin_user_id
    if external_user_ref:
        metadata["externalUserRef"] = external_user_ref
    if user_ref_source:
        metadata["userRefSource"] = user_ref_source
    if linked_user_id:
        metadata["linkedUserId"] = linked_user_id
    if linked_admin_user_id:
        metadata["linkedAdminUserId"] = linked_admin_user_id

    def _persist_checkout_context() -> dict[str, Any]:
        checkout_context = _build_checkout_context_payload(
            transaction_id=transaction_id,
            metadata=metadata,
            provider_payload_dict=provider_payload_dict,
            provider_response=provider_response,
            provider_response_dict=provider_response_dict,
            amount_minor=amount_minor,
            currency_code=currency_code,
            user_id=linked_user_id,
            admin_user_id=linked_admin_user_id,
            external_user_ref=external_user_ref,
        )
        marker_tx = _checkout_event_id_by_transaction(transaction_id)
        marker_payment = _checkout_event_id_by_payment(provider_response.payment_id)
        if store.get_payment_provider_event(provider="fib", provider_event_id=marker_tx) is None:
            store.create_payment_provider_event(
                provider="fib",
                event_type="fib.checkout_created",
                provider_event_id=marker_tx,
                signature_valid=None,
                raw_payload=checkout_context,
                processed=True,
            )
        if store.get_payment_provider_event(provider="fib", provider_event_id=marker_payment) is None:
            store.create_payment_provider_event(
                provider="fib",
                event_type="fib.checkout_created",
                provider_event_id=marker_payment,
                signature_valid=None,
                raw_payload=checkout_context,
                processed=True,
            )
        db.commit()
        return checkout_context

    checkout_context = await asyncio.to_thread(_persist_checkout_context)
    return PaymentAttempt(
        id=checkout_context["paymentAttemptId"],
        transaction_id=transaction_id,
        payment_method="fib",
        provider="fib",
        status="pending",
        amount_minor=amount_minor,
        currency_code=currency_code,
        provider_payment_id=provider_response.payment_id,
        provider_reference=provider_response.readable_code,
        external_user_ref=external_user_ref,
        user_id=linked_user_id,
        admin_user_id=linked_admin_user_id,
        service_type=_metadata_string(metadata, ("serviceType", "service_type")) or "esim",
        customer_order_id=_metadata_int(metadata, ("customerOrderId", "customer_order_id")),
        order_item_id=_metadata_int(metadata, ("orderItemId", "order_item_id")),
        idempotency_key=_metadata_string(metadata, ("idempotencyKey", "idempotency_key")),
        metadata_payload=metadata,
        provider_request=provider_payload_dict,
        provider_response={
            "providerStatus": "UNPAID",
            "providerCreatePayload": provider_response_dict,
            "paymentLink": _payment_link_from_create(provider_response),
            "qrCodeUrl": provider_response.qr_code,
            "expiresAt": provider_response.valid_until,
            "providerRefs": {
                "providerPaymentId": provider_response.payment_id,
                "readableCode": provider_response.readable_code,
            },
        },
    )


def register_fib_payment_routes(
    app: FastAPI,
    get_fib_provider: Callable[..., FIBPaymentAPI],
    get_db: Callable[..., Any],
) -> None:
    async def _require_payment_actor(
        claims: dict[str, Any] = Depends(get_token_claims),
        db: Session = Depends(get_db),
    ) -> tuple[str | None, str | None, str]:
        row = require_active_subject(db, claims=claims)
        if isinstance(row, AppUser):
            return row.id, None, row.phone
        assert isinstance(row, AdminUser)
        return None, row.id, row.phone

    async def _require_admin_payment_actor(
        claims: dict[str, Any] = Depends(get_token_claims),
        db: Session = Depends(get_db),
    ) -> AdminUser:
        row = require_active_subject(db, claims=claims, subject_type="admin")
        assert isinstance(row, AdminUser)
        return row

    @app.post("/api/v1/payments/fib/checkout")
    @app.post("/api/v1/payments/fib/create")
    @app.post("/api/v1/payments/fib/intent")
    @app.post("/api/v1/payments/fib/initiate")
    async def checkout_payment(
        payload: FIBCheckoutRequest,
        provider: FIBPaymentAPI = Depends(get_fib_provider),
        db: Session = Depends(get_db),
        actor: tuple[str | None, str | None, str] = Depends(_require_payment_actor),
    ) -> Any:
        owner_user_id, owner_admin_user_id, owner_phone = actor
        try:
            row = await _create_checkout_attempt(
                payload=payload,
                provider=provider,
                db=db,
                owner_user_id=owner_user_id,
                owner_admin_user_id=owner_admin_user_id,
                owner_external_user_ref=owner_phone,
            )
            return _to_checkout_response(row)
        except ValueError as exc:
            return _error_response(
                status_code=422,
                error_code="INVALID_PAYMENT_REQUEST",
                message="Invalid checkout payload.",
                provider_message=str(exc),
            )
        except (FIBPaymentAPIError, FIBPaymentHTTPError) as exc:
            # Provider failures only — DB/logic errors propagate to the global
            # handlers instead of being disguised as provider responses.
            return _map_fib_exception(exc)

    @app.get("/api/v1/payments/fib/{payment_id}")
    async def get_payment(
        payment_id: str,
        refresh: bool = False,
        provider: FIBPaymentAPI = Depends(get_fib_provider),
        db: Session = Depends(get_db),
        actor: tuple[str | None, str | None, str] = Depends(_require_payment_actor),
    ) -> Any:
        owner_user_id, owner_admin_user_id, _ = actor
        store = SupabaseStore(db)

        def _read_initial() -> tuple[Any, PaymentAttempt | None]:
            row = store.get_payment_attempt_by_any_reference(payment_id)
            if row is None and not refresh:
                checkout_context = _resolve_checkout_context(store=store, provider_payment_id=payment_id)
                if checkout_context is not None:
                    if not _actor_matches_payment_context(
                        owner_user_id=owner_user_id,
                        owner_admin_user_id=owner_admin_user_id,
                        context=checkout_context,
                    ):
                        return _error_response(
                            status_code=403,
                            error_code="PAYMENT_FORBIDDEN",
                            message="You do not have access to this payment.",
                        ), None
                    return _to_checkout_response_from_context(checkout_context), None
            if row is None and not refresh:
                return _error_response(
                    status_code=404,
                    error_code="FIB_PAYMENT_NOT_FOUND",
                    message="Payment was not found.",
                    details={"paymentId": payment_id},
                ), None
            if row is not None and not refresh:
                if not _actor_matches_payment_context(
                    owner_user_id=owner_user_id,
                    owner_admin_user_id=owner_admin_user_id,
                    row=row,
                ):
                    return _error_response(
                        status_code=403,
                        error_code="PAYMENT_FORBIDDEN",
                        message="You do not have access to this payment.",
                    ), None
                return _to_checkout_response(row), None
            return None, row

        early_response, row = await asyncio.to_thread(_read_initial)
        if early_response is not None:
            return early_response

        provider_payment_id = row.provider_payment_id if row is not None else payment_id
        if not provider_payment_id:
            if row is not None:
                return _to_checkout_response(row)
            return _error_response(
                status_code=422,
                error_code="MISSING_PROVIDER_PAYMENT_ID",
                message="Unable to verify payment without provider payment reference.",
            )
        try:
            provider_status = await provider.get_payment_status(provider_payment_id)

            def _persist_and_resolve() -> PaymentAttempt | None:
                resolved_row = _upsert_successful_attempt_from_provider_status(
                    db=db,
                    store=store,
                    provider_payment_id=provider_payment_id,
                    provider_status=provider_status,
                    transaction_id_hint=row.transaction_id if row is not None else None,
                )
                db.commit()
                return resolved_row

            resolved_row = await asyncio.to_thread(_persist_and_resolve)
            if resolved_row is not None:
                if not _actor_matches_payment_context(
                    owner_user_id=owner_user_id,
                    owner_admin_user_id=owner_admin_user_id,
                    row=resolved_row,
                ):
                    return _error_response(
                        status_code=403,
                        error_code="PAYMENT_FORBIDDEN",
                        message="You do not have access to this payment.",
                    )

                def _refresh_resolved() -> None:
                    db.refresh(resolved_row)

                await asyncio.to_thread(_refresh_resolved)
                return _to_checkout_response(resolved_row)

            def _read_checkout_context() -> dict[str, Any]:
                return _resolve_checkout_context(store=store, provider_payment_id=provider_payment_id) or {}

            checkout_context = await asyncio.to_thread(_read_checkout_context)
            if not _actor_matches_payment_context(
                owner_user_id=owner_user_id,
                owner_admin_user_id=owner_admin_user_id,
                context=checkout_context,
            ):
                return _error_response(
                    status_code=403,
                    error_code="PAYMENT_FORBIDDEN",
                    message="You do not have access to this payment.",
                )
            status_payload = provider_status.model_dump(by_alias=True, exclude_none=True)
            checkout_context = {
                **checkout_context,
                "providerPaymentId": provider_payment_id,
                "paymentId": provider_payment_id,
                "providerStatus": provider_status.status,
                "normalizedStatus": _normalize_payment_status(provider_status.status),
                "amountMinor": _as_int(provider_status.amount.amount if provider_status.amount else None, default=0),
                "currencyCode": (provider_status.amount.currency if provider_status.amount else "IQD"),
                "providerStatusPayload": status_payload,
                "paidAt": provider_status.paid_at,
                "expiresAt": provider_status.valid_until,
            }
            return _to_checkout_response_from_context(checkout_context)
        except (FIBPaymentAPIError, FIBPaymentHTTPError) as exc:
            # Provider failures only — DB/logic errors propagate to the global
            # handlers instead of being disguised as provider responses.
            return _map_fib_exception(exc)

    @app.post("/api/v1/payments/fib/confirm")
    async def confirm_payment(
        payload: FIBConfirmRequest,
        provider: FIBPaymentAPI = Depends(get_fib_provider),
        db: Session = Depends(get_db),
        actor: tuple[str | None, str | None, str] = Depends(_require_payment_actor),
    ) -> Any:
        owner_user_id, owner_admin_user_id, _ = actor
        if not payload.payment_id and not payload.transaction_id:
            return _error_response(
                status_code=422,
                error_code="INVALID_CONFIRM_REQUEST",
                message="Either paymentId or transactionId is required.",
            )

        store = SupabaseStore(db)

        def _read_confirm_target() -> PaymentAttempt | None:
            row: PaymentAttempt | None = None
            if payload.payment_id:
                row = store.get_payment_attempt_by_provider_payment_id(
                    provider="fib",
                    provider_payment_id=payload.payment_id,
                )
                if row is None:
                    row = store.get_payment_attempt_by_any_reference(payload.payment_id)
            if row is None and payload.transaction_id:
                row = store.get_payment_attempt_by_transaction_id(payload.transaction_id)
            return row

        row: PaymentAttempt | None = await asyncio.to_thread(_read_confirm_target)
        if row is not None and not _actor_matches_payment_context(
            owner_user_id=owner_user_id,
            owner_admin_user_id=owner_admin_user_id,
            row=row,
        ):
            return _error_response(
                status_code=403,
                error_code="PAYMENT_FORBIDDEN",
                message="You do not have access to this payment.",
            )

        provider_payment_id = payload.payment_id or (row.provider_payment_id if row is not None else None)
        if provider_payment_id is None and payload.transaction_id:
            def _read_confirm_context() -> dict[str, Any] | None:
                return _resolve_checkout_context(store=store, transaction_id=payload.transaction_id)

            checkout_context = await asyncio.to_thread(_read_confirm_context)
            provider_payment_id = _metadata_string(checkout_context or {}, ("providerPaymentId", "paymentId"))
        if not provider_payment_id:
            return _error_response(
                status_code=422,
                error_code="MISSING_PROVIDER_PAYMENT_ID",
                message="Unable to verify payment without provider payment reference.",
            )

        try:
            provider_status = await provider.get_payment_status(provider_payment_id)

            def _persist_and_resolve() -> PaymentAttempt | None:
                resolved_row = _upsert_successful_attempt_from_provider_status(
                    db=db,
                    store=store,
                    provider_payment_id=provider_payment_id,
                    provider_status=provider_status,
                    transaction_id_hint=payload.transaction_id or (row.transaction_id if row is not None else None),
                )
                db.commit()
                return resolved_row

            resolved_row = await asyncio.to_thread(_persist_and_resolve)
            if resolved_row is not None:
                if not _actor_matches_payment_context(
                    owner_user_id=owner_user_id,
                    owner_admin_user_id=owner_admin_user_id,
                    row=resolved_row,
                ):
                    return _error_response(
                        status_code=403,
                        error_code="PAYMENT_FORBIDDEN",
                        message="You do not have access to this payment.",
                    )

                def _refresh_resolved() -> None:
                    db.refresh(resolved_row)

                await asyncio.to_thread(_refresh_resolved)
                return _to_checkout_response(resolved_row)

            def _read_confirm_fallback_context() -> dict[str, Any]:
                return _resolve_checkout_context(
                    store=store,
                    transaction_id=payload.transaction_id,
                    provider_payment_id=provider_payment_id,
                ) or {}

            checkout_context = await asyncio.to_thread(_read_confirm_fallback_context)
            if not _actor_matches_payment_context(
                owner_user_id=owner_user_id,
                owner_admin_user_id=owner_admin_user_id,
                context=checkout_context,
            ):
                return _error_response(
                    status_code=403,
                    error_code="PAYMENT_FORBIDDEN",
                    message="You do not have access to this payment.",
                )
            status_payload = provider_status.model_dump(by_alias=True, exclude_none=True)
            checkout_context = {
                **checkout_context,
                "providerPaymentId": provider_payment_id,
                "paymentId": provider_payment_id,
                "providerStatus": provider_status.status,
                "normalizedStatus": _normalize_payment_status(provider_status.status),
                "amountMinor": _as_int(provider_status.amount.amount if provider_status.amount else None, default=0),
                "currencyCode": (provider_status.amount.currency if provider_status.amount else "IQD"),
                "providerStatusPayload": status_payload,
                "paidAt": provider_status.paid_at,
                "expiresAt": provider_status.valid_until,
            }
            return _to_checkout_response_from_context(checkout_context)
        except (FIBPaymentAPIError, FIBPaymentHTTPError) as exc:
            # Provider failures only — DB/logic errors propagate to the global
            # handlers instead of being disguised as provider responses.
            return _map_fib_exception(exc)

    # Backward-compatible aliases for already deployed frontend/mobile builds.
    @app.post("/api/v1/fib-payments/payments", status_code=201)
    async def create_payment_legacy(
        payload: CreatePaymentRequest,
        provider: FIBPaymentAPI = Depends(get_fib_provider),
        _: AdminUser = Depends(_require_admin_payment_actor),
    ) -> dict[str, Any]:
        result = await provider.create_payment(payload)
        return {"provider": result.model_dump(by_alias=True, exclude_none=True)}

    @app.get("/api/v1/fib-payments/payments/{payment_id}/status")
    async def get_payment_status_legacy(
        payment_id: str,
        provider: FIBPaymentAPI = Depends(get_fib_provider),
        _: AdminUser = Depends(_require_admin_payment_actor),
    ) -> dict[str, Any]:
        result = await provider.get_payment_status(payment_id)
        return {"provider": result.model_dump(by_alias=True, exclude_none=True)}

    @app.post("/api/v1/fib-payments/payments/{payment_id}/cancel")
    async def cancel_payment_legacy(
        payment_id: str,
        provider: FIBPaymentAPI = Depends(get_fib_provider),
        _: AdminUser = Depends(_require_admin_payment_actor),
    ) -> Response:
        await provider.cancel_payment(payment_id)
        return Response(status_code=204)

    @app.post("/api/v1/fib-payments/payments/{payment_id}/refund")
    async def refund_payment_legacy(
        payment_id: str,
        provider: FIBPaymentAPI = Depends(get_fib_provider),
        _: AdminUser = Depends(_require_admin_payment_actor),
    ) -> Response:
        await provider.refund_payment(payment_id)
        return Response(status_code=202)

