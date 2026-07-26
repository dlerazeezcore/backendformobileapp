from __future__ import annotations

import os
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException
from fastapi.testclient import TestClient

import rate_limit
import verifyway
from app import create_app
from config import get_settings


class VerifyWayOtpTest(unittest.TestCase):
    def setUp(self) -> None:
        temp_db = tempfile.NamedTemporaryFile(prefix="verifyway_otp_", suffix=".db", delete=False)
        temp_db.close()
        self.db_path = temp_db.name
        os.environ["ESIM_ACCESS_ACCESS_CODE"] = "test-code"
        os.environ["ESIM_ACCESS_SECRET_KEY"] = "test-secret"
        os.environ["DATABASE_URL"] = f"sqlite:///{self.db_path}"
        os.environ["AUTH_SECRET_KEY"] = "test-auth-secret"
        os.environ["VERIFYWAY_API_KEY"] = "test-verifyway-key"
        get_settings.cache_clear()

    def tearDown(self) -> None:
        os.environ.pop("VERIFYWAY_API_KEY", None)
        if os.path.exists(self.db_path):
            os.remove(self.db_path)
        get_settings.cache_clear()

    def _send(self, client: TestClient, phone: str) -> tuple[str, str]:
        """POST /otp/send with the upstream call mocked; returns (challenge, sent code)."""
        with patch.object(verifyway, "_post_otp", new=AsyncMock(return_value={"status": "success"})) as mock_post:
            response = client.post("/api/v1/otp/send", json={"phone": phone})
        self.assertEqual(response.status_code, 200, response.text)
        recipient, code = mock_post.await_args.args
        self.assertFalse(recipient.startswith("+"))
        body = response.json()
        self.assertTrue(body["ok"])
        self.assertNotIn(code, body["challenge"])  # code must never appear in the token
        return body["challenge"], code

    def _verify(self, client: TestClient, phone: str, code: str, challenge: str):
        return client.post(
            "/api/v1/otp/verify",
            json={"phone": phone, "code": code, "challenge": challenge},
        )

    def test_send_and_verify_happy_path(self) -> None:
        with TestClient(create_app()) as client:
            challenge, code = self._send(client, "07507343635")
            verify = self._verify(client, "07507343635", code, challenge)
            self.assertEqual(verify.status_code, 200, verify.text)
            body = verify.json()
            self.assertTrue(body["verified"])
            # Normalized Iraqi E.164 comes back so the FE can persist it.
            self.assertEqual(body["phone"], "+9647507343635")
            self.assertTrue(body["verificationToken"])

    def test_wrong_code_is_rejected(self) -> None:
        with TestClient(create_app()) as client:
            challenge, code = self._send(client, "+9647507343635")
            wrong = "0000" if code != "0000" else "1111"
            verify = self._verify(client, "+9647507343635", wrong, challenge)
            self.assertEqual(verify.status_code, 400)
            # The correct code still verifies afterwards.
            ok = self._verify(client, "+9647507343635", code, challenge)
            self.assertEqual(ok.status_code, 200)

    def test_expired_challenge_is_rejected(self) -> None:
        with TestClient(create_app()) as client:
            with patch.object(verifyway, "_post_otp", new=AsyncMock(return_value={"status": "success"})):
                client.post("/api/v1/otp/send", json={"phone": "+9647507343635"})
            expired = verifyway._build_challenge("+9647507343635", "1234", ttl_seconds=-1)
            verify = self._verify(client, "+9647507343635", "1234", expired)
            self.assertEqual(verify.status_code, 400)

    def test_challenge_is_bound_to_phone(self) -> None:
        with TestClient(create_app()) as client:
            challenge, code = self._send(client, "+9647507343635")
            verify = self._verify(client, "+9647501112233", code, challenge)
            self.assertEqual(verify.status_code, 400)

    def test_tampered_challenge_is_rejected(self) -> None:
        with TestClient(create_app()) as client:
            challenge, code = self._send(client, "+9647507343635")
            payload_segment, signature = challenge.split(".")
            forged = verifyway._urlsafe_b64encode(
                verifyway._json_dumps(
                    {"typ": "otp-challenge", "phone": "+9647507343635", "iat": 0, "exp": 2**31, "nonce": "00"}
                )
            )
            verify = self._verify(client, "+9647507343635", code, f"{forged}.{signature}")
            self.assertEqual(verify.status_code, 400)
            garbage = self._verify(client, "+9647507343635", code, "not-a-real-challenge-token")
            self.assertEqual(garbage.status_code, 400)

    def test_verify_without_send_is_rejected(self) -> None:
        with TestClient(create_app()) as client:
            verify = self._verify(client, "+9647507343635", "1234", "bogus.challenge-that-was-never-issued")
            self.assertEqual(verify.status_code, 400)

    def test_invalid_phone_is_rejected(self) -> None:
        with TestClient(create_app()) as client:
            response = client.post("/api/v1/otp/send", json={"phone": "not-a-phone"})
            self.assertEqual(response.status_code, 400)

    def test_send_without_api_key_returns_503(self) -> None:
        # Empty string (not pop): an env var must override any real key in a
        # local .env so this test can never fall through to the live API.
        os.environ["VERIFYWAY_API_KEY"] = ""
        get_settings.cache_clear()
        # No _post_otp mock here: the 503 must fire before any network call.
        with TestClient(create_app()) as client:
            response = client.post("/api/v1/otp/send", json={"phone": "+9647507343635"})
        self.assertEqual(response.status_code, 503)

    def test_verification_token_roundtrip(self) -> None:
        with TestClient(create_app()) as client:
            challenge, code = self._send(client, "+9647507343635")
            verify = self._verify(client, "+9647507343635", code, challenge)
            token = verify.json()["verificationToken"]
        self.assertTrue(verifyway.validate_verification_token(token, "07507343635"))
        self.assertFalse(verifyway.validate_verification_token(token, "+9647501112233"))
        self.assertFalse(verifyway.validate_verification_token("garbage.token", "+9647507343635"))

    def test_health_reports_configuration(self) -> None:
        with TestClient(create_app()) as client:
            response = client.get("/api/v1/otp/health")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertTrue(body["ok"])
        self.assertTrue(body["api_key_configured"])
        self.assertTrue(body["stateless"])


class OtpSendQuotaAccountingTest(unittest.TestCase):
    """The resend cooldown and the hourly per-phone budget must only be spent on a
    send that actually reached the provider.

    Regression: /otp/send used to record every limiter that passed before calling
    VerifyWay, so a failed send still burned the caller's 60s cooldown and one of
    their 5 hourly attempts. A transient provider hiccup therefore locked the user
    out for a full cooldown with no message delivered — and because the key is the
    phone number, switching devices did not help.

    These tests need the real limiter, which no-ops under pytest by default
    (rate_limit._test_bypass_active), so they opt out via RATE_LIMIT_BYPASS_IN_TESTS.
    """

    PHONE = "07507343999"

    def setUp(self) -> None:
        temp_db = tempfile.NamedTemporaryFile(prefix="verifyway_quota_", suffix=".db", delete=False)
        temp_db.close()
        self.db_path = temp_db.name
        os.environ["ESIM_ACCESS_ACCESS_CODE"] = "test-code"
        os.environ["ESIM_ACCESS_SECRET_KEY"] = "test-secret"
        os.environ["DATABASE_URL"] = f"sqlite:///{self.db_path}"
        os.environ["AUTH_SECRET_KEY"] = "test-auth-secret"
        os.environ["VERIFYWAY_API_KEY"] = "test-verifyway-key"
        os.environ["VERIFYWAY_OTP_RESEND_COOLDOWN_SECONDS"] = "60"
        os.environ["RATE_LIMIT_BYPASS_IN_TESTS"] = "false"
        get_settings.cache_clear()
        rate_limit.reset()

    def tearDown(self) -> None:
        rate_limit.reset()
        for key in ("VERIFYWAY_API_KEY", "VERIFYWAY_OTP_RESEND_COOLDOWN_SECONDS", "RATE_LIMIT_BYPASS_IN_TESTS"):
            os.environ.pop(key, None)
        if os.path.exists(self.db_path):
            os.remove(self.db_path)
        get_settings.cache_clear()

    def _send(self, client: TestClient, mock):
        with patch.object(verifyway, "_post_otp", new=mock):
            return client.post("/api/v1/otp/send", json={"phone": self.PHONE})

    def test_failed_send_does_not_burn_the_resend_cooldown(self) -> None:
        failing = AsyncMock(
            side_effect=HTTPException(
                status_code=502, detail={"provider": "verifyway", "error": "OTP delivery failed"}
            )
        )
        succeeding = AsyncMock(return_value={"status": "success"})
        with TestClient(create_app()) as client:
            first = self._send(client, failing)
            self.assertEqual(first.status_code, 502, first.text)
            # Immediately retryable: nothing was delivered, so nothing was spent.
            second = self._send(client, succeeding)
            self.assertEqual(second.status_code, 200, second.text)
            self.assertTrue(second.json()["challenge"])

    def test_successful_send_does_arm_the_resend_cooldown(self) -> None:
        succeeding = AsyncMock(return_value={"status": "success"})
        with TestClient(create_app()) as client:
            self.assertEqual(self._send(client, succeeding).status_code, 200)
            blocked = self._send(client, succeeding)
            self.assertEqual(blocked.status_code, 429, blocked.text)
            # The countdown must be machine-readable so the client can render it
            # instead of showing a dead "Resend" button.
            body = blocked.json()
            self.assertEqual(body["errorCode"], "OTP_RESEND_COOLDOWN")
            self.assertGreater(body["detail"]["retryAfterSeconds"], 0)
            self.assertIn("Retry-After", blocked.headers)

    def test_failed_send_does_not_burn_the_hourly_phone_budget(self) -> None:
        """5 failures in a row must still leave all 5 hourly attempts available."""
        failing = AsyncMock(
            side_effect=HTTPException(
                status_code=502, detail={"provider": "verifyway", "error": "OTP delivery failed"}
            )
        )
        succeeding = AsyncMock(return_value={"status": "success"})
        os.environ["VERIFYWAY_OTP_RESEND_COOLDOWN_SECONDS"] = "0"  # isolate the hourly budget
        get_settings.cache_clear()
        with TestClient(create_app()) as client:
            for _ in range(5):
                self.assertEqual(self._send(client, failing).status_code, 502)
            for attempt in range(5):
                self.assertEqual(self._send(client, succeeding).status_code, 200, f"attempt {attempt}")
            exhausted = self._send(client, succeeding)
            self.assertEqual(exhausted.status_code, 429, exhausted.text)


if __name__ == "__main__":
    unittest.main()
