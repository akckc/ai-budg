import json
import os
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest import mock

import requests

from services import simplefin_client as sfc

FIXTURE = Path(__file__).parent / "fixtures" / "simplefin_accounts.json"
FAKE_URL = "https://user123:s3cr%40t@bridge.example/simplefin"


def load_fixture():
    return json.loads(FIXTURE.read_text())


class ParseAccountsResponseTests(unittest.TestCase):
    def setUp(self):
        self.result = sfc.parse_accounts_response(load_fixture())

    def test_accounts_and_fields(self):
        self.assertEqual(len(self.result.accounts), 2)
        acct = self.result.accounts[0]
        self.assertEqual(acct.id, "ACT-checking-001")
        self.assertEqual(acct.name, "Joint Checking")
        self.assertEqual(acct.org_name, "Capitol Federal")
        self.assertIsInstance(acct.balance, float)
        self.assertAlmostEqual(acct.balance, 2543.21)
        self.assertAlmostEqual(acct.available_balance, 2493.21)
        self.assertEqual(acct.balance_date, datetime(2025, 12, 12, 0, 0, 0))

    def test_missing_available_balance_is_none(self):
        card = self.result.accounts[1]
        self.assertIsNone(card.available_balance)
        self.assertAlmostEqual(card.balance, -312.40)
        self.assertEqual(card.transactions, [])

    def test_transactions_string_amounts_and_unix_dates(self):
        txns = self.result.accounts[0].transactions
        self.assertEqual([t.id for t in txns], ["TRN-001", "TRN-002"])
        first = txns[0]
        self.assertIsInstance(first.amount, float)
        self.assertAlmostEqual(first.amount, -45.67)
        self.assertEqual(first.posted, date(2025, 12, 11))
        self.assertEqual(first.payee, "Grocery Store")
        self.assertEqual(first.memo, "POS PURCHASE")
        self.assertFalse(first.pending)
        self.assertIsNone(txns[1].payee)
        self.assertIsNone(txns[1].memo)

    def test_pending_dropped_by_default(self):
        ids = [t.id for t in self.result.accounts[0].transactions]
        self.assertNotIn("TRN-003", ids)

    def test_pending_kept_when_requested(self):
        result = sfc.parse_accounts_response(load_fixture(), include_pending=True)
        pending = [t for t in result.accounts[0].transactions if t.id == "TRN-003"][0]
        self.assertTrue(pending.pending)
        self.assertIsNone(pending.posted)
        self.assertAlmostEqual(pending.amount, -12.50)

    def test_errors(self):
        self.assertEqual(self.result.errors, ["Connection to Example Credit Union may need attention"])

    def test_errlist_objects_and_connections_org(self):
        payload = {
            "errlist": [{"code": "con.auth", "msg": "Re-authenticate"}],
            "connections": [{"conn_id": "C1", "name": "Capitol Federal"}],
            "accounts": [{"id": "A1", "name": "Chk", "conn_id": "C1", "balance": "1",
                          "balance-date": 0, "transactions": []}],
        }
        result = sfc.parse_accounts_response(payload)
        self.assertEqual(result.errors, ["Re-authenticate"])
        self.assertEqual(result.accounts[0].org_name, "Capitol Federal")


class ConfigTests(unittest.TestCase):
    def setUp(self):
        p = mock.patch.object(sfc, "_ENV_FILE", Path("/nonexistent/.env"))
        p.start(); self.addCleanup(p.stop)

    def test_missing_env_var_clear_error(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(sfc.SimpleFINConfigError) as cm:
                sfc.fetch_accounts(date(2026, 12, 1), date(2026, 12, 3))
        self.assertIn("SIMPLEFIN_ACCESS_URL is not set", str(cm.exception))

    def test_split_credentials(self):
        base, auth = sfc._split_credentials(FAKE_URL)
        self.assertEqual(base, "https://bridge.example/simplefin")
        self.assertEqual(auth, ("user123", "s3cr@t"))

    def test_url_without_credentials_rejected(self):
        with self.assertRaises(sfc.SimpleFINConfigError) as cm:
            sfc._split_credentials("https://bridge.example/simplefin")
        self.assertNotIn("bridge.example", str(cm.exception))


class FetchAccountsTests(unittest.TestCase):
    def setUp(self):
        for p in (mock.patch.object(sfc, "_ENV_FILE", Path("/nonexistent/.env")),
                  mock.patch.dict(os.environ, {"SIMPLEFIN_ACCESS_URL": FAKE_URL})):
            p.start(); self.addCleanup(p.stop)
        sleeper = mock.patch.object(sfc.time, "sleep")
        self.sleep = sleeper.start(); self.addCleanup(sleeper.stop)

    def _resp(self, status=200, payload=None):
        r = mock.Mock(status_code=status)
        r.json.return_value = payload if payload is not None else load_fixture()
        return r

    def test_request_shape(self):
        with mock.patch.object(sfc.requests, "get", return_value=self._resp()) as get:
            result = sfc.fetch_accounts(date(2026, 12, 1), date(2026, 12, 3))
        args, kwargs = get.call_args
        self.assertEqual(args[0], "https://bridge.example/simplefin/accounts")
        self.assertEqual(kwargs["auth"], ("user123", "s3cr@t"))
        self.assertEqual(kwargs["timeout"], sfc.TIMEOUT_SECONDS)
        # start inclusive at midnight UTC; end-date exclusive = day after end_date
        self.assertEqual(kwargs["params"], {"start-date": 1796083200, "end-date": 1796342400})
        self.assertEqual(len(result.accounts), 2)

    def test_include_pending_param(self):
        with mock.patch.object(sfc.requests, "get", return_value=self._resp()) as get:
            sfc.fetch_accounts(date(2026, 12, 1), date(2026, 12, 3), include_pending=True)
        self.assertEqual(get.call_args.kwargs["params"]["pending"], 1)

    def test_network_error_does_not_leak_url(self):
        boom = requests.ConnectionError(f"Max retries exceeded with url: {FAKE_URL}/accounts")
        with mock.patch.object(sfc.requests, "get", side_effect=boom):
            with self.assertRaises(sfc.SimpleFINRequestError) as cm:
                sfc.fetch_accounts(date(2026, 12, 1), date(2026, 12, 3))
        msg = str(cm.exception)
        for secret in ("user123", "s3cr", "bridge.example"):
            self.assertNotIn(secret, msg)
        self.assertIsNone(cm.exception.__cause__)
        self.assertTrue(cm.exception.__suppress_context__)

    def test_timeout_retried_once_then_succeeds(self):
        with mock.patch.object(sfc.requests, "get",
                               side_effect=[requests.ReadTimeout("slow"), self._resp()]) as get:
            result = sfc.fetch_accounts(date(2026, 12, 1), date(2026, 12, 3))
        self.assertEqual(get.call_count, 2)
        self.sleep.assert_called_once_with(sfc.RETRY_DELAY_SECONDS)
        self.assertEqual(len(result.accounts), 2)

    def test_timeout_twice_gives_up(self):
        with mock.patch.object(sfc.requests, "get", side_effect=requests.ReadTimeout("slow")) as get:
            with self.assertRaises(sfc.SimpleFINRequestError) as cm:
                sfc.fetch_accounts(date(2026, 12, 1), date(2026, 12, 3))
        self.assertEqual(get.call_count, 1 + sfc.RETRIES)
        self.assertIn("ReadTimeout", str(cm.exception))

    def test_http_error_not_retried(self):
        with mock.patch.object(sfc.requests, "get", return_value=self._resp(status=500)) as get:
            with self.assertRaises(sfc.SimpleFINRequestError):
                sfc.fetch_accounts(date(2026, 12, 1), date(2026, 12, 3))
        self.assertEqual(get.call_count, 1)
        self.sleep.assert_not_called()

    def test_http_errors(self):
        for status, fragment in ((403, "403"), (402, "402"), (500, "HTTP 500")):
            with mock.patch.object(sfc.requests, "get", return_value=self._resp(status=status)):
                with self.assertRaises(sfc.SimpleFINRequestError) as cm:
                    sfc.fetch_accounts(date(2026, 12, 1), date(2026, 12, 3))
            self.assertIn(fragment, str(cm.exception))
            self.assertNotIn("bridge.example", str(cm.exception))


if __name__ == "__main__":
    unittest.main()
