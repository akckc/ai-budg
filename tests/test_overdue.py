"""A4: overdue recurring bills are carried forward, not silently dropped.

as_of 2026-12-13, lookback [12-03, 12-12], 14-day window through 12-27.
Account 1 (in scope) ledger: +5000.00 on 12-01, unlinked -> starting balance 5000.
"""
import asyncio
import os
import tempfile
import unittest
from datetime import date, datetime
from unittest import mock

import duckdb

import db
from models.simplefin_dto import SimpleFINAccount, SimpleFINAccountsResponse, SimpleFINTransaction
from repositories import simplefin_repository as sf_repo
from services import forecast_service, projection_service, simplefin_client, simplefin_sync_service

TODAY = date(2026, 12, 13)
START = 5000.00


class FakeDate(date):
    @classmethod
    def today(cls):
        return TODAY


class OverdueTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "test.duckdb")
        p = mock.patch.object(db, "DB_FILE", self.path)
        p.start(); self.addCleanup(p.stop)
        db.init_db()
        self.sql("INSERT INTO transactions (account_id, date, description, amount) "
                 "VALUES (1, DATE '2026-12-01', 'PAYROLL', 5000.00)")
        self._next_event_id = 1

    def sql(self, statement, params=()):
        conn = duckdb.connect(self.path)
        try:
            return conn.execute(statement, params).fetchall()
        finally:
            conn.close()

    def event(self, name, amount, day_of_month=None, allow_consume=True,
              frequency="monthly", anchor=date(2026, 1, 1)):
        event_id = self._next_event_id
        self._next_event_id += 1
        self.sql(
            "INSERT INTO recurring_events (id, account_id, name, amount, frequency, day_of_month, "
            "anchor_date, active, allow_consume) VALUES (?, 1, ?, ?, ?, ?, ?, TRUE, ?)",
            (event_id, name, amount, frequency, day_of_month, anchor, allow_consume),
        )
        return event_id

    def linked_txn(self, event_id, when, amount, description="BILL PAYMENT"):
        self.sql("INSERT INTO transactions (account_id, date, description, amount, recurring_event_id) "
                 "VALUES (1, ?, ?, ?, ?)", (when, description, amount, event_id))

    def project(self):
        return projection_service.calculate_two_week_projection(as_of_date=TODAY)

    @staticmethod
    def overdue_events(proj):
        return [(d.date, e["name"]) for d in proj.timeline for e in d.events if e.get("overdue")]

    @staticmethod
    def snapshot(proj):
        """Everything observable about a projection, for identical-output comparisons."""
        return (
            proj.start_date, proj.end_date, proj.starting_balance, proj.safe_to_spend,
            [(d.date, d.projected_balance, d.events) for d in proj.timeline],
        )


class CarryForwardTests(OverdueTestCase):
    def test_unconsumed_bill_one_day_overdue_carried_to_today(self):
        self.event("Mortgage", -1604.00, day_of_month=12)
        proj = self.project()

        self.assertEqual(self.overdue_events(proj), [(TODAY, "Mortgage")])
        today_bucket = proj.timeline[0]
        self.assertEqual(today_bucket.date, TODAY)
        self.assertEqual(today_bucket.events, [{
            "name": "Mortgage", "amount": -1604.00,
            "overdue": True, "due_date": date(2026, 12, 12),
        }])
        self.assertAlmostEqual(today_bucket.projected_balance, START - 1604.00, places=9)
        self.assertAlmostEqual(proj.safe_to_spend, START - 1604.00, places=9)
        self.assertEqual(proj.overdue, [{
            "event_id": 1, "name": "Mortgage", "amount": -1604.00, "due_date": date(2026, 12, 12),
        }])

    def test_consumed_bill_not_carried(self):
        mortgage = self.event("Mortgage", -1604.00, day_of_month=12)
        # Paid a day early; ±3-day _is_consumed window, same as the forward projection.
        self.linked_txn(mortgage, date(2026, 12, 11), -1604.00)
        proj = self.project()
        self.assertEqual(self.overdue_events(proj), [])
        self.assertEqual(proj.overdue, [])
        self.assertAlmostEqual(proj.safe_to_spend, START - 1604.00, places=9)  # the payment itself

    def test_consumed_by_link_outside_forward_window_buffer(self):
        # Due 12-04, paid 12-03: well before the old today-3 query bound, still consumes it.
        rent = self.event("Rent", -900.00, day_of_month=4)
        self.linked_txn(rent, date(2026, 12, 3), -900.00)
        self.assertEqual(self.project().overdue, [])

    def test_lookback_boundary(self):
        self.event("Ten days", -10.00, day_of_month=3)       # 12-03: exactly 10 days -> carried
        self.event("Eleven days", -11.00, day_of_month=2)    # 12-02: 11 days -> not carried
        self.event("Old", -30.00, day_of_month=1)            # 12-01: 12 days -> not carried
        proj = self.project()
        self.assertEqual([o["name"] for o in proj.overdue], ["Ten days"])
        self.assertAlmostEqual(proj.safe_to_spend, START - 10.00, places=9)

    def test_allow_consume_false_never_carried(self):
        self.event("Groceries", -400.00, day_of_month=12, allow_consume=False)
        proj = self.project()
        self.assertEqual(proj.overdue, [])
        self.assertEqual(self.overdue_events(proj), [])
        self.assertAlmostEqual(proj.safe_to_spend, START, places=9)

    def test_income_never_carried(self):
        # An unlinked paycheck (e.g. net pay off by >2%) must not inflate Safe-to-Spend.
        self.event("Paycheck", 1800.00, frequency="biweekly", anchor=date(2026, 12, 4))
        proj = self.project()
        self.assertEqual(proj.overdue, [])
        self.assertAlmostEqual(proj.safe_to_spend, START + 1800.00, places=9)   # 12-18 only

    def test_biweekly_overdue_carried(self):
        self.event("Daycare", -250.00, frequency="biweekly", anchor=date(2026, 12, 11))
        proj = self.project()
        self.assertEqual([o["due_date"] for o in proj.overdue], [date(2026, 12, 11)])
        # 12-11 overdue + 12-25 upcoming
        self.assertAlmostEqual(proj.safe_to_spend, START - 500.00, places=9)

    def test_out_of_scope_overdue_not_carried(self):
        self.event("Mortgage", -1604.00, day_of_month=12)
        self.sql("UPDATE accounts SET include_in_safe_to_spend = FALSE WHERE id = 1")
        self.assertEqual(self.project().overdue, [])


class ExactlyOnceTests(OverdueTestCase):
    def setUp(self):
        super().setUp()
        self.event("Mortgage", -1604.00, day_of_month=12)
        self.event("Rent", -1200.00, day_of_month=15)   # ordinary upcoming bill

    def test_projection_counts_overdue_once(self):
        proj = self.project()
        names = [e["name"] for d in proj.timeline for e in d.events]
        self.assertEqual(names.count("Mortgage"), 1)
        self.assertAlmostEqual(proj.safe_to_spend, START - 1604.00 - 1200.00, places=9)
        self.assertAlmostEqual(proj.timeline[-1].projected_balance, proj.safe_to_spend, places=9)
        self.assertAlmostEqual(proj.timeline[0].projected_balance, START - 1604.00, places=9)

    def test_dashboard_items_list_overdue_once(self):
        conn = db.get_db()
        try:
            forecast = forecast_service.calculate_two_week_forecast(conn, TODAY)
        finally:
            conn.close()
        self.assertEqual(
            [(i["name"], i["date"], i["overdue"]) for i in forecast["items"]],
            [("Mortgage", date(2026, 12, 12), True), ("Rent", date(2026, 12, 15), False)],
        )
        self.assertAlmostEqual(forecast["upcoming_total"], -2804.00, places=9)

    def test_telegram_summary_shows_overdue_line_once(self):
        from services import telegram_bot_service as tg
        update = mock.MagicMock()
        update.message.reply_text = mock.AsyncMock()
        with mock.patch.object(tg, "date", FakeDate), \
             mock.patch.object(projection_service, "date", FakeDate), \
             mock.patch.object(tg, "_allowed", return_value=True):
            asyncio.run(tg.cmd_summary(update, None))
        text = update.message.reply_text.call_args.args[0]
        self.assertEqual(text.count("Mortgage"), 1)
        self.assertIn("⚠ overdue: Mortgage $1,604.00 (due Dec 12)", text)
        self.assertIn("Rent", text)
        self.assertIn("$2,196.00", text)   # projected balance: 5000 - 1604 - 1200


class RegressionTests(OverdueTestCase):
    def test_no_overdue_events_identical_output(self):
        """With nothing overdue, output equals the engine with the lookback disabled
        (OVERDUE_LOOKBACK_DAYS = 0 -> empty lookback range = pre-A4 behavior)."""
        consumed = self.event("Mortgage", -1604.00, day_of_month=12)
        self.linked_txn(consumed, date(2026, 12, 12), -1604.00)                     # overdue but consumed
        self.event("Groceries", -400.00, day_of_month=10, allow_consume=False)      # variable
        self.event("Paycheck", 1800.00, frequency="biweekly", anchor=date(2026, 12, 4))  # income
        self.event("Old", -75.00, day_of_month=1)                                   # outside lookback
        self.event("Rent", -1200.00, day_of_month=15)                               # upcoming
        self.event("Gym", -50.00, day_of_month=14)
        self.linked_txn(6, date(2026, 12, 13), -50.00, "GYM")                       # future consumed

        with_lookback = self.project()
        self.assertEqual(with_lookback.overdue, [])
        with mock.patch.object(projection_service, "OVERDUE_LOOKBACK_DAYS", 0):
            without = self.project()
        self.assertEqual(self.snapshot(with_lookback), self.snapshot(without))
        # start 5000 - 1604 - 50 (linked txns); window: paycheck 12-18 +1800, rent 12-15 -1200;
        # groceries next 01-10 and old next 01-01 fall outside; gym consumed.
        self.assertAlmostEqual(with_lookback.safe_to_spend, 3346.00 + 1800 - 1200, places=9)


def sf_txn(tid, posted, amount, description):
    return SimpleFINTransaction(id=tid, posted=posted, amount=amount, description=description)


class SyncLinksRecurringTests(OverdueTestCase):
    """A synced payment must link to its event, or the carried bill would double-count."""

    def setUp(self):
        super().setUp()
        self.mortgage = self.event("Mortgage", -1604.00, day_of_month=12)
        conn = duckdb.connect(self.path)
        try:
            sf_repo.set_account_mapping(conn, 1, "ACT-CHK", date(2026, 12, 1), True)
        finally:
            conn.close()

    def sync(self, *transactions):
        account = SimpleFINAccount(
            id="ACT-CHK", name="Joint Checking", org_name="Bank", balance=3396.00,
            available_balance=3396.00, balance_date=datetime(2026, 12, 13, 6), transactions=list(transactions),
        )
        response = SimpleFINAccountsResponse(accounts=[account], errors=[])
        with mock.patch.object(simplefin_client, "fetch_accounts", return_value=response):
            return simplefin_sync_service.run_sync(today=TODAY)

    def test_synced_payment_links_and_stops_carry(self):
        self.assertEqual([o["name"] for o in self.project().overdue], ["Mortgage"])
        result = self.sync(sf_txn("M1", date(2026, 12, 12), -1604.00, "MORTGAGE PMT"))
        self.assertEqual(result["accounts"][0]["linked_recurring"], 1)
        self.assertEqual(
            self.sql("SELECT recurring_event_id FROM transactions WHERE source_id = 'M1'"),
            [(self.mortgage,)],
        )
        proj = self.project()
        self.assertEqual(proj.overdue, [])
        # Bank snapshot already reflects the payment; nothing subtracted twice.
        self.assertAlmostEqual(proj.starting_balance, 3396.00, places=9)
        self.assertAlmostEqual(proj.safe_to_spend, 3396.00, places=9)

    def test_existing_unlinked_row_backfilled_on_next_sync(self):
        self.sql("INSERT INTO transactions (account_id, date, description, amount, source, source_id) "
                 "VALUES (1, DATE '2026-12-12', 'MORTGAGE PMT', -1604.00, 'simplefin', 'M1')")
        result = self.sync(sf_txn("M1", date(2026, 12, 12), -1604.00, "MORTGAGE PMT"))
        self.assertEqual((result["inserted_count"], result["skipped_count"]), (0, 1))
        self.assertEqual(result["accounts"][0]["linked_recurring"], 1)
        self.assertEqual(self.project().overdue, [])

    def test_unrelated_transaction_not_linked(self):
        result = self.sync(sf_txn("G1", date(2026, 12, 12), -45.67, "GROCERY"))
        self.assertEqual(result["accounts"][0]["linked_recurring"], 0)
        self.assertEqual([o["name"] for o in self.project().overdue], ["Mortgage"])


if __name__ == "__main__":
    unittest.main()
