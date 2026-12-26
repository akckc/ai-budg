"""Category rules respect their optional min/max amount."""
import os
import tempfile
import unittest
from datetime import date
from unittest import mock

import duckdb
from fastapi import FastAPI
from fastapi.testclient import TestClient

import db
from repositories.category_rules_repository import get_all_category_rules
from services import transaction_service
from services.category_rule_engine import evaluate_category

GAS = {"pattern": "CASEYS", "category": "Gas", "min_amount": 40.0, "max_amount": 60.0}
FOOD = {"pattern": "CASEYS", "category": "Restaurant", "min_amount": None, "max_amount": None}


class EvaluateAmountTests(unittest.TestCase):
    def test_limits_are_inclusive_and_ignore_sign(self):
        for amount, expected in [(-39.99, None), (-40.0, "Gas"), (-50.0, "Gas"), (50.0, "Gas"),
                                 (-60.0, "Gas"), (-60.01, None), (None, None)]:
            with self.subTest(amount=amount):
                self.assertEqual(evaluate_category("CASEYS #1", [GAS], amount), expected)

    def test_one_sided_limits(self):
        low = {"pattern": "QT", "category": "Gas", "min_amount": 40.0, "max_amount": None}
        high = {"pattern": "QT", "category": "Restaurant", "min_amount": None, "max_amount": 20.0}
        self.assertEqual(evaluate_category("QT 1", [low, high], -99.0), "Gas")
        self.assertEqual(evaluate_category("QT 1", [low, high], -5.0), "Restaurant")
        self.assertIsNone(evaluate_category("QT 1", [low, high], -30.0))

    def test_out_of_range_falls_through_and_unlimited_needs_no_amount(self):
        self.assertEqual(evaluate_category("CASEYS #1", [GAS, FOOD], -5.0), "Restaurant")
        self.assertEqual(evaluate_category("CASEYS #1", [FOOD]), "Restaurant")


class RulesInDatabaseTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "test.duckdb")
        p = mock.patch.object(db, "DB_FILE", self.path)
        p.start(); self.addCleanup(p.stop)
        db.init_db()
        from routes.rules import router
        app = FastAPI()
        app.include_router(router)
        client = TestClient(app)
        # Catch-all first (lower id), as in real use; limits sent as strings like the page does.
        for rule in ({"pattern": "CASEYS", "category": "Restaurant"},
                     {"pattern": "COSTCO GAS", "category": "Gas"},
                     {"pattern": "CASEYS", "category": "Gas", "min_amount": "40", "max_amount": "60"}):
            self.assertEqual(client.post("/rules/add", json=rule).status_code, 200)

    def query(self, sql):
        conn = duckdb.connect(self.path)
        try:
            return conn.execute(sql).fetchall()
        finally:
            conn.close()

    def add(self, description, amount, category=None):
        transaction_service.add_transaction(
            date=date(2026, 1, 1), description=description, amount=amount,
            category=category, account_id=1)

    def test_amount_limited_rules_come_first_then_id_order(self):
        conn = duckdb.connect(self.path)
        try:
            rules = get_all_category_rules(conn)
        finally:
            conn.close()
        self.assertEqual([(r["pattern"], r["category"]) for r in rules],
                         [("CASEYS", "Gas"), ("CASEYS", "Restaurant"), ("COSTCO GAS", "Gas")])

    def test_new_transactions(self):
        self.add("CASEYS #1", -45.0)
        self.add("CASEYS #1", -5.0)
        self.assertEqual(self.query("SELECT amount, category FROM transactions ORDER BY amount"),
                         [(-45.0, "Gas"), (-5.0, "Restaurant")])

    def test_reclassify_all_and_single(self):
        self.add("CASEYS #1", -45.0, category="Restaurant")
        self.add("CASEYS #1", -5.0, category="Gas")
        transaction_service.reclassify_all_transactions()
        expected = [(-45.0, "Gas"), (-5.0, "Restaurant")]
        sql = "SELECT amount, category FROM transactions ORDER BY amount"
        self.assertEqual(self.query(sql), expected)

        self.query("UPDATE transactions SET category = 'Other'")
        for (tx_id,) in self.query("SELECT id FROM transactions"):
            transaction_service.apply_category_rules_to_transaction(tx_id)
        self.assertEqual(self.query(sql), expected)


if __name__ == "__main__":
    unittest.main()
