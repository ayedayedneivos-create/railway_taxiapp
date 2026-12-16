"""Tests de non-régression pour l'Audit 6 (énumérations, marque, invariants, routes, OpenAPI, modularité)."""
import pathlib
import re
from unittest import mock

import mongomock
from django.test import SimpleTestCase
from django.urls import resolve
from rest_framework.test import APIClient

import backoffice.views as bo_views
from domain import enums, invariants
from domain.services import dispatch_service, fcm_service, scheduled_ride_service


class Audit6ReadabilityTests(SimpleTestCase):
    def test_lis02_canonical_enums_and_helpers(self):
        self.assertEqual(enums.UserRole.DRIVER, "driver")
        self.assertEqual(enums.UserRole.PASSENGER, "passenger")
        self.assertTrue(enums.is_account_active("active"))
        self.assertTrue(enums.is_account_active("ACTIF"))
        self.assertFalse(enums.is_account_active("suspended"))
        self.assertTrue(enums.is_account_blocked("suspended"))
        self.assertTrue(enums.is_account_blocked("deleted"))
        self.assertEqual(enums.account_status_to_compliance("suspended"), enums.DriverComplianceStatus.SUSPENDU)
        self.assertEqual(enums.account_status_to_compliance("deleted"), enums.DriverComplianceStatus.DESACTIVE)
        self.assertEqual(enums.account_status_to_compliance("active"), enums.DriverComplianceStatus.ACTIF)

    def test_lis04_service_status_exposes_official_brand(self):
        client = APIClient()
        resp = client.get("/api/v1/service/status")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data["brand"], invariants.BRAND_NAME)
        self.assertEqual(resp.data["brand"], "Koursa")
        self.assertEqual(resp.data["hours"], invariants.SERVICE_HOURS_DISPLAY)

    def test_lis08_backoffice_views_is_domain_package(self):
        pkg_path = pathlib.Path(bo_views.__file__)
        self.assertEqual(pkg_path.name, "__init__.py")
        for sub in ("common.py", "auth.py", "dashboard.py", "drivers.py", "passengers.py", "rides.py", "tickets.py", "supervision.py", "settings_views.py"):
            self.assertTrue((pkg_path.parent / sub).is_file(), f"Sous-module manquant : {sub}")
        self.assertTrue(callable(bo_views.rides_view))
        self.assertTrue(callable(bo_views.export_rides_csv_view))

    def test_lis09_all_invariants_constants_are_used_in_backend(self):
        backend_root = pathlib.Path(__file__).resolve().parents[1]
        inv_path = backend_root / "domain" / "invariants.py"
        consts = re.findall(r"^([A-Z][A-Z0-9_]+)\s*=", inv_path.read_text(encoding="utf-8"), re.M)
        corpus = "\n".join(
            p.read_text(encoding="utf-8", errors="ignore")
            for p in backend_root.rglob("*.py")
            if p != inv_path and "tests" not in p.parts
        )
        # Constantes d'identité ou de groupe documentées/exposées tolérées via enums/settings
        allowed_exported = {"BRAND_DISPLAY_NAME", "RIDE_TERMINAL_STATUSES", "SCHEDULED_TERMINAL_STATUSES"}
        unused = [c for c in consts if c not in allowed_exported and not re.search(rf"\b{re.escape(c)}\b", corpus)]
        self.assertEqual(unused, [], f"Constantes inutilisées dans invariants.py : {unused}")

    def test_lis11_openapi_contract_matches_django_urls(self):
        repo_root = pathlib.Path(__file__).resolve().parents[2]
        spec_path = repo_root / "docs" / "contracts" / "openapi.yaml"
        self.assertTrue(spec_path.is_file(), "docs/contracts/openapi.yaml absent")
        text = spec_path.read_text(encoding="utf-8")
        paths = re.findall(r"^  (/[^:\s]+):\s*$", text, re.M)
        self.assertGreaterEqual(len(paths), 45)
        for p in paths:
            sample = re.sub(r"\{doc_id\}", "1", p)
            sample = re.sub(r"\{[^}]+\}", "sample-id", sample)
            resolved = resolve(f"/api/v1{sample}")
            self.assertIsNotNone(resolved.func)
            resolved_slash = resolve(f"/api/v1{sample}/")
            self.assertIsNotNone(resolved_slash.func)

    def test_lis12_no_print_statements_in_backend_runtime(self):
        backend_root = pathlib.Path(__file__).resolve().parents[1]
        hits = []
        for p in backend_root.rglob("*.py"):
            rel = p.relative_to(backend_root)
            if rel.parts[0] == "tests" or "management" in rel.parts or "migrations" in rel.parts:
                continue
            for idx, line in enumerate(p.read_text(encoding="utf-8", errors="ignore").splitlines(), 1):
                if re.search(r"\bprint\s*\(", line) and not line.strip().startswith("#"):
                    hits.append(f"{rel}:{idx}")
        self.assertEqual(hits, [], f"print() détecté dans le code runtime : {hits}")

    def test_lis13_reports_endpoint_accepts_without_and_with_trailing_slash(self):
        match_no_slash = resolve("/api/v1/reports")
        match_slash = resolve("/api/v1/reports/")
        self.assertEqual(match_no_slash.func.view_class, match_slash.func.view_class)
        # Vérifier aussi qu'un appel non authentifié répond 401 (jamais 404)
        client = APIClient()
        self.assertEqual(client.post("/api/v1/reports", {}, format="json").status_code, 401)
        self.assertEqual(client.post("/api/v1/reports/", {}, format="json").status_code, 401)

    def test_lis15_dispatch_run_cycle_supports_explicit_db_injection_without_orig_hack(self):
        self.assertFalse(hasattr(dispatch_service, "_orig_get_db"))
        fake_db = mongomock.MongoClient().test_lis15
        with mock.patch.object(scheduled_ride_service, "get_db", return_value=fake_db), \
             mock.patch.object(fcm_service, "get_db", return_value=fake_db):
            counters = dispatch_service.run_cycle(use_lock=True, db=fake_db)
        self.assertIn("searches_expired", counters)
        self.assertIn("offers_expired", counters)
        self.assertIn("outbox_processed", counters)
