"""Validation des positions chauffeur (domain/services/location_service.py) — opusplan A5/BE-1. Sans base de données."""
from datetime import datetime, timedelta, timezone
from unittest import TestCase

from domain.exceptions import (
    FutureLocationFix, ImpreciseLocationFix, InvalidLocationPayload, StaleLocationFix,
)
from domain.services.location_service import parse_driver_fix

NOW = datetime(2026, 11, 18, 12, 0, 0, tzinfo=timezone.utc)


def payload(**overrides):
    base = {
        "lon": 10.826,
        "lat": 35.778,
        "precision_m": 12,
        "captured_at": (NOW - timedelta(seconds=5)).isoformat().replace("+00:00", "Z"),
        "sequence": 7,
        "device_session_id": "abc",
    }
    base.update(overrides)
    return base


class ParseDriverFixTests(TestCase):
    def test_accepts_fresh_accurate_fix(self):
        fix = parse_driver_fix(payload(), now=NOW)
        self.assertEqual(fix["lon"], 10.826)
        self.assertEqual(fix["lat"], 35.778)
        self.assertEqual(fix["precision_m"], 12.0)
        self.assertEqual(fix["sequence"], 7)
        self.assertEqual(fix["captured_at"].tzinfo, timezone.utc)

    def test_accepts_geojson_coordinates_and_accuracy_alias(self):
        data = {"coordinates": {"type": "Point", "coordinates": [10.826, 35.778]},
                "accuracy": 20, "captured_at": payload()["captured_at"]}
        fix = parse_driver_fix(data, now=NOW)
        self.assertEqual((fix["lon"], fix["lat"]), (10.826, 35.778))
        self.assertEqual(fix["precision_m"], 20.0)

    def test_accepts_flat_array_coordinates(self):
        data = payload()
        del data["lon"], data["lat"]
        data["coordinates"] = [10.826, 35.778]
        fix = parse_driver_fix(data, now=NOW)
        self.assertEqual((fix["lon"], fix["lat"]), (10.826, 35.778))

    def test_rejects_missing_precision(self):
        data = payload()
        del data["precision_m"]
        with self.assertRaises(InvalidLocationPayload):
            parse_driver_fix(data, now=NOW)

    def test_rejects_imprecise_fix(self):
        with self.assertRaises(ImpreciseLocationFix):
            parse_driver_fix(payload(precision_m=150), now=NOW)

    def test_rejects_stale_fix(self):
        old = (NOW - timedelta(seconds=60)).isoformat()
        with self.assertRaises(StaleLocationFix):
            parse_driver_fix(payload(captured_at=old), now=NOW)

    def test_rejects_future_fix_beyond_skew(self):
        future = (NOW + timedelta(seconds=60)).isoformat()
        with self.assertRaises(FutureLocationFix):
            parse_driver_fix(payload(captured_at=future), now=NOW)

    def test_requires_capture_time(self):
        data = payload()
        del data["captured_at"]
        with self.assertRaises(InvalidLocationPayload):
            parse_driver_fix(data, now=NOW)

    def test_rejects_out_of_range_coordinates(self):
        with self.assertRaises(InvalidLocationPayload):
            parse_driver_fix(payload(lat=95), now=NOW)

    def test_rejects_null_island(self):
        with self.assertRaises(InvalidLocationPayload):
            parse_driver_fix(payload(lon=0, lat=0), now=NOW)

    def test_rejects_non_numeric_coordinates(self):
        with self.assertRaises(InvalidLocationPayload):
            parse_driver_fix(payload(lon="abc"), now=NOW)

    def test_naive_timestamp_is_taken_as_utc(self):
        naive = (NOW - timedelta(seconds=5)).replace(tzinfo=None).isoformat()
        fix = parse_driver_fix(payload(captured_at=naive), now=NOW)
        self.assertEqual(fix["captured_at"], NOW - timedelta(seconds=5))
