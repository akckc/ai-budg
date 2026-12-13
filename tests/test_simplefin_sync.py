import os
import tempfile
import unittest
from datetime import date, datetime, timedelta
from unittest import mock

import duckdb
from fastapi import FastAPI
from fastapi.testclient import TestClient

import db
from models.simplefin_dto import SimpleFINAccount, SimpleFINAccountsResponse, SimpleFINTransaction
from repositories import simplefin_repository as sf_repo
from repositories.category_rules_repository import add_category_rule
from services import simplefin_client, simplefin_mapping_service, simplefin_sync_service, transaction_service

TODAY = date(2026, 12, 12)
SNAP_TS = datetime(2026, 12, 12, 6, 0)


def txn(tid, posted, amount, description, payee=None):
    return SimpleFINTransaction(id=tid, posted=posted, amount=amount,
                                description=description, payee=payee)


def sf_account(sf_id, name, transactions=(), balance=1000.0, balance_date=SNAP_TS, org="Capitol Federal"):
    return SimpleFINAccount(id=sf_id, name=name, org_name=org, balance=balance,
                            available_balance=balance - 10, balance_date=balance_date,
                            transactions=list(transactions))


class DbTestCase(unittest.TestCase):
    """Fresh temp DB per test; Primary Account (id 1) mapped to ACT-CHK."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "test.duckdb")
        p = mock.patch.object(db, "DB_FILE", self.path)
        p.start(); self.addCleanup(p.stop)
        db.init_db()
        conn = duckdb.connect(self.path)
        sf_repo.set_account_mapping(conn, 1, "ACT-CHK", date(2026, 12, 1), True)
        conn.close()

    def query(self, sql, params=()):
        conn = duckdb.connect(self.path)
        try:
            return conn.execute(sql, params).fetchall()
        finally:
            conn.close()

    def run_sync(self, *accounts, errors=()):
        response = SimpleFINAccountsResponse(accounts=list(accounts), errors=list(errors))
        with mock.patch.object(simplefin_client, "fetch_accounts", return_value=response) as fetch:
            result = simplefin_sync_service.run_sync(today=TODAY)
        self.fetch = fetch
        return result


class RunSyncTests(DbTestCase):
    def checking(self):
        return sf_account("ACT-CHK", "Joint Checking", [
            txn("T1", date(2026, 12, 10), -45.67, "GROCERY STORE #12", payee="Grocery Store"),
            txn("T2", date(2026, 12, 11), 1500.00, "PAYROLL DEPOSIT", payee="Acme Corp"),
        ])

    def test_first_sync_inserts_second_is_idempotent(self):
        first = self.run_sync(self.checking())
        self.assertEqual(first["status"], "success")
        self.assertEqual((first["inserted_count"], first["skipped_count"]), (2, 0))

        second = self.run_sync(self.checking())
        self.assertEqual(second["status"], "success")
        self.assertEqual((second["inserted_count"], second["skipped_count"]), (0, 2))

        rows = self.query("SELECT source, source_id, account_id FROM transactions ORDER BY source_id")
        self.assertEqual(rows, [("simplefin", "T1", 1), ("simplefin", "T2", 1)])

    def test_fetch_window_and_posted_only(self):
        self.run_sync(self.checking())
        args, kwargs = self.fetch.call_args
        # min(sync_start_date 2026-12-01, today - 30 days 2026-11-12)
        self.assertEqual(args, (TODAY - timedelta(days=30), TODAY))
        self.assertFalse(kwargs["include_pending"])

    def test_window_extends_to_older_sync_start(self):
        conn = duckdb.connect(self.path)
        sf_repo.set_account_mapping(conn, 1, "ACT-CHK", date(2026, 9, 1), True)
        conn.close()
        self.run_sync(self.checking())
        self.assertEqual(self.fetch.call_args.args, (date(2026, 9, 1), TODAY))

    def test_unmapped_accounts_skipped(self):
        other = sf_account("ACT-OTHER", "Brokerage", [txn("X1", date(2026, 12, 10), -5.0, "FEE")])
        result = self.run_sync(self.checking(), other)
        self.assertEqual(result["unmapped"], [
            {"simplefin_account_id": "ACT-OTHER", "name": "Brokerage", "org_name": "Capitol Federal"}])
        self.assertEqual(self.query("SELECT COUNT(*) FROM transactions WHERE source_id = 'X1'"), [(0,)])
        self.assertEqual(result["status"], "success")

    def test_transactions_before_sync_start_skipped(self):
        acct = sf_account("ACT-CHK", "Joint Checking", [
            txn("OLD", date(2026, 11, 30), -9.99, "OLD THING"),
            txn("EDGE", date(2026, 12, 1), -1.00, "ON START DATE"),
        ])
        result = self.run_sync(acct)
        self.assertEqual(result["inserted_count"], 1)
        self.assertEqual(result["accounts"][0]["before_sync_start"], 1)
        self.assertEqual(self.query("SELECT source_id FROM transactions"), [("EDGE",)])

    def test_unique_collision_counted_not_raised(self):
        # Same (account, date, description, amount) already in the ledger from CSV.
        transaction_service.add_transaction(
            date=date(2026, 12, 10), description="GROCERY STORE #12",
            amount=-45.67, source="csv", account_id=1)
        with self.assertLogs("services.simplefin_sync_service", level="WARNING") as logs:
            result = self.run_sync(self.checking())
        self.assertEqual(result["status"], "success")
        self.assertEqual(result["collision_count"], 1)
        self.assertEqual(result["inserted_count"], 1)
        self.assertEqual(result["accounts"][0]["collisions"],
                         [{"date": "2026-12-10", "description": "GROCERY STORE #12", "amount": -45.67}])
        self.assertIn("GROCERY STORE #12", logs.output[0])
        self.assertEqual(self.query("SELECT collision_count FROM sync_runs"), [(1,)])

    def test_snapshot_recorded_per_mapped_account(self):
        conn = duckdb.connect(self.path)
        conn.execute("INSERT INTO accounts (id, account_name) VALUES (nextval('accounts_id_seq'), 'Visa')")
        sf_repo.set_account_mapping(conn, 2, "ACT-VISA", date(2026, 12, 1), False)
        conn.close()
        visa = sf_account("ACT-VISA", "Rewards Visa", balance=-312.40)
        unmapped = sf_account("ACT-OTHER", "Brokerage", balance=5.0)
        result = self.run_sync(self.checking(), visa, unmapped)
        self.assertTrue(all(a["snapshot_recorded"] for a in result["accounts"]))
        conn = duckdb.connect(self.path)
        try:
            latest = sf_repo.get_latest_balance_snapshots(conn)
        finally:
            conn.close()
        self.assertEqual(latest, {1: (1000.0, SNAP_TS), 2: (-312.40, SNAP_TS)})
        # Same balance_date again: no duplicate snapshot, no error.
        again = self.run_sync(self.checking(), visa)
        self.assertEqual(again["status"], "success")
        self.assertEqual(self.query("SELECT COUNT(*) FROM account_balance_snapshots"), [(2,)])

    def test_category_rules_and_normalization_apply(self):
        conn = duckdb.connect(self.path)
        add_category_rule(conn, "grocery", "Groceries")
        conn.close()
        self.run_sync(self.checking())
        rows = self.query(
            "SELECT description, category, merchant_normalized FROM transactions WHERE source_id = 'T1'")
        self.assertEqual(rows[0][0], "GROCERY STORE #12")        # payee already contained
        self.assertEqual(rows[0][1], "Groceries")
        self.assertTrue(rows[0][2])
        payroll = self.query("SELECT description FROM transactions WHERE source_id = 'T2'")
        self.assertEqual(payroll, [("Acme Corp - PAYROLL DEPOSIT",)])

    def test_simplefin_errors_make_partial_verbatim(self):
        result = self.run_sync(self.checking(), errors=["Connection to CapFed may need attention"])
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["errors"], ["Connection to CapFed may need attention"])
        self.assertEqual(result["inserted_count"], 2)

    def test_fetch_failure_is_error_and_recorded(self):
        boom = simplefin_client.SimpleFINRequestError("SimpleFIN request failed (ReadTimeout).")
        with mock.patch.object(simplefin_client, "fetch_accounts", side_effect=boom):
            result = simplefin_sync_service.run_sync(today=TODAY)
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["errors"], ["SimpleFIN request failed (ReadTimeout)."])
        self.assertEqual(self.query("SELECT status, error_messages FROM sync_runs"),
                         [("error", "SimpleFIN request failed (ReadTimeout).")])

    def test_runs_recorded(self):
        result = self.run_sync(self.checking())
        self.assertIsNotNone(result["sync_run_id"])
        runs = self.query("SELECT filename, inserted_count, skipped_count FROM ingestion_runs")
        self.assertEqual(len(runs), 1)
        self.assertTrue(runs[0][0].startswith("simplefin:"))
        self.assertEqual(runs[0][1:], (2, 0))


class BuildDescriptionTests(unittest.TestCase):
    def test_cases(self):
        f = simplefin_sync_service.build_description
        self.assertEqual(f("PAYROLL DEPOSIT", "Acme Corp"), "Acme Corp - PAYROLL DEPOSIT")
        self.assertEqual(f("STARBUCKS #123 SEATTLE", "Starbucks"), "STARBUCKS #123 SEATTLE")
        self.assertEqual(f("CHECK 1001", None), "CHECK 1001")
        self.assertEqual(f("CHECK 1001", ""), "CHECK 1001")
        self.assertEqual(f("", "Acme"), "Acme")


class MappingServiceTests(DbTestCase):
    def save(self, **kw):
        args = dict(sf_account_id="ACT-NEW", target="new", sync_start_date="2026-12-05",
                    include_in_safe_to_spend=False, new_name="Savings", new_account_type="savings",
                    institution="Capitol Federal", today=TODAY)
        args.update(kw)
        return simplefin_mapping_service.save_mapping(**args)

    def test_create_new_account_and_map(self):
        result = self.save()
        self.assertTrue(result["ok"], result)
        acct = result["account"]
        self.assertEqual((acct["account_name"], acct["account_type"], acct["institution"]),
                         ("Savings", "savings", "Capitol Federal"))
        self.assertEqual(acct["simplefin_account_id"], "ACT-NEW")
        self.assertEqual(acct["sync_start_date"], "2026-12-05")
        self.assertFalse(acct["include_in_safe_to_spend"])
        self.assertEqual(acct["id"], 2)

    def test_validation(self):
        cases = [
            (dict(sync_start_date="12/05/2026"), "valid date"),
            (dict(sync_start_date="2026-12-13"), "future"),
            (dict(new_name="  "), "name is required"),
            (dict(new_account_type="brokerage"), "Account type"),
            (dict(new_name="primary account"), "already exists"),
            (dict(target="999"), "does not exist"),
            (dict(target="abc"), "Choose"),
            (dict(sf_account_id=""), "Missing"),
            (dict(target="1"), "already mapped to another"),   # account 1 holds ACT-CHK
        ]
        for kw, fragment in cases:
            with self.subTest(kw=kw):
                result = self.save(**kw)
                self.assertFalse(result["ok"])
                self.assertIn(fragment, result["error"])
        self.assertEqual(self.query("SELECT COUNT(*) FROM accounts"), [(1,)])

    def test_remap_moves_mapping_one_to_one(self):
        self.save(new_name="Checking 2", new_account_type="checking", sf_account_id="ACT-CHK")
        rows = self.query("SELECT id, simplefin_account_id, include_in_safe_to_spend FROM accounts ORDER BY id")
        # Account 1 released ACT-CHK but keeps its Safe-to-Spend flag.
        self.assertEqual(rows, [(1, None, True), (2, "ACT-CHK", False)])

    def test_page_defaults(self):
        transaction_service.add_transaction(date=date(2026, 12, 8), description="X", amount=-1.0,
                                            account_id=1)
        conn = duckdb.connect(self.path)
        sf_repo.set_account_mapping(conn, 1, "ACT-CHK", None, True)   # mapped, no start date yet
        conn.close()
        response = SimpleFINAccountsResponse(accounts=[
            sf_account("ACT-CHK", "Joint Checking"), sf_account("ACT-NEW", "Savings")])
        with mock.patch.object(simplefin_client, "fetch_accounts", return_value=response) as fetch:
            page = simplefin_mapping_service.get_mapping_page(today=TODAY)
        self.assertEqual(fetch.call_args.args, (TODAY - timedelta(days=1), TODAY))
        self.assertTrue(fetch.call_args.kwargs["balances_only"])
        mapped, new = page["rows"]
        self.assertEqual(mapped["selected_target"], 1)
        self.assertEqual(mapped["sync_start_date"], date(2026, 12, 9))    # max txn date + 1
        self.assertTrue(mapped["include_checked"])
        self.assertEqual(new["selected_target"], "new")
        self.assertEqual(new["sync_start_date"], TODAY)
        self.assertFalse(new["include_checked"])


class RouteTests(DbTestCase):
    def setUp(self):
        super().setUp()
        from routes import jobs_auth
        from routes.sync import jobs_router, router
        app = FastAPI()
        app.include_router(router)
        app.include_router(jobs_router)
        self.client = TestClient(app)
        for p in (mock.patch.dict(os.environ, {"JOBS_TOKEN": "test-token"}),
                  mock.patch.object(jobs_auth, "_ENV_FILE", jobs_auth.Path("/nonexistent/.env"))):
            p.start(); self.addCleanup(p.stop)

    def test_sync_job_returns_json(self):
        response = SimpleFINAccountsResponse(accounts=[sf_account("ACT-CHK", "Joint Checking", [
            txn("T1", date(2026, 12, 10), -5.0, "COFFEE")])])
        with mock.patch.object(simplefin_client, "fetch_accounts", return_value=response):
            r = self.client.post("/jobs/simplefin-sync", headers={"X-Jobs-Token": "test-token"})
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertIn(body["status"], ("success", "partial"))
        self.assertEqual(body["inserted_count"], 1)

    def test_accounts_page_renders(self):
        response = SimpleFINAccountsResponse(
            accounts=[sf_account("ACT-CHK", "Joint Checking"), sf_account("ACT-NEW", "Savings <b>")],
            errors=["Needs attention"])
        with mock.patch.object(simplefin_client, "fetch_accounts", return_value=response):
            r = self.client.get("/sync/simplefin/accounts")
        self.assertEqual(r.status_code, 200)
        self.assertIn("Joint Checking", r.text)
        self.assertIn("Mapped to <strong>Primary Account</strong>", r.text)
        self.assertIn("Not mapped", r.text)
        self.assertIn("Savings &lt;b&gt;", r.text)        # autoescaped
        self.assertIn("Needs attention", r.text)
        self.assertIn("${esc(acct.account_name)}", r.text)  # JS literal survived {% raw %}

    def test_accounts_page_fetch_error(self):
        boom = simplefin_client.SimpleFINConfigError("SIMPLEFIN_ACCESS_URL is not set.")
        with mock.patch.object(simplefin_client, "fetch_accounts", side_effect=boom):
            r = self.client.get("/sync/simplefin/accounts")
        self.assertEqual(r.status_code, 200)
        self.assertIn("SIMPLEFIN_ACCESS_URL is not set.", r.text)

    def test_map_endpoint(self):
        ok = self.client.post("/sync/simplefin/map", data={
            "sf_account_id": "ACT-NEW", "target": "new", "sync_start_date": "2020-01-01",
            "new_name": "Savings", "new_account_type": "savings", "include_in_safe_to_spend": "on"})
        self.assertEqual(ok.status_code, 200, ok.text)
        self.assertTrue(ok.json()["account"]["include_in_safe_to_spend"])
        bad = self.client.post("/sync/simplefin/map", data={
            "sf_account_id": "ACT-NEW2", "target": "1", "sync_start_date": "2020-01-01"})
        self.assertEqual(bad.status_code, 400)
        self.assertIn("already mapped", bad.json()["error"])


if __name__ == "__main__":
    unittest.main()
