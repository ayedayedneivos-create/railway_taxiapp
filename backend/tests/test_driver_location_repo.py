"""Ordre des positions chauffeur au niveau repository, sur MongoDB simulée (mongomock). opusplan A5."""
from datetime import datetime, timedelta, timezone
from unittest import TestCase, mock

import mongomock
from bson import ObjectId

from persistence.repositories import accounts_repo

NOW = datetime(2026, 11, 18, 12, 0, 0, tzinfo=timezone.utc)


class DriverLocationOrderingTests(TestCase):
    def setUp(self):
        self.db = mongomock.MongoClient().taxim_test
        self.user_id = ObjectId()
        self.db.driver_profiles.insert_one({"user_id": self.user_id, "availability": "DISPONIBLE"})
        patcher = mock.patch.object(accounts_repo, "get_db", return_value=self.db)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _send(self, lon, captured_at, seq=0):
        return accounts_repo.update_driver_location(
            str(self.user_id), lon, 35.778, 10.0, captured_at, seq, "sess")

    def test_first_fix_is_accepted_and_stored(self):
        self.assertTrue(self._send(10.826, NOW))
        profile = self.db.driver_profiles.find_one({"user_id": self.user_id})
        self.assertEqual(profile["last_location"]["coordinates"], [10.826, 35.778])
        self.assertEqual(self.db.driver_locations.count_documents({}), 1)

    def test_newer_fix_replaces_older(self):
        self._send(10.826, NOW)
        self.assertTrue(self._send(10.900, NOW + timedelta(seconds=10)))
        profile = self.db.driver_profiles.find_one({"user_id": self.user_id})
        self.assertEqual(profile["last_location"]["coordinates"][0], 10.900)

    def test_out_of_order_fix_is_ignored_and_not_traced(self):
        self._send(10.900, NOW)
        self.assertFalse(self._send(10.826, NOW - timedelta(seconds=10)))
        profile = self.db.driver_profiles.find_one({"user_id": self.user_id})
        self.assertEqual(profile["last_location"]["coordinates"][0], 10.900)
        self.assertEqual(self.db.driver_locations.count_documents({}), 1)

    def test_missing_profile_is_reported_as_not_accepted(self):
        accepted = accounts_repo.update_driver_location(
            str(ObjectId()), 10.8, 35.7, 10.0, NOW, 0, "s")
        self.assertFalse(accepted)
