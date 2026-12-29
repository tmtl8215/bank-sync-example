"""Offline tests: fictional data, fake API, in-memory database."""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import duckdb

import sync
from eb_client import EnableBanking
from payee import extract_payee

ACC = {"uid": "acc-1", "iban": None, "currency": "EUR"}


def tx(ref, amount, label, status="BOOK", side="DBIT", day="2026-01-10"):
    return {"entry_reference": ref, "transaction_amount": {"amount": str(amount), "currency": "EUR"},
            "credit_debit_indicator": side, "remittance_information": [label], "booking_date": day, "status": status}


class FakeBank:
    def __init__(self, txs):
        self.txs, self.since = txs, None

    def account_details(self, uid):
        return {"product": "Test account", "cash_account_type": "CACC"}

    def balances(self, uid):
        return [{"balance_type": "CLBD", "balance_amount": {"amount": "100.00", "currency": "EUR"}}]

    def transactions(self, uid, since):
        self.since = since
        return iter(self.txs)


class SyncTest(unittest.TestCase):
    def setUp(self):
        self.con = duckdb.connect(":memory:")
        self.con.execute(sync.SCHEMA)
        sync.load_rules(self.con)
        self.con.execute(sync.VIEW)

    def tearDown(self):
        self.con.close()

    def run_sync(self, *txs, since=None):
        bank = FakeBank(list(txs))
        sync.sync_account(bank, self.con, dict(ACC), since)
        return bank

    def rows(self, sql):
        return self.con.execute(sql).fetchall()

    def test_running_twice_creates_no_duplicate(self):
        t = tx("a", 12.5, "CARTE X0000 09/01 EXAMPLE MARKET")
        self.run_sync(t)
        self.run_sync(t)
        self.assertEqual(self.rows("SELECT count(*), sum(amount) FROM transactions"), [(1, -12.5)])

    def test_pending_transaction_is_replaced_once_booked(self):
        self.run_sync(tx("pending-id", 20, "EXAMPLE MARKET", status="PDNG"))
        self.run_sync(tx("booked-id", 20, "EXAMPLE MARKET"))
        self.assertEqual(self.rows("SELECT tx_key, status FROM transactions"), [("acc-1:booked-id", "BOOK")])

    def test_incremental_run_restarts_15_days_back(self):
        self.run_sync(tx("a", 1, "EXAMPLE", day="2026-01-20"), since="2026-01-01")
        self.assertEqual(self.run_sync().since, "2026-01-05")

    def test_debits_are_negative_and_credits_positive(self):
        self.run_sync(tx("a", 5, "EXAMPLE"), tx("b", 7, "SALARY", side="CRDT"))
        self.assertEqual(self.rows("SELECT amount FROM transactions ORDER BY amount"), [(-5.0,), (7.0,)])

    def test_missing_reference_gives_a_stable_key(self):
        t = tx(None, 3, "EXAMPLE")
        self.assertEqual(sync.normalize_tx("x", t)["tx_key"], sync.normalize_tx("x", t)["tx_key"])

    def test_first_category_rule_wins_and_sign_is_checked(self):
        self.run_sync(tx("a", 9, "CARTE X0000 09/01 EXAMPLE MARKET"), tx("b", 7, "SALARY", side="CRDT"),
                      tx("c", 2, "SALARY"))
        self.assertEqual(self.rows("SELECT category FROM v_transactions ORDER BY tx_key"),
                         [("Groceries",), ("Income",), ("Non catégorisé",)])


class PayeeTest(unittest.TestCase):
    def test_labels(self):
        for label, expected in [("CARTE X0000 09/01 EXAMPLE MARKET", "Example Market"),
                                ("CARTE X0000 09/01 PAYPAL *EXAMPLE SHOP", "Example Shop (PayPal)"),
                                ("CARTE X0000 RETRAIT DAB 09/01", "Retrait DAB"), (None, None)]:
            with self.subTest(label=label):
                self.assertEqual(extract_payee(label), expected)


class ApiTest(unittest.TestCase):
    def test_all_pages_are_read(self):
        api = EnableBanking({"application_id": "test", "_private_key": "unused"})
        pages = [{"transactions": [1, 2], "continuation_key": "next"}, {"transactions": [3]}]
        with mock.patch.object(api, "_request", side_effect=pages) as req:
            self.assertEqual(list(api.transactions("acc-1", "2026-01-01")), [1, 2, 3])
        self.assertEqual(req.call_count, 2)


if __name__ == "__main__":
    unittest.main()
