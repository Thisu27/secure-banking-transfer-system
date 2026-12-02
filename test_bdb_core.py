"""
test_bdb_core.py
-----------------
Unit tests for bdb_core.py (the BDB storage layer), tested completely
independently of Pyro5 / the network, using a temporary SQLite file.
Run with:
    python3 -m unittest test_bdb_core.py -v
"""

import unittest
import tempfile
import os
from decimal import Decimal

from bdb_core import BankDatabase


class TestBankDatabase(unittest.TestCase):

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.tmpdir, "test_bdb.sqlite3")
        self.db = BankDatabase(db_path=self.db_path)

    def tearDown(self):
        self.db.close()

    # ------------------------------------------------------------------
    # Seeding
    # ------------------------------------------------------------------
    def test_seeded_users_and_accounts_present(self):
        neel = self.db.get_user("neel")
        self.assertIsNotNone(neel)
        self.assertEqual(neel["account_id"], "ACC1001")

        acc = self.db.get_account("ACC1001")
        self.assertEqual(acc["balance"], Decimal("5000.00"))

    def test_passwords_stored_as_salted_hashes_not_plaintext(self):
        neel = self.db.get_user("neel")
        self.assertNotIn("neel123", neel["password_hash"])
        self.assertEqual(len(neel["salt"]), 32)
        ruby = self.db.get_user("ruby")
        self.assertNotEqual(neel["salt"], ruby["salt"])  # per-user salts

    def test_audit_event_round_trip(self):
        self.db.add_audit_event("LOGIN_FAILURE", username="neel", detail="bad pw")
        events = self.db.get_audit_events()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["event_type"], "LOGIN_FAILURE")

    def test_commit_transfer_writes_audit_row_in_same_transaction(self):
        self.db.commit_transfer(transfer={
            "transfer_id": "t-aud", "sender_account": "ACC1001",
            "recipient_account": "ACC9999", "amount": Decimal("5.00"),
            "fee": Decimal("0.00"), "debit": Decimal("0.00"), "reference": "",
            "status": "FAILED", "error_code": "UNKNOWN_RECIPIENT",
            "error_message": "x", "created_at": "2026-01-01T00:00:00+00:00"})
        events = self.db.get_audit_events()
        self.assertEqual(events[-1]["event_type"], "TRANSFER_FAILED")
        self.assertIn("UNKNOWN_RECIPIENT", events[-1]["detail"])

    def test_failed_commit_rolls_back_balance_updates(self):
        # Force a failure AFTER the balance updates inside commit_transfer
        # (duplicate transfer_id violates the primary key). The whole
        # transaction must roll back: neither balance may change.
        rec = {"transfer_id": "dup", "sender_account": "ACC1001",
               "recipient_account": "ACC1002", "amount": Decimal("100.00"),
               "fee": Decimal("0.00"), "debit": Decimal("100.00"), "reference": "",
               "status": "COMPLETED", "error_code": None, "error_message": None,
               "created_at": "2026-01-01T00:00:00+00:00"}
        self.db.commit_transfer(rec, sender_account_id="ACC1001",
                                sender_new_balance=Decimal("4900.00"),
                                recipient_account_id="ACC1002",
                                recipient_new_balance=Decimal("3100.00"))
        import sqlite3
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.commit_transfer(rec, sender_account_id="ACC1001",
                                    sender_new_balance=Decimal("4800.00"),
                                    recipient_account_id="ACC1002",
                                    recipient_new_balance=Decimal("3200.00"))
        self.assertEqual(self.db.get_account("ACC1001")["balance"], Decimal("4900.00"))
        self.assertEqual(self.db.get_account("ACC1002")["balance"], Decimal("3100.00"))

    def test_unknown_user_returns_none(self):
        self.assertIsNone(self.db.get_user("nobody"))

    def test_unknown_account_returns_none(self):
        self.assertIsNone(self.db.get_account("ACC9999"))

    def test_reopening_existing_db_file_does_not_reseed(self):
        # Change neel's balance, close, reopen pointed at the same file.
        self.db.commit_transfer(
            transfer={
                "transfer_id": "t1", "sender_account": "ACC1001",
                "recipient_account": "ACC1002", "amount": Decimal("100.00"),
                "fee": Decimal("0.00"), "debit": Decimal("100.00"),
                "reference": "", "status": "COMPLETED",
                "error_code": None, "error_message": None,
                "created_at": "2026-01-01T00:00:00+00:00",
            },
            sender_account_id="ACC1001", sender_new_balance=Decimal("4900.00"),
            recipient_account_id="ACC1002", recipient_new_balance=Decimal("3100.00"),
        )
        self.db.close()

        reopened = BankDatabase(db_path=self.db_path)
        acc = reopened.get_account("ACC1001")
        self.assertEqual(acc["balance"], Decimal("4900.00"))  # not reset to 5000
        reopened.close()
        # Re-point self.db so tearDown's close() doesn't double-close.
        self.db = BankDatabase(db_path=":memory:")

    # ------------------------------------------------------------------
    # Sessions
    # ------------------------------------------------------------------
    def test_create_and_get_session(self):
        self.db.create_session("tok-1", "neel", "ACC1001")
        session = self.db.get_session("tok-1")
        self.assertEqual(session, {"username": "neel", "account_id": "ACC1001"})

    def test_unknown_session_token_returns_none(self):
        self.assertIsNone(self.db.get_session("not-a-real-token"))

    # ------------------------------------------------------------------
    # commit_transfer: successful transfer updates both balances atomically
    # ------------------------------------------------------------------
    def test_commit_successful_transfer_updates_both_balances(self):
        self.db.commit_transfer(
            transfer={
                "transfer_id": "t-success", "sender_account": "ACC1001",
                "recipient_account": "ACC1002", "amount": Decimal("1000.00"),
                "fee": Decimal("0.00"), "debit": Decimal("1000.00"),
                "reference": "rent", "status": "COMPLETED",
                "error_code": None, "error_message": None,
                "created_at": "2026-01-01T00:00:00+00:00",
            },
            idempotency_key="idem-1",
            sender_account_id="ACC1001", sender_new_balance=Decimal("4000.00"),
            recipient_account_id="ACC1002", recipient_new_balance=Decimal("4000.00"),
        )

        self.assertEqual(self.db.get_account("ACC1001")["balance"], Decimal("4000.00"))
        self.assertEqual(self.db.get_account("ACC1002")["balance"], Decimal("4000.00"))

        t = self.db.get_transfer("t-success")
        self.assertEqual(t["status"], "COMPLETED")
        self.assertEqual(t["amount"], Decimal("1000.00"))
        self.assertEqual(t["reference"], "rent")

        self.assertEqual(self.db.get_idempotent_transfer_id("idem-1"), "t-success")

    # ------------------------------------------------------------------
    # commit_transfer: failed transfer records audit trail, no balance change
    # ------------------------------------------------------------------
    def test_commit_failed_transfer_does_not_change_balances(self):
        self.db.commit_transfer(
            transfer={
                "transfer_id": "t-fail", "sender_account": "ACC1001",
                "recipient_account": "ACC9999", "amount": Decimal("100.00"),
                "fee": Decimal("0.00"), "debit": Decimal("0.00"),
                "reference": "", "status": "FAILED",
                "error_code": "UNKNOWN_RECIPIENT",
                "error_message": "Recipient account 'ACC9999' does not exist.",
                "created_at": "2026-01-01T00:00:00+00:00",
            },
        )

        self.assertEqual(self.db.get_account("ACC1001")["balance"], Decimal("5000.00"))

        t = self.db.get_transfer("t-fail")
        self.assertEqual(t["status"], "FAILED")
        self.assertEqual(t["error_code"], "UNKNOWN_RECIPIENT")

    def test_get_unknown_transfer_returns_none(self):
        self.assertIsNone(self.db.get_transfer("nonexistent-id"))

    def test_idempotency_key_not_set_when_omitted(self):
        self.db.commit_transfer(
            transfer={
                "transfer_id": "t-no-idem", "sender_account": "ACC1001",
                "recipient_account": "ACC1002", "amount": Decimal("50.00"),
                "fee": Decimal("0.00"), "debit": Decimal("50.00"),
                "reference": "", "status": "COMPLETED",
                "error_code": None, "error_message": None,
                "created_at": "2026-01-01T00:00:00+00:00",
            },
            sender_account_id="ACC1001", sender_new_balance=Decimal("4950.00"),
            recipient_account_id="ACC1002", recipient_new_balance=Decimal("3050.00"),
        )
        self.assertIsNone(self.db.get_idempotent_transfer_id("never-set"))


if __name__ == "__main__":
    unittest.main()
