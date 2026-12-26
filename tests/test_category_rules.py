"""Category rules respect their optional min/max amount bounds."""
import os
import tempfile
import unittest
from datetime import date
from unittest import mock

import duckdb

import db
from repositories.category_rules_repository import (
    add_category_rule,
    get_all_category_rules,
    get_rule_by_id,
)
from services import transaction_service
from services.category_rule_engine import evaluate_category


def rule(pattern, category, min_amount=None, max_amount=None):
    return {"pattern": pattern, "category": category,
            "min_amount": min_amount, "max_amount": max_amount}


class EvaluateCategoryTests(unittest.TestCase):
    RULES = [rule("CASEYS", "Gas", 40, 60), rule("CASEYS", "Restaurant")]

    def test_range_uses_size_of_amount_and_is_inclusive(self):
        for amount in (-40, -52.06, -60, 45):
            self.assertEqual(evaluate_category("Caseys #12", self.RULES, amount), "Gas")

    def test_outside_range_falls_through_to_next_rule(self):
        for amount in (-11, -39.99, -60.01):
            self.assertEqual(evaluate_category("CASEYS #12", self.RULES, amount), "Restaurant")

    def test_first_match_still_wins(self):
        self.assertEqual(evaluate_category("CASEYS", self.RULES[::-1], -50), "Restaurant")

    def test_one_sided_bounds(self):
        self.assertIsNone(evaluate_category("QT 194", [rule("QT", "Gas", min_amount=40)], -5))
        self.assertEqual(evaluate_category("QT 194", [rule("QT", "Gas", min_amount=40)], -90), "Gas")
        self.assertEqual(evaluate_category("QT 194", [rule("QT", "Snacks", max_amount=10)], -5), "Snacks")
        self.assertIsNone(evaluate_category("QT 194", [rule("QT", "Snacks", max_amount=10)], -50))

    def test_unknown_amount_skips_bounded_rules_only(self):
        self.assertEqual(evaluate_category("CASEYS", self.RULES), "Restaurant")

    def test_rules_without_bound_keys_still_work(self):
        self.assertEqual(evaluate_category("ALDI 5", [{"pattern": "aldi", "category": "Groceries"}], -5),
                         "Groceries")


class RuleAmountDbTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "test.duckdb")
        p = mock.patch.object(db, "DB_FILE", self.path)
        p.start(); self.addCleanup(p.stop)
        db.init_db()

    def add_rules(self):
        conn = duckdb.connect(self.path)
        try:
            # Catch-all first (lower id), as in real use.
            add_category_rule(conn, "CASEYS", "Restaurant")
            add_category_rule(conn, "CASEYS", "Gas", 40, 60)
        finally:
            conn.close()

    def add_txn(self, amount):
        transaction_service.add_transaction(
            date=date(2026, 12, 6), description="CASEYS #12", amount=amount, account_id=1)

    def categories(self):
        conn = duckdb.connect(self.path)
        try:
            return dict(conn.execute("SELECT amount, category FROM transactions").fetchall())
        finally:
            conn.close()

    def test_repository_returns_bounded_rules_first(self):
        self.add_rules()
        conn = duckdb.connect(self.path)
        try:
            rules = get_all_category_rules(conn)
            self.assertEqual([(r["min_amount"], r["max_amount"]) for r in rules], [(40.0, 60.0), (None, None)])
            self.assertEqual(get_rule_by_id(conn, rules[0]["id"]), rules[0])
        finally:
            conn.close()

    def test_new_transactions_use_bounds(self):
        self.add_rules()
        self.add_txn(-44.20)
        self.add_txn(-9.50)
        self.assertEqual(self.categories(), {-44.20: "Gas", -9.50: "Restaurant"})

    def test_reclassify_all_uses_bounds(self):
        self.add_txn(-44.20)
        self.add_txn(-9.50)
        self.assertEqual(self.categories(), {-44.20: None, -9.50: None})
        self.add_rules()
        self.assertEqual(transaction_service.reclassify_all_transactions(), 2)
        self.assertEqual(self.categories(), {-44.20: "Gas", -9.50: "Restaurant"})

    def test_apply_rules_to_one_transaction_uses_bounds(self):
        self.add_txn(-44.20)
        self.add_rules()
        conn = duckdb.connect(self.path)
        txn_id = conn.execute("SELECT id FROM transactions").fetchone()[0]
        conn.close()
        transaction_service.apply_category_rules_to_transaction(txn_id)
        self.assertEqual(self.categories(), {-44.20: "Gas"})


if __name__ == "__main__":
    unittest.main()
