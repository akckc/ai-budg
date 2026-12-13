"""Sprint B: morning Telegram digest (DA v1.2 #2, #4). No real Telegram or SimpleFIN calls.

Fixture, as_of Sun 2026-12-13, now 07:00:

  Account 1 "Primary Account" (in scope)     Account 2 "360 Checking" (not in scope)
    12-01  PAYROLL +5000.00 (created 12-01)     12-01  TRANSFER +312.50
    recent (created 12-13 01:00-06:30, simplefin):
      GROCERY *STORE_12  -45.67
      AMAZON [MKTP] `x`  -129.99
      SHELL OIL          -60.00
      COFFEE              -5.25
      REFUND             +20.00
    ledger 4779.09; bank snapshot 4739.09 -> drift -40.00

  Recurring (account 1): Mortgage day 12 -1604 (1 day overdue), Rent day 14 -1200,
  Gym day 15 -50 (allow_consume FALSE), Phone day 20 -80, Paycheck biweekly 12-04 +1800 (-> 12-18)

  Projection: 4739.09 -1604 (12-13) -1200 (12-14) -50 (12-15) -> 1885.09 before the 12-18 paycheck.
"""
import asyncio
import os
import re
import tempfile
import unittest
from datetime import date, datetime, timedelta
from unittest import mock

import duckdb
from fastapi import FastAPI
from fastapi.testclient import TestClient
from telegram.helpers import escape_markdown

import db
from repositories import simplefin_repository as sf_repo
from repositories.accounts_repository import create_account
from services import digest_service, telegram_bot_service as tg

AS_OF = date(2026, 12, 13)
NOW = datetime(2026, 12, 13, 7, 0)

EXPECTED = [
    "💵 Safe to spend until Fri Dec 18: *$1,885.09*",
    "⚠ overdue: Mortgage $1,604.00 (due Dec 12)",
    "📅 Due next 3 days:",
    "  Mon Dec 14  Rent  -$1,200.00",
    "  Tue Dec 15  Gym  -$50.00",
    "🧾 Since last digest: 5 transactions, $240.91 out",
    "  Dec 12  AMAZON \\[MKTP] \\`x\\`  -$129.99",
    "  Dec 12  SHELL OIL  -$60.00",
    "  Dec 13  GROCERY \\*STORE\\_12  -$45.67",
    "🏷 Uncategorized: 6",
    "🍽 Restaurant fund: $312.50",
    "🔄 Bank vs ledger drift (Primary Account): -$40.00",
]


def unescaped(text, ch):
    """Count occurrences of ch not preceded by a backslash."""
    return len(re.findall(r"(?<!\\)" + re.escape(ch), text))


class DigestTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "test.duckdb")
        for target, attr, value in (
            (db, "DB_FILE", self.path),
            # never read the developer's real .env (tokens, URLs)
            (digest_service, "_ENV_FILE", digest_service.Path(self.tmp.name) / "no.env"),
        ):
            p = mock.patch.object(target, attr, value)
            p.start(); self.addCleanup(p.stop)
        env = mock.patch.dict(os.environ, {}, clear=False)
        env.start(); self.addCleanup(env.stop)
        for var in ("TUNNEL_BASE_URL", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"):
            os.environ.pop(var, None)
        db.init_db()

    def sql(self, statement, params=()):
        conn = duckdb.connect(self.path)
        try:
            return conn.execute(statement, params).fetchall()
        finally:
            conn.close()

    def sync_run(self, status, finished_at, errors=None):
        conn = duckdb.connect(self.path)
        try:
            sf_repo.record_sync_run(conn, "simplefin", finished_at - timedelta(minutes=1),
                                    finished_at, status, error_messages=errors)
        finally:
            conn.close()

    def digest_run(self, sent_at, status="success", digest_date=None):
        self.sql("INSERT INTO digest_runs (sent_at, digest_date, recipients, status) VALUES (?, ?, 1, ?)",
                 (sent_at, digest_date or sent_at.date(), status))

    def txn(self, account_id, when, description, amount, created_at, source="simplefin", category=None):
        self.sql("INSERT INTO transactions (account_id, date, description, amount, source, category, created_at) "
                 "VALUES (?, ?, ?, ?, ?, ?, ?)",
                 (account_id, when, description, amount, source, category, created_at))

    def build(self, **kw):
        return digest_service.build_morning_digest(as_of=AS_OF, now=NOW, **kw)

    def lines(self):
        return self.build().split("\n")


class FullFixtureCase(DigestTestCase):
    def setUp(self):
        super().setUp()
        conn = duckdb.connect(self.path)
        try:
            assert create_account(conn, "360 Checking", "savings") == 2
            sf_repo.insert_balance_snapshot(conn, 1, 4739.09, datetime(2026, 12, 13, 6))
        finally:
            conn.close()
        old = datetime(2026, 12, 1, 9)
        self.txn(1, date(2026, 12, 1), "PAYROLL", 5000.00, old, source="csv", category="Income")
        self.txn(2, date(2026, 12, 1), "TRANSFER", 312.50, old, source="csv", category="Transfer")
        self.txn(1, date(2026, 12, 13), "GROCERY *STORE_12", -45.67, datetime(2026, 12, 13, 1))
        self.txn(1, date(2026, 12, 12), "AMAZON [MKTP] `x`", -129.99, datetime(2026, 12, 13, 2))
        self.txn(1, date(2026, 12, 12), "SHELL OIL", -60.00, datetime(2026, 12, 13, 3))
        self.txn(1, date(2026, 12, 12), "COFFEE", -5.25, datetime(2026, 12, 13, 4))
        self.txn(1, date(2026, 12, 11), "REFUND", 20.00, datetime(2026, 12, 13, 6, 30))
        self.sql("UPDATE transactions SET category = NULL WHERE description = 'PAYROLL'")  # 6 uncategorized
        self.sql(
            "INSERT INTO recurring_events (id, account_id, name, amount, frequency, day_of_month, "
            "anchor_date, active, allow_consume) VALUES "
            "(1, 1, 'Mortgage', -1604.00, 'monthly', 12, DATE '2026-01-12', TRUE, TRUE), "
            "(2, 1, 'Rent', -1200.00, 'monthly', 14, DATE '2026-01-14', TRUE, TRUE), "
            "(3, 1, 'Gym', -50.00, 'monthly', 15, DATE '2026-01-15', TRUE, FALSE), "
            "(4, 1, 'Phone', -80.00, 'monthly', 20, DATE '2026-01-20', TRUE, TRUE), "
            "(5, 1, 'Paycheck', 1800.00, 'biweekly', NULL, DATE '2026-12-04', TRUE, TRUE)"
        )
        self.sync_run("success", NOW - timedelta(hours=2))


class SectionTests(FullFixtureCase):
    def test_full_digest_sections_in_order(self):
        self.assertEqual(self.lines(), EXPECTED)
        self.assertLessEqual(len(EXPECTED), 15)

    def test_safe_to_spend_matches_summary(self):
        update = mock.MagicMock()
        update.message.reply_text = mock.AsyncMock()

        class FakeDate(date):
            @classmethod
            def today(cls):
                return AS_OF

        from services import projection_service
        with mock.patch.object(tg, "date", FakeDate), \
             mock.patch.object(projection_service, "date", FakeDate), \
             mock.patch.object(tg, "_allowed", return_value=True):
            asyncio.run(tg.cmd_summary(update, None))
        summary = update.message.reply_text.call_args.args[0]
        self.assertIn("*Safe to spend until Fri Dec 18:* $1,885.09", summary)
        self.assertEqual(self.lines()[0], "💵 Safe to spend until Fri Dec 18: *$1,885.09*")

    def test_uncategorized_link_when_tunnel_url_set(self):
        os.environ["TUNNEL_BASE_URL"] = "https://budget.example.net/"
        self.assertIn("🏷 Uncategorized: 6 → https://budget.example.net/transactions?uncategorized=true",
                      self.lines())

    def test_uncategorized_omitted_when_zero(self):
        self.sql("UPDATE transactions SET category = 'Misc'")
        self.assertFalse(any(l.startswith("🏷") for l in self.lines()))

    def test_restaurant_fund_absent_or_in_scope_is_skipped(self):
        self.sql("UPDATE accounts SET include_in_safe_to_spend = TRUE WHERE id = 2")
        self.assertFalse(any(l.startswith("🍽") for l in self.lines()))
        self.sql("UPDATE accounts SET include_in_safe_to_spend = FALSE, account_name = 'Savings' WHERE id = 2")
        self.assertFalse(any(l.startswith("🍽") for l in self.lines()))

    def test_drift_threshold(self):
        def drift_lines():
            return [l for l in self.lines() if l.startswith("🔄")]
        conn = duckdb.connect(self.path)
        try:   # ledger 4779.09; newer snapshots change the drift
            sf_repo.insert_balance_snapshot(conn, 1, 4779.09 - 25.00, datetime(2026, 12, 13, 6, 30))
        finally:
            conn.close()
        self.assertEqual(drift_lines(), [])               # exactly 25: not shown
        conn = duckdb.connect(self.path)
        try:
            sf_repo.insert_balance_snapshot(conn, 1, 4779.09 + 25.01, datetime(2026, 12, 13, 6, 45))
        finally:
            conn.close()
        self.assertEqual(drift_lines(), ["🔄 Bank vs ledger drift (Primary Account): $25.01"])

    def test_drift_ignores_out_of_scope_accounts(self):
        conn = duckdb.connect(self.path)
        try:
            sf_repo.insert_balance_snapshot(conn, 2, 900.00, datetime(2026, 12, 13, 6))
        finally:
            conn.close()
        self.assertEqual([l for l in self.lines() if l.startswith("🔄")],
                         ["🔄 Bank vs ledger drift (Primary Account): -$40.00"])

    def test_overdue_line_disappears_once_paid(self):
        self.sql("UPDATE transactions SET recurring_event_id = 1 WHERE description = 'SHELL OIL'")
        self.assertFalse(any("overdue" in l for l in self.lines()))

    def test_markdown_special_characters_escaped(self):
        self.sql("UPDATE recurring_events SET name = 'Mort_gage *2*' WHERE id = 1")
        self.sql("UPDATE accounts SET account_name = 'Joint_Checking' WHERE id = 1")
        text = self.build()
        self.assertIn("Mort\\_gage \\*2\\*", text)
        self.assertIn("(Joint\\_Checking)", text)
        # escape_md agrees with python-telegram-bot's own legacy-Markdown escaper
        for sample in ("A_B*C`D[E]", "GROCERY *STORE_12", "plain"):
            self.assertEqual(digest_service.escape_md(sample), escape_markdown(sample, version=1))
        # Only the intended bold pair is unescaped; nothing else can open an entity.
        self.assertEqual(unescaped(text, "*"), 2)
        for ch in ("_", "`", "["):
            self.assertEqual(unescaped(text, ch), 0, ch)


class OmissionTests(DigestTestCase):
    def test_quiet_day_is_just_safe_to_spend(self):
        self.sync_run("success", NOW - timedelta(hours=3))
        self.assertEqual(self.lines(), ["💵 Safe to spend (14-day window): *$0.00*"])


class SyncHealthTests(DigestTestCase):
    def sync_line(self):
        return [l for l in self.lines() if l.startswith("❗")]

    def test_healthy_sync_shows_nothing(self):
        self.sync_run("success", NOW - timedelta(hours=35))
        self.assertEqual(self.sync_line(), [])

    def test_stale_sync(self):
        self.sync_run("success", NOW - timedelta(hours=37))
        self.assertEqual(self.sync_line(), ["❗ Sync: last success 37h ago"])

    def test_very_stale_sync_in_days(self):
        self.sync_run("success", NOW - timedelta(days=3, hours=2))
        self.assertEqual(self.sync_line(), ["❗ Sync: last success 3d ago"])

    def test_failed_latest_sync_with_first_error(self):
        self.sync_run("success", NOW - timedelta(hours=10))
        self.sync_run("error", NOW - timedelta(hours=1),
                      "SimpleFIN rejected the access token (403)\nsecond error")
        self.assertEqual(self.sync_line(),
                         ["❗ Sync: error 1h ago, SimpleFIN rejected the access token (403)"])

    def test_partial_and_stale(self):
        self.sync_run("success", NOW - timedelta(hours=50))
        self.sync_run("partial", NOW - timedelta(hours=2), "Balance snapshot failed for Visa_Card")
        self.assertEqual(self.sync_line(),
                         ["❗ Sync: partial 2h ago; last success 2d ago, Balance snapshot failed for Visa\\_Card"])

    def test_never_synced(self):
        self.assertEqual(self.sync_line(), ["❗ Sync: no successful sync yet"])


class SinceLastDigestTests(DigestTestCase):
    def setUp(self):
        super().setUp()
        self.sync_run("success", NOW - timedelta(hours=1))
        self.txn(1, date(2026, 12, 11), "OLD ONE", -500.00, NOW - timedelta(hours=25))
        self.txn(1, date(2026, 12, 12), "BEFORE DIGEST", -100.00, datetime(2026, 12, 12, 20))
        self.txn(1, date(2026, 12, 13), "AFTER DIGEST", -10.00, datetime(2026, 12, 13, 6))

    def since_lines(self):
        lines = self.lines()
        idx = next((i for i, l in enumerate(lines) if l.startswith("🧾")), None)
        return [] if idx is None else lines[idx:idx + 1 + TOP_N(lines, idx)]

    def test_fallback_is_last_24h(self):
        self.assertEqual(self.since_lines(), [
            "🧾 Since last digest: 2 transactions, $110.00 out",
            "  Dec 12  BEFORE DIGEST  -$100.00",
            "  Dec 13  AFTER DIGEST  -$10.00",
        ])

    def test_after_previous_successful_digest(self):
        self.digest_run(datetime(2026, 12, 12, 7), status="success")
        self.digest_run(datetime(2026, 12, 12, 21), status="error")    # ignored
        self.digest_run(datetime(2026, 12, 13, 5), status="success")
        self.assertEqual(self.since_lines(), [
            "🧾 Since last digest: 1 transaction, $10.00 out",
            "  Dec 13  AFTER DIGEST  -$10.00",
        ])

    def test_top_three_outflows_only_and_long_descriptions_shortened(self):
        for i, amt in enumerate((-1.0, -2.0, -3.0)):
            self.txn(1, date(2026, 12, 13), f"SMALL {i}", amt, datetime(2026, 12, 13, 6, i))
        self.txn(1, date(2026, 12, 13), "X" * 60, -999.00, datetime(2026, 12, 13, 6, 30))
        lines = self.since_lines()
        self.assertEqual(lines[0], "🧾 Since last digest: 6 transactions, $1,115.00 out")
        self.assertEqual(len(lines), 4)
        self.assertEqual(lines[1], f"  Dec 13  {'X' * 27}…  -$999.00")

    def test_nothing_new_omits_section(self):
        self.digest_run(datetime(2026, 12, 13, 6, 30))
        self.assertEqual(self.since_lines(), [])


def TOP_N(lines, idx):
    n = 0
    for l in lines[idx + 1:]:
        if not l.startswith("  "):
            break
        n += 1
    return n


class SendJobTests(FullFixtureCase):
    def setUp(self):
        super().setUp()
        os.environ["TELEGRAM_BOT_TOKEN"] = "test-token"
        os.environ["TELEGRAM_CHAT_ID"] = "111, 222"
        p = mock.patch.object(tg, "send_message")
        self.send = p.start(); self.addCleanup(p.stop)

    def runs(self):
        return self.sql("SELECT digest_date, recipients, status, error FROM digest_runs ORDER BY id")

    def send_digest(self, **kw):
        return digest_service.send_morning_digest(as_of=AS_OF, now=NOW, **kw)

    def test_sends_to_every_chat_and_records_run(self):
        result = self.send_digest()
        self.assertEqual(result["status"], "success")
        self.assertEqual(result["recipients"], 2)
        self.assertEqual([c.args[0] for c in self.send.call_args_list], ["111", "222"])
        self.assertEqual(self.send.call_args_list[0].args[1].split("\n"), EXPECTED)
        self.assertEqual(self.runs(), [(AS_OF, 2, "success", None)])

    def test_already_sent_guard_and_force(self):
        self.send_digest()
        self.send.reset_mock()
        self.assertEqual(self.send_digest(), {
            "status": "already_sent", "digest_date": "2026-12-13", "recipients": 0,
            "errors": [], "digest_run_id": None,
        })
        self.send.assert_not_called()
        self.assertEqual(len(self.runs()), 1)

        forced = self.send_digest(force=True)
        self.assertEqual(forced["status"], "success")
        self.assertEqual(self.send.call_count, 2)
        self.assertEqual(len(self.runs()), 2)

    def test_failed_run_does_not_block_retry(self):
        self.digest_run(datetime(2026, 12, 13, 6), status="error", digest_date=AS_OF)
        self.assertEqual(self.send_digest()["status"], "success")

    def test_partial_when_one_chat_fails(self):
        self.send.side_effect = [None, RuntimeError("chat not found")]
        result = self.send_digest()
        self.assertEqual((result["status"], result["recipients"]), ("partial", 1))
        self.assertEqual(result["errors"], ["chat 222: RuntimeError: chat not found"])
        self.assertEqual(self.runs()[0][2], "partial")

    def test_missing_token_is_error_not_exception(self):
        del os.environ["TELEGRAM_BOT_TOKEN"]
        result = self.send_digest()
        self.assertEqual((result["status"], result["errors"]), ("error", ["TELEGRAM_BOT_TOKEN is not set"]))
        self.send.assert_not_called()
        self.assertEqual(self.runs()[0][2], "error")

    def test_never_raises(self):
        with mock.patch.object(digest_service, "build_morning_digest", side_effect=ValueError("boom")):
            result = self.send_digest()
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["errors"], ["Digest failed: ValueError: boom"])
        self.assertEqual(self.runs()[0][2], "error")


class SendMessageTests(unittest.TestCase):
    """telegram_bot_service.send_message with a fake Bot (no network)."""

    def fake_bot(self, side_effects):
        calls = []

        class FakeBot:
            def __init__(self, token):
                self.token = token

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def send_message(self, **kwargs):
                calls.append(kwargs)
                effect = side_effects.pop(0) if side_effects else None
                if effect:
                    raise effect

        return FakeBot, calls

    def test_markdown_rejected_resends_plain(self):
        from telegram.error import BadRequest
        FakeBot, calls = self.fake_bot([BadRequest("Can't parse entities: can't find end of the entity")])
        with mock.patch.object(tg, "Bot", FakeBot), \
             mock.patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "t"}):
            tg.send_message("111", "*hi")
        self.assertEqual(calls, [
            {"chat_id": "111", "text": "*hi", "parse_mode": "Markdown"},
            {"chat_id": "111", "text": "*hi"},
        ])

    def test_other_errors_raise(self):
        from telegram.error import BadRequest
        FakeBot, calls = self.fake_bot([BadRequest("Chat not found")])
        with mock.patch.object(tg, "Bot", FakeBot), \
             mock.patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "t"}):
            with self.assertRaises(BadRequest):
                tg.send_message("111", "hi")
        self.assertEqual(len(calls), 1)

    def test_missing_token_raises(self):
        with mock.patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": ""}):
            with self.assertRaises(RuntimeError):
                tg.send_message("111", "hi")


class JobRouteTests(FullFixtureCase):
    def setUp(self):
        super().setUp()
        os.environ["JOBS_TOKEN"] = "s3cret"
        os.environ["TELEGRAM_BOT_TOKEN"] = "test-token"
        os.environ["TELEGRAM_CHAT_ID"] = "111"
        p = mock.patch.object(tg, "send_message")
        self.send = p.start(); self.addCleanup(p.stop)
        from routes import jobs_auth
        p = mock.patch.object(jobs_auth, "_ENV_FILE", digest_service.Path(self.tmp.name) / "no.env")
        p.start(); self.addCleanup(p.stop)
        from routes.sync import jobs_router
        app = FastAPI()
        app.include_router(jobs_router)
        self.client = TestClient(app)

    def test_requires_jobs_token(self):
        self.assertEqual(self.client.post("/jobs/morning-digest").status_code, 401)
        self.send.assert_not_called()

    def test_send_then_already_sent_then_force(self):
        headers = {"X-Jobs-Token": "s3cret"}
        self.assertEqual(self.client.post("/jobs/morning-digest", headers=headers).json()["status"], "success")
        self.assertEqual(self.client.post("/jobs/morning-digest", headers=headers).json()["status"], "already_sent")
        self.assertEqual(
            self.client.post("/jobs/morning-digest?force=true", headers=headers).json()["status"], "success")
        self.assertEqual(self.send.call_count, 2)


class DigestCommandTests(FullFixtureCase):
    def test_digest_command_replies_to_requester_without_recording(self):
        update = mock.MagicMock()
        update.message.reply_text = mock.AsyncMock()
        with mock.patch.object(tg, "_allowed", return_value=True), \
             mock.patch("services.digest_service.date") as fake_date, \
             mock.patch("services.digest_service.datetime") as fake_dt, \
             mock.patch.object(tg, "send_message") as send:
            fake_date.today.return_value = AS_OF
            fake_dt.now.return_value = NOW
            asyncio.run(tg.cmd_digest(update, None))
        update.message.reply_text.assert_awaited_once()
        self.assertEqual(update.message.reply_text.call_args.args[0].split("\n"), EXPECTED)
        self.assertEqual(update.message.reply_text.call_args.kwargs, {"parse_mode": "Markdown"})
        send.assert_not_called()
        self.assertEqual(self.sql("SELECT COUNT(*) FROM digest_runs"), [(0,)])

    def test_disallowed_chat_gets_nothing(self):
        update = mock.MagicMock()
        update.message.reply_text = mock.AsyncMock()
        with mock.patch.object(tg, "_allowed", return_value=False):
            asyncio.run(tg.cmd_digest(update, None))
        update.message.reply_text.assert_not_called()


if __name__ == "__main__":
    unittest.main()
