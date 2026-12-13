import os
import tempfile
import unittest
from datetime import date, datetime
from unittest import mock

import duckdb

import db
from repositories import accounts_repository
from repositories import simplefin_repository as repo


class InitDbTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "test.duckdb")
        self.errors = []
        for p in (mock.patch.object(db, "DB_FILE", self.path),
                  mock.patch.object(db, "log_error", self.errors.append)):
            p.start(); self.addCleanup(p.stop)

    def test_init_db_three_times_fresh(self):
        for _ in range(3):
            db.init_db()
        self.assertEqual(self.errors, [])

        conn = duckdb.connect(self.path)
        try:
            tables = {r[0] for r in conn.execute("SELECT table_name FROM duckdb_tables()").fetchall()}
            self.assertTrue({"account_balance_snapshots", "sync_runs", "ai_category_suggestions"} <= tables)
            cols = {r[0] for r in conn.execute(
                "SELECT column_name FROM duckdb_columns() WHERE table_name = 'accounts'").fetchall()}
            self.assertTrue({"simplefin_account_id", "sync_start_date", "include_in_safe_to_spend"} <= cols)
            flagged = conn.execute(
                "SELECT id FROM accounts WHERE include_in_safe_to_spend ORDER BY id").fetchall()
            self.assertEqual(flagged, [(1,)])
        finally:
            conn.close()

        # accounts_id_seq still behaves (A0)
        ids = [accounts_repository.get_or_create_account(n)["id"] for n in ("A", "B")]
        self.assertEqual(ids, [2, 3])
        conn = duckdb.connect(self.path)
        try:
            new_flags = conn.execute(
                "SELECT include_in_safe_to_spend FROM accounts WHERE id IN (2, 3)").fetchall()
            self.assertEqual(new_flags, [(False,), (False,)])
        finally:
            conn.close()

    def test_flag_not_reapplied_when_another_account_flagged(self):
        db.init_db()
        accounts_repository.get_or_create_account("Savings")
        conn = duckdb.connect(self.path)
        conn.execute("UPDATE accounts SET include_in_safe_to_spend = (id = 2)")
        conn.close()
        db.init_db()
        conn = duckdb.connect(self.path)
        try:
            flagged = conn.execute("SELECT id FROM accounts WHERE include_in_safe_to_spend").fetchall()
        finally:
            conn.close()
        self.assertEqual(flagged, [(2,)])
        self.assertEqual(self.errors, [])


    def test_unflagging_all_accounts_is_not_undone_by_init_db(self):
        db.init_db()
        conn = duckdb.connect(self.path)
        conn.execute("UPDATE accounts SET include_in_safe_to_spend = FALSE")
        conn.close()
        db.init_db()
        db.init_db()
        conn = duckdb.connect(self.path)
        try:
            flagged = conn.execute("SELECT id FROM accounts WHERE include_in_safe_to_spend").fetchall()
        finally:
            conn.close()
        self.assertEqual(flagged, [])
        self.assertEqual(self.errors, [])

    def test_existing_db_without_column_gets_account_1_flagged(self):
        # Simulate a pre-A1 database: accounts exists, column does not.
        conn = duckdb.connect(self.path)
        conn.execute("CREATE TABLE accounts (id INTEGER PRIMARY KEY, account_name VARCHAR NOT NULL UNIQUE, "
                     "institution VARCHAR, account_type VARCHAR CHECK(account_type IN ('checking','savings','credit')), "
                     "active BOOLEAN DEFAULT TRUE, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)")
        conn.execute("INSERT INTO accounts (id, account_name) VALUES (1, 'Primary Account'), (7, 'Visa')")
        conn.close()
        db.init_db()
        conn = duckdb.connect(self.path)
        try:
            flags = conn.execute(
                "SELECT id, include_in_safe_to_spend FROM accounts ORDER BY id").fetchall()
        finally:
            conn.close()
        self.assertEqual(flags, [(1, True), (7, False)])
        self.assertEqual(self.errors, [])


class SimpleFINRepositoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        path = os.path.join(self.tmp.name, "test.duckdb")
        p = mock.patch.object(db, "DB_FILE", path)
        p.start(); self.addCleanup(p.stop)
        db.init_db()
        self.conn = duckdb.connect(path)
        self.addCleanup(self.conn.close)

    def test_account_mapping_roundtrip(self):
        self.assertIsNone(repo.get_account_by_simplefin_id(self.conn, "ACT-1"))
        repo.set_account_mapping(self.conn, 1, "ACT-1", date(2026, 12, 1), True)
        acct = repo.get_account_by_simplefin_id(self.conn, "ACT-1")
        self.assertEqual(acct["id"], 1)
        self.assertEqual(acct["sync_start_date"], date(2026, 12, 1))
        self.assertTrue(acct["include_in_safe_to_spend"])
        listed = repo.list_accounts_with_mapping(self.conn)
        self.assertEqual(listed[0]["simplefin_account_id"], "ACT-1")

    def test_transaction_exists_by_source_id(self):
        self.conn.execute(
            "INSERT INTO transactions (account_id, date, description, amount, source, source_id) "
            "VALUES (1, DATE '2026-12-01', 'x', -1.0, 'simplefin', 'TRN-1')")
        self.assertTrue(repo.transaction_exists_by_source_id(self.conn, 1, "simplefin", "TRN-1"))
        self.assertFalse(repo.transaction_exists_by_source_id(self.conn, 1, "simplefin", "TRN-2"))
        self.assertFalse(repo.transaction_exists_by_source_id(self.conn, 2, "simplefin", "TRN-1"))

    def test_balance_snapshots_dedupe_and_latest(self):
        d1, d2 = datetime(2026, 12, 10, 12), datetime(2026, 12, 11, 12)
        self.assertTrue(repo.insert_balance_snapshot(self.conn, 1, 100.0, d1, 90.0))
        self.assertFalse(repo.insert_balance_snapshot(self.conn, 1, 999.0, d1))  # duplicate ignored
        self.assertTrue(repo.insert_balance_snapshot(self.conn, 1, 150.0, d2))
        self.assertTrue(repo.insert_balance_snapshot(self.conn, 2, -20.0, d1))
        latest = repo.get_latest_balance_snapshots(self.conn)
        self.assertEqual(latest, {1: (150.0, d2), 2: (-20.0, d1)})

    def test_sync_runs(self):
        self.assertIsNone(repo.get_last_successful_sync(self.conn))
        t = datetime(2026, 12, 12, 8)
        repo.record_sync_run(self.conn, "simplefin", t, datetime(2026, 12, 12, 8, 1), "success", 5, 1, 0)
        repo.record_sync_run(self.conn, "simplefin", t, datetime(2026, 12, 12, 9), "error",
                             error_messages="boom")
        last = repo.get_last_successful_sync(self.conn)
        self.assertEqual(last["status"], "success")
        self.assertEqual(last["inserted_count"], 5)
        with self.assertRaises(duckdb.ConstraintException):
            repo.record_sync_run(self.conn, "simplefin", t, t, "bogus")


if __name__ == "__main__":
    unittest.main()
