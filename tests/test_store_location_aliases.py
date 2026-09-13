"""Popular-tab store aliases on /packages/query (e.g. EU -> EU-31).

Released apps open every Popular row as a country page, which keeps only
packages whose `location` is exactly the row's code. An alias must therefore
query the real region and come back relabelled to the alias, while the real
region code keeps its true coverage for the Regions tab.
"""
from __future__ import annotations

import os
import tempfile
import unittest
from typing import Generator

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from config import get_settings
from esim_access_api import STORE_LOCATION_ALIASES, register_esim_access_routes
from supabase_store import Base, normalize_database_url

REGION_COVERAGE = "AT,BE,DE,FR,IT"


class _RegionProvider:
    """Test double for ESimAccessAPI.get_packages: returns a multi-country
    package for EU-31 only, and records every request it receives."""

    def __init__(self) -> None:
        self.queries: list = []

    async def get_packages(self, payload):
        self.queries.append(payload)
        packages = (
            [
                {
                    "packageCode": "EU31_10GB",
                    "name": "Europe (31 areas) 10GB 31Days",
                    "price": 41900,
                    "duration": 31,
                    "volume": 10 * 1024 * 1024 * 1024,
                    "location": REGION_COVERAGE,
                    "locationCode": "EU-31",
                }
            ]
            if payload.location_code == "EU-31"
            else []
        )
        return type(
            "Resp",
            (),
            {
                "model_dump": staticmethod(
                    lambda **_: {"success": True, "errorCode": "0", "obj": {"packageList": packages}}
                )
            },
        )()


class StoreLocationAliasTest(unittest.TestCase):
    def setUp(self) -> None:
        temp_db = tempfile.NamedTemporaryFile(prefix="store_alias_", suffix=".db", delete=False)
        temp_db.close()
        self.db_path = temp_db.name
        os.environ["AUTH_SECRET_KEY"] = "test-auth-secret"
        os.environ["ESIM_ACCESS_ACCESS_CODE"] = "test-code"
        os.environ["ESIM_ACCESS_SECRET_KEY"] = "test-secret"
        get_settings.cache_clear()

        self.engine = create_engine(
            normalize_database_url(f"sqlite:///{self.db_path}"),
            connect_args={"check_same_thread": False},
            future=True,
        )
        Base.metadata.create_all(self.engine)
        self.session_factory = sessionmaker(bind=self.engine, autoflush=False, autocommit=False, future=True)

        app = FastAPI()
        self.provider = _RegionProvider()

        def _get_db() -> Generator[Session, None, None]:
            session = self.session_factory()
            try:
                yield session
            finally:
                session.close()

        register_esim_access_routes(app, _get_db, lambda: self.provider)
        self.client = TestClient(app)

    def tearDown(self) -> None:
        self.engine.dispose()
        if os.path.exists(self.db_path):
            os.remove(self.db_path)
        get_settings.cache_clear()

    def _packages(self, location_code: str) -> list[dict]:
        response = self.client.post("/api/v1/esim-access/packages/query", json={"locationCode": location_code})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["obj"]["packageList"]

    def test_alias_queries_region_and_relabels_location(self) -> None:
        packages = self._packages("EU")
        self.assertEqual(self.provider.queries[-1].location_code, "EU-31")
        self.assertEqual([p["packageCode"] for p in packages], ["EU31_10GB"])
        # Exactly one location equal to the row's code — what the country page keeps.
        self.assertEqual(packages[0]["location"], "EU")

    def test_alias_lookup_is_case_insensitive(self) -> None:
        packages = self._packages("eu")
        self.assertEqual(self.provider.queries[-1].location_code, "EU-31")
        self.assertEqual(packages[0]["location"], "EU")

    def test_real_region_code_keeps_true_coverage(self) -> None:
        packages = self._packages("EU-31")
        self.assertEqual(self.provider.queries[-1].location_code, "EU-31")
        self.assertEqual(packages[0]["location"], REGION_COVERAGE)

    def test_non_alias_codes_pass_through(self) -> None:
        self.assertEqual(self._packages("TR"), [])
        self.assertEqual(self.provider.queries[-1].location_code, "TR")

    def test_alias_and_region_price_the_same(self) -> None:
        alias_sale = self._packages("EU")[0].get("salePriceMinor")
        region_sale = self._packages("EU-31")[0].get("salePriceMinor")
        self.assertEqual(alias_sale, region_sale)

    def test_aliases_are_two_letters_and_point_at_regions(self) -> None:
        for alias, region in STORE_LOCATION_ALIASES.items():
            self.assertRegex(alias, r"^[A-Z]{2}$")
            self.assertIn("-", region)


if __name__ == "__main__":
    unittest.main()
