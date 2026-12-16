"""Champs d'origine transmis par le mobile : place_id et horodatage de la position (nettoyage strict)."""
import time
from datetime import datetime

from django.test import SimpleTestCase

from persistence.repositories.rides_repo import _clean_captured_at, _clean_place_id


class CleanPlaceIdTests(SimpleTestCase):
    def test_valid_place_id_is_kept(self):
        self.assertEqual(_clean_place_id("ChIJabc123"), "ChIJabc123")

    def test_absent_or_invalid_gives_none(self):
        for bad in (None, "", "   ", 123, {"a": 1}, "x" * 301):
            self.assertIsNone(_clean_place_id(bad))


class CleanCapturedAtTests(SimpleTestCase):
    def test_recent_epoch_ms_is_converted(self):
        out = _clean_captured_at(int(time.time() * 1000) - 5000)
        self.assertIsInstance(out, datetime)
        self.assertIsNotNone(out.tzinfo)

    def test_absent_or_nonsense_gives_none(self):
        future = int((time.time() + 3600) * 1000)
        for bad in (None, "now", True, 0, -1, 1e30, future):
            self.assertIsNone(_clean_captured_at(bad))
