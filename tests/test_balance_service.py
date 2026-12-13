"""DA v1.2 #3 (bank balance authoritative) and #5 (Safe-to-Spend scope).

Fixed scenario, as_of 2026-12-12, 14-day window (through 2026-12-26):

  Account 1 "Primary Account" (checking)   Account 2 "Visa" (credit)
    12-01  +2000.00                           12-03  -300.10
    12-05   -150.25                           12-10   -49.65
    12-12    -50.00 (linked to event 4)
    ledger sum  1799.75                       ledger sum -349.75

  Recurring events
    1  acct 1  monthly day 15   -1200.00  rent       -> 12-15
    2  acct 2  monthly day 20     -80.00  phone      -> 12-20
    3  acct 1  biweekly 12-04   +1800.00  paycheck   -> 12-18
    4  acct 1  monthly day 13     -50.00  gym        -> 12-13, consumed by the 12-12 txn
"""
import os
import tempfile
import unittest
from datetime import date, datetime
from unittest import mock

import duckdb
from fastapi import FastAPI
from fastapi.testclient import TestClient

import db
from repositories import simplefin_repository as sf_repo
from repositories.accounts_repository import create_account
from services import balance_service, projection_service, transaction_service

AS_OF = date(2026, 12, 12)
LEDGER_1 = 1799.75
LEDGER_2 = -349.75


class BalanceTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "test.duckdb")
        p = mock.patch.object(db, "DB_FILE", self.path)
        p.start(); self.addCleanup(p.stop)
        db.init_db()   # account 1 flagged by the A1 one-time migration

        conn = duckdb.connect(self.path)
        try:
            visa = create_account(conn, "Visa", "credit")
            assert visa == 2
            conn.executemany(
                "INSERT INTO transactions (account_id, date, description, amount, recurring_event_id) "
                "VALUES (?, ?, ?, ?, ?)",
                [
                    (1, date(2026, 12, 1), "PAYROLL", 2000.00, None),
                    (1, date(2026, 12, 5), "GROCERY", -150.25, None),
                    (1, date(2026, 12, 12), "GYM", -50.00, 4),
                    (2, date(2026, 12, 3), "AIRLINE", -300.10, None),
                    (2, date(2026, 12, 10), "RESTAURANT", -49.65, None),
                ],
            )
            conn.executemany(
                "INSERT INTO recurring_events (id, account_id, name, amount, frequency, "
                "day_of_month, anchor_date, active, allow_consume) VALUES (?, ?, ?, ?, ?, ?, ?, TRUE, TRUE)",
                [
                    (1, 1, "Rent", -1200.00, "monthly", 15, date(2026, 1, 15)),
                    (2, 2, "Phone", -80.00, "monthly", 20, date(2026, 1, 20)),
                    (3, 1, "Paycheck", 1800.00, "biweekly", None, date(2026, 12, 4)),
                    (4, 1, "Gym", -50.00, "monthly", 13, date(2026, 1, 13)),
                ],
            )
        finally:
            conn.close()

    def sql(self, statement, params=()):
        conn = duckdb.connect(self.path)
        try:
            return conn.execute(statement, params).fetchall()
        finally:
            conn.close()

    def flag(self, account_id, value):
        self.sql("UPDATE accounts SET include_in_safe_to_spend = ? WHERE id = ?", (value, account_id))

    def snapshot(self, account_id, balance, when=datetime(2026, 12, 12, 6), available=None):
        conn = duckdb.connect(self.path)
        try:
            sf_repo.insert_balance_snapshot(conn, account_id, balance, when, available)
        finally:
            conn.close()

    def project(self):
        return projection_service.calculate_two_week_projection(as_of_date=AS_OF)

    @staticmethod
    def event_names(projection):
        return sorted(e["name"] for d in projection.timeline for e in d.events)


class RegressionTests(BalanceTestCase):
    def test_a_all_flagged_no_snapshots_matches_old_behavior(self):
        self.flag(2, True)
        # Old starting balance: SUM(amount) over every transaction.
        old_starting = self.sql("SELECT COALESCE(SUM(amount), 0) FROM transactions")[0][0]
        result = balance_service.get_starting_balance()
        self.assertAlmostEqual(result["total"], old_starting, places=9)
        self.assertAlmostEqual(result["total"], LEDGER_1 + LEDGER_2, places=9)   # 1450.00
        self.assertTrue(all(a["source"] == "ledger" for a in result["per_account"]))
        self.assertEqual(result["other_accounts"], [])

        proj = self.project()
        # Old behavior: every active event, gym consumed by the linked 12-12 transaction.
        self.assertAlmostEqual(proj.starting_balance, 1450.00, places=9)
        self.assertAlmostEqual(proj.safe_to_spend, 1450.00 - 1200 - 80 + 1800, places=9)   # 1970.00
        self.assertAlmostEqual(proj.timeline[-1].projected_balance, 1970.00, places=9)
        self.assertEqual(self.event_names(proj), ["Paycheck", "Phone", "Rent"])
        by_day = {d.date: d.projected_balance for d in proj.timeline}
        self.assertAlmostEqual(by_day[date(2026, 12, 14)], 1450.00, places=9)
        self.assertAlmostEqual(by_day[date(2026, 12, 15)], 250.00, places=9)
        self.assertAlmostEqual(by_day[date(2026, 12, 18)], 2050.00, places=9)
        self.assertAlmostEqual(by_day[date(2026, 12, 20)], 1970.00, places=9)


class ScopeTests(BalanceTestCase):
    def test_b_snapshot_beats_ledger_sum(self):
        self.flag(2, True)
        self.snapshot(1, 1700.00, datetime(2026, 12, 11, 6), available=1650.00)
        self.snapshot(1, 1712.34, datetime(2026, 12, 12, 6), available=1600.00)   # newest wins
        result = balance_service.get_starting_balance()
        primary = result["per_account"][0]
        self.assertEqual(primary["source"], "bank")
        self.assertAlmostEqual(primary["balance"], 1712.34)          # balance, not available_balance
        self.assertEqual(primary["as_of"], datetime(2026, 12, 12, 6))
        visa = result["per_account"][1]
        self.assertEqual(visa["source"], "ledger")                   # no snapshot -> ledger
        self.assertAlmostEqual(result["total"], 1712.34 + LEDGER_2, places=9)
        self.assertAlmostEqual(self.project().starting_balance, 1712.34 + LEDGER_2, places=9)

    def test_c_recurring_event_on_non_flagged_account_excluded(self):
        # Only account 1 flagged (migration default); Phone is on account 2.
        proj = self.project()
        self.assertEqual(self.event_names(proj), ["Paycheck", "Rent"])
        self.assertAlmostEqual(proj.safe_to_spend, LEDGER_1 - 1200 + 1800, places=9)   # 2399.75

    def test_d_non_flagged_balance_excluded_from_total(self):
        result = balance_service.get_starting_balance()
        self.assertAlmostEqual(result["total"], LEDGER_1, places=9)
        self.assertEqual([a["account_id"] for a in result["per_account"]], [1])
        other = result["other_accounts"]
        self.assertEqual([a["account_id"] for a in other], [2])
        self.assertAlmostEqual(other[0]["balance"], LEDGER_2, places=9)
        # A snapshot on a non-flagged account is reported, never totalled.
        self.snapshot(2, -500.00)
        result = balance_service.get_starting_balance()
        self.assertAlmostEqual(result["total"], LEDGER_1, places=9)
        self.assertEqual(result["other_accounts"][0]["source"], "bank")
        self.assertAlmostEqual(self.project().starting_balance, LEDGER_1, places=9)

    def test_e_drift_is_bank_minus_ledger(self):
        self.snapshot(1, 1700.00)
        self.snapshot(2, -400.00)
        result = balance_service.get_starting_balance()
        self.assertAlmostEqual(result["per_account"][0]["drift"], 1700.00 - LEDGER_1, places=9)   # -99.75
        self.assertAlmostEqual(result["per_account"][0]["ledger_sum"], LEDGER_1, places=9)
        self.assertAlmostEqual(result["other_accounts"][0]["drift"], -400.00 - LEDGER_2, places=9)
        self.flag(2, True)
        self.sql("DELETE FROM account_balance_snapshots WHERE account_id = 2")
        self.assertIsNone(balance_service.get_starting_balance()["per_account"][1]["drift"])

    def test_inactive_account_ignored_everywhere(self):
        self.flag(2, True)
        self.sql("UPDATE accounts SET active = FALSE WHERE id = 2")
        result = balance_service.get_starting_balance()
        self.assertEqual([a["account_id"] for a in result["per_account"]], [1])
        self.assertEqual(result["other_accounts"], [])
        self.assertNotIn("Phone", self.event_names(self.project()))

    def test_nothing_flagged(self):
        self.flag(1, False)
        proj = self.project()
        self.assertEqual(proj.starting_balance, 0)
        self.assertEqual(proj.safe_to_spend, 0)
        self.assertEqual(self.event_names(proj), [])

    def test_consumption_unchanged_for_in_scope_events(self):
        # Unlink the gym transaction: the gym occurrence is no longer consumed.
        self.sql("UPDATE transactions SET recurring_event_id = NULL")
        self.assertIn("Gym", self.event_names(self.project()))


class ConsumerTests(BalanceTestCase):
    def test_balances_route(self):
        from routes.sync import router
        app = FastAPI()
        app.include_router(router)
        r = TestClient(app).get("/balances")
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertAlmostEqual(body["total"], LEDGER_1, places=6)
        self.assertEqual(body["per_account"][0]["account_name"], "Primary Account")
        self.assertEqual(body["other_accounts"][0]["account_name"], "Visa")

    def test_dashboard_current_balance_uses_scope(self):
        from routes.dashboard import router
        app = FastAPI()
        app.include_router(router)
        r = TestClient(app).get("/dashboard")
        self.assertEqual(r.status_code, 200)
        self.assertIn("<strong>Current Balance:</strong> $1799.75", r.text)

    def test_forecast_route_uses_scope(self):
        from routes.forecast import router
        app = FastAPI()
        app.include_router(router)
        body = TestClient(app).get("/forecast", params={"as_of_date": "2026-12-12"}).json()
        self.assertAlmostEqual(body["starting_balance"], LEDGER_1, places=6)
        self.assertAlmostEqual(body["safe_to_spend"], 2399.75, places=6)

    def test_legacy_get_current_balance(self):
        from services.forecast_service import get_current_balance
        self.assertAlmostEqual(get_current_balance(None), LEDGER_1, places=9)


class ManualSinceSnapshotTests(BalanceTestCase):
    """DA v1.2 #3 as amended: snapshot + manual transactions entered after the
    snapshot was captured (transactions.created_at > snapshot.captured_at).

    All timestamps are pinned; CURRENT_TIMESTAMP defaults would use the wall clock.
    """

    BALANCE_DATE = datetime(2026, 12, 12, 6, 0)
    CAPTURED = datetime(2026, 12, 12, 7, 0)

    def setUp(self):
        super().setUp()
        # Fixture transactions were entered long before the snapshot.
        self.sql("UPDATE transactions SET created_at = TIMESTAMP '2026-12-01 00:00:00'")
        self.snapshot(1, 1700.00, self.BALANCE_DATE)
        self.sql("UPDATE account_balance_snapshots SET captured_at = ?", (self.CAPTURED,))
        self.n = 0

    def add(self, *, entered, amount, when=date(2026, 12, 12), source="manual", account_id=1):
        self.n += 1
        description = f"ENTRY {self.n}"
        transaction_service.add_transaction(
            date=when, description=description, amount=amount, source=source, account_id=account_id)
        self.sql("UPDATE transactions SET created_at = ? WHERE description = ?", (entered, description))

    def primary(self):
        return balance_service.get_starting_balance()["per_account"][0]

    def test_baseline(self):
        line = self.primary()
        self.assertEqual(line["source"], "bank")
        self.assertAlmostEqual(line["balance"], 1700.00)
        self.assertAlmostEqual(line["bank_balance"], 1700.00)
        self.assertAlmostEqual(line["manual_since_snapshot"], 0.0)
        self.assertEqual(line["as_of"], self.BALANCE_DATE)
        self.assertEqual(line["snapshot_captured_at"], self.CAPTURED)

    def test_entered_after_capture_counts_same_calendar_day(self):
        # Snapshot captured 07:00 on 12-12; purchase dated 12-12 entered at 09:00.
        self.add(entered=datetime(2026, 12, 12, 9, 0), amount=-25.00)
        self.add(entered=datetime(2026, 12, 12, 7, 0, 0, 1), amount=-4.50)   # 1 microsecond after
        line = self.primary()
        self.assertAlmostEqual(line["manual_since_snapshot"], -29.50, places=9)
        self.assertAlmostEqual(line["balance"], 1670.50, places=9)
        self.assertAlmostEqual(line["bank_balance"], 1700.00, places=9)
        self.assertAlmostEqual(balance_service.get_starting_balance()["total"], 1670.50, places=9)
        self.assertAlmostEqual(self.project().starting_balance, 1670.50, places=9)
        # Drift stays bank - ledger (the ledger includes the new manual entries).
        self.assertAlmostEqual(line["drift"], 1700.00 - (LEDGER_1 - 29.50), places=9)

    def test_entered_before_capture_does_not_count(self):
        self.add(entered=datetime(2026, 12, 12, 6, 30), amount=-10.00)   # same day, before capture
        self.add(entered=self.CAPTURED, amount=-5.00)                     # exactly at capture: not after
        self.add(entered=datetime(2026, 12, 11, 20, 0), amount=-3.00, when=date(2026, 12, 13))  # future-dated
        line = self.primary()
        self.assertAlmostEqual(line["manual_since_snapshot"], 0.0)
        self.assertAlmostEqual(line["balance"], 1700.00)

    def test_transaction_date_is_irrelevant(self):
        # Entered after capture but dated days earlier: still counted (documented risk:
        # if the bank already included it, it is double-counted until the next snapshot).
        self.add(entered=datetime(2026, 12, 12, 9, 0), amount=-12.00, when=date(2026, 12, 9))
        self.assertAlmostEqual(self.primary()["manual_since_snapshot"], -12.00)

    def test_non_manual_sources_never_add(self):
        for source in ("csv", "simplefin", "unknown", "reconciled"):
            self.add(entered=datetime(2026, 12, 12, 9, 0), amount=-99.00, source=source)
        line = self.primary()
        self.assertAlmostEqual(line["manual_since_snapshot"], 0.0)
        self.assertAlmostEqual(line["balance"], 1700.00)

    def test_newer_snapshot_absorbs_earlier_manual_entry(self):
        self.add(entered=datetime(2026, 12, 12, 9, 0), amount=-25.00)
        self.snapshot(1, 1675.00, datetime(2026, 12, 13, 6, 0))   # captured "now", after the entry
        self.sql("UPDATE account_balance_snapshots SET captured_at = TIMESTAMP '2026-12-13 07:00:00' "
                 "WHERE balance_date = TIMESTAMP '2026-12-13 06:00:00'")
        line = self.primary()
        self.assertAlmostEqual(line["manual_since_snapshot"], 0.0)
        self.assertAlmostEqual(line["balance"], 1675.00)

    def test_other_accounts_manual_entries_do_not_leak(self):
        self.add(entered=datetime(2026, 12, 12, 9, 0), amount=-60.00, account_id=2)
        self.assertAlmostEqual(self.primary()["balance"], 1700.00)

    def test_default_timestamps_are_comparable(self):
        # Real defaults (CURRENT_TIMESTAMP on both tables): an entry made after a
        # snapshot is inserted counts, with no pinning.
        self.sql("DELETE FROM account_balance_snapshots")
        self.snapshot(1, 1700.00, self.BALANCE_DATE)
        transaction_service.add_transaction(
            date=date(2026, 12, 12), description="LIVE ENTRY", amount=-7.00, account_id=1)
        self.assertAlmostEqual(self.primary()["manual_since_snapshot"], -7.00)


class FakeDate(date):
    @classmethod
    def today(cls):
        return AS_OF


class UpcomingListScopeTests(BalanceTestCase):
    """Dashboard upcoming items and Telegram bills/paycheck use the projection's scope."""

    def setUp(self):
        super().setUp()
        # A bigger, earlier biweekly "paycheck" on the NON-flagged Visa account.
        self.sql(
            "INSERT INTO recurring_events (id, account_id, name, amount, frequency, day_of_month, "
            "anchor_date, active, allow_consume) VALUES (5, 2, 'Side Gig', 2500.00, 'biweekly', NULL, "
            "DATE '2026-11-30', TRUE, TRUE)")   # -> 12-14, before the real paycheck on 12-18

    def test_dashboard_upcoming_items_scoped(self):
        from services.forecast_service import calculate_two_week_forecast
        conn = duckdb.connect(self.path)
        try:
            forecast = calculate_two_week_forecast(conn, AS_OF)
        finally:
            conn.close()
        names = {i["name"] for i in forecast["items"]}
        self.assertNotIn("Phone", names)
        self.assertNotIn("Side Gig", names)
        self.assertIn("Rent", names)

    def test_telegram_bill_list_scoped(self):
        from services import telegram_bot_service as tg
        names = [name for _, name, _ in tg.get_upcoming_bills(AS_OF)]
        self.assertNotIn("Phone", names)
        self.assertNotIn("Side Gig", names)

    def test_non_flagged_biweekly_never_chosen_as_next_paycheck(self):
        from services import telegram_bot_service as tg
        self.assertEqual(tg.find_next_paycheck_date(tg.get_upcoming_bills(AS_OF)), date(2026, 12, 18))
        # Sanity: once Visa is in scope, the earlier Side Gig is picked, so the test discriminates.
        self.flag(2, True)
        self.assertEqual(tg.find_next_paycheck_date(tg.get_upcoming_bills(AS_OF)), date(2026, 12, 14))

    def test_telegram_summary_end_to_end(self):
        import asyncio
        from services import telegram_bot_service as tg
        update = mock.MagicMock()
        update.message.reply_text = mock.AsyncMock()
        with mock.patch.object(tg, "date", FakeDate), \
             mock.patch.object(projection_service, "date", FakeDate), \
             mock.patch.object(tg, "_allowed", return_value=True):
            asyncio.run(tg.cmd_summary(update, None))
        text = update.message.reply_text.call_args.args[0]
        self.assertNotIn("Side Gig", text)
        self.assertNotIn("Phone", text)
        self.assertIn("Safe to spend until Fri Dec 18", text)
        self.assertIn("*Balance:* $1,799.75", text)


if __name__ == "__main__":
    unittest.main()
