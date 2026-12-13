"""A4 follow-up: per-event amount tolerance for linking transactions to recurring events."""
import os
import tempfile
import unittest
from datetime import date, datetime
from unittest import mock

import duckdb
from fastapi import FastAPI
from fastapi.testclient import TestClient

import db
from models.simplefin_dto import SimpleFINAccount, SimpleFINAccountsResponse, SimpleFINTransaction
from repositories import simplefin_repository as sf_repo
from repositories.transaction_reconciliation_repository import _find_matching_recurring_event
from services import simplefin_client, simplefin_sync_service

TODAY = date(2026, 12, 13)
DUE = date(2026, 12, 12)


class ToleranceTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "test.duckdb")
        p = mock.patch.object(db, "DB_FILE", self.path)
        p.start(); self.addCleanup(p.stop)
        db.init_db()

    def sql(self, statement, params=()):
        conn = duckdb.connect(self.path)
        try:
            return conn.execute(statement, params).fetchall()
        finally:
            conn.close()

    def event(self, event_id, name, amount, tolerance_pct, day_of_month=12, active=True):
        self.sql(
            "INSERT INTO recurring_events (id, account_id, name, amount, frequency, day_of_month, "
            "anchor_date, active, allow_consume, amount_tolerance_pct) "
            "VALUES (?, 1, ?, ?, 'monthly', ?, DATE '2026-01-01', ?, TRUE, ?)",
            (event_id, name, amount, day_of_month, active, tolerance_pct),
        )

    def match(self, amount, when=DUE):
        conn = duckdb.connect(self.path)
        try:
            return _find_matching_recurring_event(conn, amount, when)
        finally:
            conn.close()


class MatcherTests(ToleranceTestCase):
    # -75.00 vs -100.00 is 25% off.

    def test_25_pct_off_links_to_30_pct_event(self):
        self.event(1, "KC BPU", -100.00, 30.0)
        self.assertEqual(self.match(-75.00), 1)

    def test_25_pct_off_does_not_link_to_2_pct_event(self):
        self.event(1, "Mortgage", -100.00, 2.0)
        self.assertIsNone(self.match(-75.00))

    def test_25_pct_off_picks_30_pct_event_over_2_pct_event(self):
        self.event(1, "Mortgage", -100.00, 2.0)    # lower id, same amount and day
        self.event(2, "KC BPU", -100.00, 30.0)
        self.assertEqual(self.match(-75.00), 2)

    def test_exact_payment_prefers_closest_amount_over_wide_tolerance(self):
        self.event(1, "KC BPU", -110.00, 30.0)
        self.event(2, "Water", -100.00, 2.0)
        self.assertEqual(self.match(-100.00), 2)
        self.assertEqual(self.match(-112.00), 1)

    def test_default_tolerance_still_2_pct(self):
        self.sql("INSERT INTO recurring_events (id, account_id, name, amount, frequency, day_of_month, "
                 "anchor_date) VALUES (1, 1, 'Phone', -100.00, 'monthly', 12, DATE '2026-01-01')")
        self.assertEqual(self.sql("SELECT amount_tolerance_pct FROM recurring_events"), [(2.0,)])
        self.assertEqual(self.match(-101.50), 1)    # 1.5%
        self.assertIsNone(self.match(-103.00))      # ~2.9%

    def test_null_tolerance_treated_as_2_pct(self):
        self.event(1, "Phone", -100.00, None)
        self.assertEqual(self.match(-101.50), 1)
        self.assertIsNone(self.match(-103.00))

    def test_date_window_unchanged(self):
        self.event(1, "KC BPU", -100.00, 30.0)
        self.assertEqual(self.match(-75.00, date(2026, 12, 17)), 1)    # +5 days
        self.assertIsNone(self.match(-75.00, date(2026, 12, 18)))      # +6 days


class SimpleFINLinkTests(ToleranceTestCase):
    def setUp(self):
        super().setUp()
        conn = duckdb.connect(self.path)
        try:
            sf_repo.set_account_mapping(conn, 1, "ACT-CHK", date(2026, 12, 1), True)
        finally:
            conn.close()

    def sync(self, *transactions):
        account = SimpleFINAccount(
            id="ACT-CHK", name="Joint Checking", org_name="Bank", balance=1000.0,
            available_balance=1000.0, balance_date=datetime(2026, 12, 13, 6),
            transactions=list(transactions),
        )
        response = SimpleFINAccountsResponse(accounts=[account], errors=[])
        with mock.patch.object(simplefin_client, "fetch_accounts", return_value=response):
            return simplefin_sync_service.run_sync(today=TODAY)

    def linked(self, source_id):
        return self.sql("SELECT recurring_event_id FROM transactions WHERE source_id = ?", (source_id,))[0][0]

    def test_synced_25_pct_off_payment_links_to_30_pct_event_not_2_pct(self):
        self.event(1, "Mortgage", -100.00, 2.0)
        self.event(2, "KC BPU", -100.00, 30.0)
        self.sync(SimpleFINTransaction(id="U1", posted=DUE, amount=-75.00, description="KCBPU UTIL"))
        self.assertEqual(self.linked("U1"), 2)

    def test_synced_25_pct_off_payment_not_linked_to_2_pct_event(self):
        self.event(1, "Mortgage", -100.00, 2.0)
        result = self.sync(SimpleFINTransaction(id="U1", posted=DUE, amount=-75.00, description="X"))
        self.assertEqual(result["accounts"][0]["linked_recurring"], 0)
        self.assertIsNone(self.linked("U1"))


class MigrationTests(ToleranceTestCase):
    def rerun_migration_on_pre_column_db(self):
        """Simulate a DB from before the column existed, with events, then init_db()."""
        self.sql("ALTER TABLE recurring_events DROP COLUMN amount_tolerance_pct")
        self.sql(
            "INSERT INTO recurring_events (id, account_id, name, amount, frequency, day_of_month, "
            "anchor_date, active) VALUES "
            "(1, 1, 'KC BPU', -180.00, 'monthly', 20, DATE '2026-01-01', TRUE), "
            "(2, 1, 'KC BPU', -150.00, 'monthly', 20, DATE '2026-01-01', FALSE), "
            "(3, 1, 'Mortgage', -1604.00, 'monthly', 12, DATE '2026-01-01', TRUE)"
        )
        db.init_db()

    def tolerances(self):
        return self.sql("SELECT id, amount_tolerance_pct FROM recurring_events ORDER BY id")

    def test_fresh_db_has_column_default_2(self):
        cols = self.sql("SELECT column_default FROM duckdb_columns() "
                        "WHERE table_name = 'recurring_events' AND column_name = 'amount_tolerance_pct'")
        self.assertEqual(len(cols), 1)
        self.assertIn("2", cols[0][0])

    def test_active_kc_bpu_set_to_30_when_column_added(self):
        self.rerun_migration_on_pre_column_db()
        self.assertEqual(self.tolerances(), [(1, 30.0), (2, 2.0), (3, 2.0)])

    def test_one_time_later_edit_not_overwritten(self):
        self.rerun_migration_on_pre_column_db()
        self.sql("UPDATE recurring_events SET amount_tolerance_pct = 10 WHERE id = 1")
        db.init_db()
        self.assertEqual(self.tolerances(), [(1, 10.0), (2, 2.0), (3, 2.0)])


class ApiTests(ToleranceTestCase):
    def setUp(self):
        super().setUp()
        from routes.recurring import router
        app = FastAPI()
        app.include_router(router)
        self.client = TestClient(app)

    def add(self, **extra):
        payload = {"account_id": 1, "name": "KC BPU", "amount": -180.0, "frequency": "monthly",
                   "day_of_month": 20, "anchor_date": "2026-01-20", **extra}
        return self.client.post("/recurring/add", json=payload)

    def listed(self):
        events = self.client.get("/recurring/list").json()["events"]
        return {e["id"]: e["amount_tolerance_pct"] for e in events}

    def test_add_with_tolerance_shown_in_list(self):
        new_id = self.add(amount_tolerance_pct=30).json()["id"]
        self.assertEqual(self.listed()[new_id], 30.0)

    def test_add_without_tolerance_defaults_to_2(self):
        new_id = self.add().json()["id"]
        self.assertEqual(self.listed()[new_id], 2.0)

    def test_add_rejects_out_of_range_tolerance(self):
        for bad in (-1, 150):
            resp = self.add(amount_tolerance_pct=bad)
            self.assertEqual(resp.status_code, 400)
            self.assertIn("amount_tolerance_pct", resp.json()["detail"])

    def test_edit_keeps_tolerance(self):
        new_id = self.add(amount_tolerance_pct=30).json()["id"]
        resp = self.client.post(f"/recurring/{new_id}/edit", json={
            "account_id": 1, "name": "KC BPU", "amount": -190.0, "frequency": "monthly",
            "day_of_month": 20, "anchor_date": "2026-01-20",
        })
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self.listed()[new_id], 30.0)


if __name__ == "__main__":
    unittest.main()
