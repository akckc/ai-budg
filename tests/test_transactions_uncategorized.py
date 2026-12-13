"""GET /transactions?uncategorized=true (and the matching export / digest link)."""
import csv
import io
import os
import tempfile
import unittest
from datetime import date
from unittest import mock

import duckdb
from fastapi import FastAPI
from fastapi.testclient import TestClient

import db
from repositories import digest_repository
from repositories.accounts_repository import create_account

ROWS = [
    # (account_id, date, description, category)
    (1, date(2026, 12, 1), "NULL CAT", None),
    (1, date(2026, 12, 2), "EMPTY CAT", ""),
    (2, date(2026, 12, 3), "BLANK CAT", "   "),
    (1, date(2026, 12, 4), "GROCERY CAT", "Groceries"),
    (2, date(2026, 12, 5), "DINING CAT", "Dining"),
]
ALL = {r[2] for r in ROWS}
UNCATEGORIZED = {"NULL CAT", "EMPTY CAT", "BLANK CAT"}


class UncategorizedFilterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "test.duckdb")
        p = mock.patch.object(db, "DB_FILE", self.path)
        p.start(); self.addCleanup(p.stop)
        db.init_db()
        conn = duckdb.connect(self.path)
        try:
            create_account(conn, "Visa", "credit")
            conn.executemany(
                "INSERT INTO transactions (account_id, date, description, amount, category) "
                "VALUES (?, ?, ?, -1.00, ?)",
                ROWS,
            )
        finally:
            conn.close()

        from routes.transactions import router
        app = FastAPI()
        app.include_router(router)
        self.client = TestClient(app)

    def page(self, query=""):
        resp = self.client.get("/transactions" + query)
        self.assertEqual(resp.status_code, 200)
        return {d for d in ALL if d in resp.text}

    def export(self, query=""):
        resp = self.client.get("/transactions/export" + query)
        self.assertEqual(resp.status_code, 200)
        return {row["description"] for row in csv.DictReader(io.StringIO(resp.text))}

    def test_page_uncategorized_only(self):
        self.assertEqual(self.page("?uncategorized=true"), UNCATEGORIZED)

    def test_page_unfiltered_and_false_show_everything(self):
        self.assertEqual(self.page(), ALL)
        self.assertEqual(self.page("?uncategorized=false"), ALL)

    def test_combines_with_existing_filters(self):
        self.assertEqual(self.page("?uncategorized=true&account_id=2"), {"BLANK CAT"})
        self.assertEqual(self.page("?uncategorized=true&start_date=2026-12-02&end_date=2026-12-02"),
                         {"EMPTY CAT"})

    def test_uncategorized_rows_render_blank_category(self):
        resp = self.client.get("/transactions?uncategorized=true")
        self.assertNotIn('data-original-category="None"', resp.text)

    def test_export_honours_filter(self):
        self.assertEqual(self.export("?uncategorized=true"), UNCATEGORIZED)
        self.assertEqual(self.export(), ALL)

    def test_digest_count_matches_filter(self):
        conn = duckdb.connect(self.path)
        try:
            count = digest_repository.count_uncategorized_transactions(conn)
        finally:
            conn.close()
        self.assertEqual(count, len(self.page("?uncategorized=true")))


if __name__ == "__main__":
    unittest.main()
