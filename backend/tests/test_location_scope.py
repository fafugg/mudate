"""Location migration, scope validation and session-safe geocoding."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi import BackgroundTasks, HTTPException
from pydantic import ValidationError

import geocoder
import geocoding_tasks
import location_migration
import main
from scrapers.persistence import persist_listings
from location_scope import coordinate_status, resolve_scope
from schemas import CountryRequest, CreateSessionRequest


def db_fixture():
    return {
        "users": {"facu": {"country": "Argentina", "sessions": {
            "s": {"id": "s", "label": "Test", "province": "Buenos Aires", "created_at": "2026-01-01",
                  "search_sources": [], "house_ids": ["good", "bad"]},
        }}},
        "houses": {
            "good": {"internal_id": "good", "address": "Test 100", "province": "Buenos Aires", "lat": -34.48, "lng": -58.51},
            "bad": {"internal_id": "bad", "address": "Test 100", "province": "Buenos Aires", "lat": -31.4, "lng": -64.2},
        },
    }


class BoundaryTests(unittest.TestCase):
    def test_province_boundary_and_caba_are_distinct(self):
        self.assertEqual(coordinate_status(-34.48, -58.51, "Argentina", "Buenos Aires"), "verified")
        self.assertEqual(coordinate_status(-31.4, -64.2, "Argentina", "Buenos Aires"), "outside")
        self.assertEqual(coordinate_status(-34.603, -58.38, "Argentina", "Buenos Aires"), "outside")
        self.assertEqual(coordinate_status(-34.603, -58.38, "Argentina", "CABA"), "verified")

    def test_unknown_scope_is_not_guessed(self):
        self.assertIsNone(resolve_scope("Uruguay", "Buenos Aires"))
        self.assertIsNone(resolve_scope("Argentina", "Provincia desconocida"))
        self.assertEqual(coordinate_status(-34.48, -58.51, "Uruguay", "Buenos Aires"), "unverified")

    def test_required_input_rejects_empty_and_whitespace(self):
        for value in ("", "   "):
            with self.assertRaises(ValidationError):
                CountryRequest(country=value)
            with self.assertRaises(ValidationError):
                CreateSessionRequest(search_sources=[], province=value)
        self.assertEqual(CountryRequest(country="  Argentina  ").country, "Argentina")


class MigrationTests(unittest.TestCase):
    def test_backfill_updates_all_houses_once_and_only_facu_user(self):
        db = {"users": {"facu": {"sessions": {"one": {"province": "Córdoba"}}},
                        "otro": {"country": "Uruguay", "sessions": {}}},
              "houses": {"a": {"province": "Córdoba", "lat": 1}, "orphan": {"notes": "keep"}}}
        self.assertTrue(location_migration.apply_location_backfill(db))
        self.assertEqual(db["users"]["facu"]["country"], "Argentina")
        self.assertEqual(db["users"]["facu"]["sessions"]["one"]["province"], "Buenos Aires")
        self.assertEqual([h["province"] for h in db["houses"].values()], ["Buenos Aires", "Buenos Aires"])
        self.assertEqual(db["users"]["otro"]["country"], "Uruguay")
        self.assertEqual(db["houses"]["a"]["lat"], 1)
        db["houses"]["a"]["province"] = "Córdoba"
        self.assertFalse(location_migration.apply_location_backfill(db))
        self.assertEqual(db["houses"]["a"]["province"], "Córdoba")

    def test_backup_is_created_before_backfill(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "db.json"
            original = {"users": {"facu": {"sessions": {}}}, "houses": {"a": {"lat": 12}}}
            path.write_text(json.dumps(original))

            def read():
                return json.loads(path.read_text())

            def update(fn):
                db = read()
                fn(db)
                path.write_text(json.dumps(db))

            with patch.object(location_migration, "DB_PATH", str(path)), \
                 patch.object(location_migration, "read_db", side_effect=read), \
                 patch.object(location_migration, "atomic_update", side_effect=update):
                self.assertTrue(location_migration.migrate_location_fields())
                self.assertFalse(location_migration.migrate_location_fields())
            backups = list(Path(directory).glob("db.json.before-location-backfill-*.json"))
            self.assertEqual(len(backups), 1)
            self.assertEqual(json.loads(backups[0].read_text()), original)
            self.assertEqual(read()["houses"]["a"]["province"], "Buenos Aires")

    def test_new_database_is_marked_before_future_users_and_houses(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "db.json"

            def read():
                return json.loads(path.read_text()) if path.exists() else {"users": {}, "houses": {}}

            def update(fn):
                db = read()
                fn(db)
                path.write_text(json.dumps(db))

            with patch.object(location_migration, "DB_PATH", str(path)), \
                 patch.object(location_migration, "read_db", side_effect=read), \
                 patch.object(location_migration, "atomic_update", side_effect=update):
                self.assertTrue(location_migration.migrate_location_fields())
                db = read()
                db["users"]["facu"] = {"country": "Uruguay", "sessions": {}}
                db["houses"]["later"] = {"province": "Córdoba"}
                path.write_text(json.dumps(db))
                self.assertFalse(location_migration.migrate_location_fields())
            self.assertEqual(read()["users"]["facu"]["country"], "Uruguay")
            self.assertEqual(read()["houses"]["later"]["province"], "Córdoba")
            self.assertEqual(list(Path(directory).glob("db.json.before-location-backfill-*.json")), [])


class ApiAndGeocoderTests(unittest.IsolatedAsyncioTestCase):
    async def test_session_hides_wrong_pin_but_all_view_does_not(self):
        db = db_fixture()
        with patch.object(main, "read_db", return_value=db):
            session = await main.get_session("facu", "s")
            all_houses = await main.get_all_houses("facu")
        session_houses = {h["internal_id"]: h for h in session["houses"]}
        aggregate = {h["internal_id"]: h for h in all_houses["houses"]}
        self.assertEqual(session_houses["good"]["lat"], -34.48)
        self.assertIsNone(session_houses["bad"]["lat"])
        self.assertEqual(session_houses["bad"]["geocode_scope_status"], "outside")
        self.assertEqual(aggregate["bad"]["lat"], -31.4)
        self.assertEqual(aggregate["bad"]["geocode_scope_status"], "outside")
        self.assertEqual(db["houses"]["bad"]["lat"], -31.4)

    async def test_user_country_is_persisted_before_first_session(self):
        db = {"users": {}, "houses": {}}
        with patch.object(main, "atomic_update", side_effect=lambda fn: fn(db)):
            await main.create_user("Ana", CountryRequest(country=" Argentina "))
            self.assertEqual(db["users"]["ana"], {"country": "Argentina", "sessions": {}})
            with self.assertRaises(HTTPException) as error:
                await main.create_user("ana", CountryRequest(country="Argentina"))
            self.assertEqual(error.exception.status_code, 409)

    async def test_new_session_persists_required_province(self):
        db = {"users": {"ana": {"country": "Argentina", "sessions": {}}}, "houses": {}}
        body = CreateSessionRequest(search_sources=[{"engine": "remax", "filter": "/test"}], province=" Buenos Aires ")
        with patch.object(main, "atomic_update", side_effect=lambda fn: fn(db)):
            session = await main.create_session("ana", body)
        self.assertEqual(session["province"], "Buenos Aires")
        self.assertEqual(db["users"]["ana"]["sessions"][session["id"]]["province"], "Buenos Aires")

    async def test_new_house_inherits_its_search_province(self):
        session = {"id": "s", "province": "Córdoba", "search_sources": [{"engine": "remax"}], "house_ids": []}
        db = {"users": {"ana": {"country": "Argentina", "sessions": {"s": session}}}, "houses": {}}
        listing = {"url": "https://example.test/a", "search_engine_id": "a", "search_engine": "remax"}
        with patch("scrapers.persistence.atomic_update", side_effect=lambda fn: fn(db)):
            persist_listings([listing], session, "ana")
        self.assertEqual(next(iter(db["houses"].values()))["province"], "Córdoba")

    async def test_missing_and_unsupported_scope_block_geocoding(self):
        db = db_fixture()
        db["users"]["facu"]["sessions"]["s"]["province"] = ""
        with patch.object(main, "read_db", return_value=db):
            with self.assertRaises(HTTPException):
                await main.geocode_session("facu", "s", BackgroundTasks())
        db["users"]["facu"]["country"] = "Uruguay"
        db["users"]["facu"]["sessions"]["s"]["province"] = "Buenos Aires"
        with patch.object(main, "read_db", return_value=db):
            with self.assertRaises(HTTPException):
                await main.geocode_session("facu", "s", BackgroundTasks())

    async def test_cache_is_partitioned_by_country_and_province(self):
        cache = {}
        geocoder._inflight.clear()

        async def fetch(address, country, province):
            if province == "Buenos Aires":
                return geocoder.GeocodeResult(-34.48, -58.51, "georef", "aproximada")
            return geocoder.GeocodeResult(-31.4, -64.2, "georef", "aproximada")

        provider = AsyncMock(side_effect=fetch)
        with patch.object(geocoder, "_geocache", cache), patch.object(geocoder, "_georef", provider):
            ba = await geocoder.geocode("Test 100", "Argentina", "Buenos Aires")
            cordoba = await geocoder.geocode("Test 100", "Argentina", "Córdoba")
            again = await geocoder.geocode("Test 100", "Argentina", "Buenos Aires")
        self.assertEqual(provider.await_count, 2)
        self.assertEqual(ba, again)
        self.assertNotEqual(ba.lat, cordoba.lat)
        self.assertEqual(len(cache), 2)

    async def test_provider_is_constrained_even_when_address_has_no_province(self):
        wrong = {"calle": {"nombre": "TEST"}, "altura": {"valor": 100},
                 "provincia": {"nombre": "Córdoba"}, "ubicacion": {"lat": -31.4, "lon": -64.2}}
        request = AsyncMock(return_value={"direcciones": [wrong]})
        with patch.object(geocoder, "_request", request):
            result = await geocoder._georef("Test 100", "Argentina", "Buenos Aires")
        self.assertIsNone(result)
        self.assertEqual(request.call_args.args[2]["provincia"], "Buenos Aires")

    async def test_scope_supplies_province_for_address_without_locality(self):
        valid = {"calle": {"nombre": "TEST"}, "altura": {"valor": 100},
                 "provincia": {"nombre": "Buenos Aires"}, "ubicacion": {"lat": -34.48, "lon": -58.51}}
        request = AsyncMock(return_value={"direcciones": [valid]})
        with patch.object(geocoder, "_request", request):
            result = await geocoder._georef("Test 100", "Argentina", "Buenos Aires")
        self.assertEqual(result.lat, -34.48)
        self.assertEqual(request.call_args.args[2]["provincia"], "Buenos Aires")

    async def test_unsupported_country_never_queries_argentine_provider(self):
        provider = AsyncMock()
        with patch.object(geocoder, "_georef", provider):
            result = await geocoder.geocode("Test 100", "Uruguay", "Buenos Aires")
        self.assertTrue(result.temporary_error)
        provider.assert_not_awaited()

    async def test_old_address_only_cache_does_not_bypass_scope(self):
        legacy = {geocoder._clean("Test 100").lower(): [-31.4, -64.2]}
        fetch = AsyncMock(return_value=geocoder.GeocodeResult(-34.48, -58.51, "georef", "aproximada"))
        with patch.object(geocoder, "_geocache", legacy), patch.object(geocoder, "_georef", fetch):
            result = await geocoder.geocode("Test 100", "Argentina", "Buenos Aires")
        self.assertEqual(result.lat, -34.48)
        fetch.assert_awaited_once()

    async def test_invalid_cached_coordinates_are_rechecked(self):
        key = geocoder._geocache_key("Test 100", "Argentina", "Buenos Aires")
        cache = {key: {"lat": -31.4, "lng": -64.2, "provider": "georef"}}
        fetch = AsyncMock(return_value=geocoder.GeocodeResult(-34.48, -58.51, "georef", "aproximada"))
        with patch.object(geocoder, "_geocache", cache), patch.object(geocoder, "_georef", fetch):
            result = await geocoder.geocode("Test 100", "Argentina", "Buenos Aires")
        self.assertEqual(result.lat, -34.48)
        fetch.assert_awaited_once()

    async def test_province_change_during_run_discards_result(self):
        db = db_fixture()
        db["houses"]["bad"]["lat"] = db["houses"]["bad"]["lng"] = None
        runs = {"r": {"status": "running"}}

        async def lookup(address, country, province, force=False, *, run_context=None):
            db["users"]["facu"]["sessions"]["s"]["province"] = "Córdoba"
            return geocoder.GeocodeResult(-34.48, -58.51, "georef", "aproximada")

        with patch.object(geocoding_tasks, "read_db", return_value=db), \
             patch.object(geocoding_tasks, "atomic_update", side_effect=lambda fn: fn(db)), \
             patch.object(geocoding_tasks, "save_geocache"), \
             patch.object(geocoding_tasks, "geocode", side_effect=lookup):
            await geocoding_tasks.run_geocode(["bad"], "r", runs, country="Argentina", province="Buenos Aires", username="facu", session_id="s")
        self.assertIsNone(db["houses"]["bad"]["lat"])
        self.assertEqual(runs["r"]["updated_houses"], [])

    async def test_failed_repair_keeps_original_coordinates_but_hides_session_delta(self):
        db = db_fixture()
        runs = {"r": {"status": "running"}}
        with patch.object(geocoding_tasks, "read_db", return_value=db), \
             patch.object(geocoding_tasks, "atomic_update", side_effect=lambda fn: fn(db)), \
             patch.object(geocoding_tasks, "save_geocache"), \
             patch.object(geocoding_tasks, "geocode", AsyncMock(return_value=geocoder.GeocodeResult())):
            await geocoding_tasks.run_geocode(["bad"], "r", runs, country="Argentina", province="Buenos Aires", username="facu", session_id="s")
        self.assertEqual(db["houses"]["bad"]["lat"], -31.4)
        self.assertIsNone(runs["r"]["updated_houses"][0]["lat"])
        self.assertEqual(runs["r"]["updated_houses"][0]["geocode_scope_status"], "outside")

    async def test_successful_repair_replaces_only_the_wrong_coordinates(self):
        db = db_fixture()
        runs = {"r": {"status": "running"}}
        result = geocoder.GeocodeResult(-34.48, -58.51, "georef", "aproximada")
        with patch.object(geocoding_tasks, "read_db", return_value=db), \
             patch.object(geocoding_tasks, "atomic_update", side_effect=lambda fn: fn(db)), \
             patch.object(geocoding_tasks, "save_geocache"), \
             patch.object(geocoding_tasks, "geocode", AsyncMock(return_value=result)):
            await geocoding_tasks.run_geocode(["bad"], "r", runs, country="Argentina", province="Buenos Aires", username="facu", session_id="s")
        self.assertEqual(db["houses"]["bad"]["lat"], -34.48)
        self.assertEqual(runs["r"]["updated_houses"][0]["geocode_scope_status"], "verified")


if __name__ == "__main__":
    unittest.main()
