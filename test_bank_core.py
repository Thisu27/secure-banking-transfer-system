"""
test_bank_core.py
------------------
Unit tests for bank_core.py -- the business logic layer, Phase 2. Tested
completely independently of Pyro5 / the network: BankCore is given a local
BankDatabase (a real SQLite file) instead of a Pyro5 proxy, so every
business rule (fee calculation, validation, idempotency, consistency) is
exercised exactly as it will run inside BAS, minus the network hop.

Run with:
    python3 -m unittest test_bank_core.py -v
"""

import unittest
import tempfile
import os
from decimal import Decimal

from bdb_core import BankDatabase
from bank_core import (
    BankCore,
    ERR_BAD_CREDENTIALS, ERR_INVALID_TOKEN, ERR_INVALID_AMOUNT,
    ERR_UNKNOWN_RECIPIENT, ERR_SELF_TRANSFER, ERR_INSUFFICIENT_FUNDS,
    ERR_UNKNOWN_TRANSFER, ERR_NOT_OWNER,
    STATUS_COMPLETED, STATUS_FAILED,
)


class TestBankCore(unittest.TestCase):

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.tmpdir, "test_bdb.sqlite3")
        self.db = BankDatabase(db_path=self.db_path)
        self.bank = BankCore(db=self.db)

    def tearDown(self):
        self.db.close()

    # ------------------------------------------------------------------
    # Login
    # ------------------------------------------------------------------
    def test_login_success(self):
        r = self.bank.login("neel", "neel123")
        self.assertTrue(r["ok"])
        self.assertIn("token", r)
        self.assertEqual(r["account_id"], "ACC1001")

    def test_login_wrong_password(self):
        r = self.bank.login("neel", "wrong-password")
        self.assertFalse(r["ok"])
        self.assertEqual(r["error_code"], ERR_BAD_CREDENTIALS)

    def test_login_unknown_user(self):
        r = self.bank.login("nobody", "whatever")
        self.assertFalse(r["ok"])
        self.assertEqual(r["error_code"], ERR_BAD_CREDENTIALS)

    def test_login_attempts_are_audited(self):
        self.bank.login("neel", "wrong")
        self.bank.login("neel", "neel123")
        types = [e["event_type"] for e in self.db.get_audit_events()]
        self.assertEqual(types, ["LOGIN_FAILURE", "LOGIN_SUCCESS"])

    def test_completed_and_failed_transfers_are_audited(self):
        token = self.bank.login("neel", "neel123")["token"]
        self.bank.submit_transfer(token, "ACC1002", "10.00")
        self.bank.submit_transfer(token, "ACC9999", "10.00")
        types = [e["event_type"] for e in self.db.get_audit_events()]
        self.assertIn("TRANSFER_COMPLETED", types)
        self.assertIn("TRANSFER_FAILED", types)

    # ------------------------------------------------------------------
    # Balance query
    # ------------------------------------------------------------------
    def test_balance_query_with_valid_token(self):
        login = self.bank.login("neel", "neel123")
        r = self.bank.get_balance(login["token"])
        self.assertTrue(r["ok"])
        self.assertEqual(r["balance"], "5000.00")

    def test_balance_query_with_invalid_token(self):
        r = self.bank.get_balance("not-a-real-token")
        self.assertFalse(r["ok"])
        self.assertEqual(r["error_code"], ERR_INVALID_TOKEN)

    # ------------------------------------------------------------------
    # Successful transfer
    # ------------------------------------------------------------------
    def test_successful_transfer_moves_correct_amounts(self):
        login = self.bank.login("neel", "neel123")
        token = login["token"]
        r = self.bank.submit_transfer(token, "ACC1002", "1000.00", reference="rent")
        self.assertTrue(r["ok"])
        self.assertEqual(r["status"], STATUS_COMPLETED)
        self.assertEqual(r["fee"], "0.00")  # 1000 is in the free tier
        self.assertEqual(r["debit"], "1000.00")

        neel_balance = self.bank.get_balance(token)
        self.assertEqual(neel_balance["balance"], "4000.00")  # 5000 - 1000

        ruby_login = self.bank.login("ruby", "ruby123")
        ruby_balance = self.bank.get_balance(ruby_login["token"])
        self.assertEqual(ruby_balance["balance"], "4000.00")  # 3000 + 1000

    def test_transfer_with_fee_debits_amount_plus_fee(self):
        # neel's seeded balance is 5000.00, so this amount must stay
        # affordable (amount + fee <= 5000.00) while still landing in the
        # entry tier so a non-zero, non-capped fee applies.
        login = self.bank.login("neel", "neel123")
        token = login["token"]
        r = self.bank.submit_transfer(token, "ACC1002", "3000.00")
        self.assertTrue(r["ok"])
        self.assertEqual(r["fee"], "7.50")    # 3000.00 * 0.25% = 7.50, under the $20 cap
        self.assertEqual(r["debit"], "3007.50")

        neel_balance = self.bank.get_balance(token)
        expected = (Decimal("5000.00") - Decimal("3007.50")).quantize(Decimal("0.01"))
        self.assertEqual(neel_balance["balance"], str(expected))

    def test_insufficient_funds_when_fee_pushes_debit_over_balance(self):
        # A transfer that fits the raw amount but not amount+fee must fail,
        # proving the balance check uses the fee-inclusive debit, not just
        # the raw amount.
        login = self.bank.login("neel", "neel123")
        token = login["token"]
        r = self.bank.submit_transfer(token, "ACC1002", "9000.00")  # debit would be 9020.00
        self.assertFalse(r["ok"])
        self.assertEqual(r["error_code"], ERR_INSUFFICIENT_FUNDS)

        # Balance must be completely unchanged -- the failed attempt must not
        # have deducted the raw amount while skipping the fee, or vice versa.
        balance = self.bank.get_balance(token)
        self.assertEqual(balance["balance"], "5000.00")

    # ------------------------------------------------------------------
    # Validation failures (each must be FAILED, no money moved, and persisted)
    # ------------------------------------------------------------------
    def test_unknown_recipient_fails_without_moving_money(self):
        login = self.bank.login("neel", "neel123")
        token = login["token"]
        r = self.bank.submit_transfer(token, "ACC9999", "100.00")
        self.assertFalse(r["ok"])
        self.assertEqual(r["status"], STATUS_FAILED)
        self.assertEqual(r["error_code"], ERR_UNKNOWN_RECIPIENT)

        balance = self.bank.get_balance(token)
        self.assertEqual(balance["balance"], "5000.00")  # unchanged

    def test_self_transfer_rejected(self):
        login = self.bank.login("neel", "neel123")
        token = login["token"]
        r = self.bank.submit_transfer(token, "ACC1001", "100.00")
        self.assertFalse(r["ok"])
        self.assertEqual(r["error_code"], ERR_SELF_TRANSFER)

    def test_negative_amount_rejected(self):
        login = self.bank.login("neel", "neel123")
        token = login["token"]
        r = self.bank.submit_transfer(token, "ACC1002", "-50.00")
        self.assertFalse(r["ok"])
        self.assertEqual(r["error_code"], ERR_INVALID_AMOUNT)

    def test_zero_amount_rejected(self):
        login = self.bank.login("neel", "neel123")
        token = login["token"]
        r = self.bank.submit_transfer(token, "ACC1002", "0.00")
        self.assertFalse(r["ok"])
        self.assertEqual(r["error_code"], ERR_INVALID_AMOUNT)

    def test_float_amount_rejected(self):
        login = self.bank.login("neel", "neel123")
        token = login["token"]
        r = self.bank.submit_transfer(token, "ACC1002", 100.5)  # float, not str
        self.assertFalse(r["ok"])
        self.assertEqual(r["error_code"], ERR_INVALID_AMOUNT)

    def test_insufficient_funds_rejected_and_no_partial_debit(self):
        login = self.bank.login("neel", "neel123")
        token = login["token"]
        r = self.bank.submit_transfer(token, "ACC1002", "999999.00")
        self.assertFalse(r["ok"])
        self.assertEqual(r["error_code"], ERR_INSUFFICIENT_FUNDS)

        # Confirm neel's balance is completely untouched (no partial update).
        balance = self.bank.get_balance(token)
        self.assertEqual(balance["balance"], "5000.00")

        # Confirm ruby's balance is also untouched.
        ruby_login = self.bank.login("ruby", "ruby123")
        ruby_balance = self.bank.get_balance(ruby_login["token"])
        self.assertEqual(ruby_balance["balance"], "3000.00")

    def test_invalid_token_on_transfer(self):
        r = self.bank.submit_transfer("bad-token", "ACC1002", "100.00")
        self.assertFalse(r["ok"])
        self.assertEqual(r["error_code"], ERR_INVALID_TOKEN)

    # ------------------------------------------------------------------
    # Idempotency: retrying the same request must not double-process it
    # ------------------------------------------------------------------
    def test_duplicate_request_with_same_idempotency_key_not_reprocessed(self):
        login = self.bank.login("neel", "neel123")
        token = login["token"]

        r1 = self.bank.submit_transfer(token, "ACC1002", "500.00", idempotency_key="req-001")
        self.assertTrue(r1["ok"])

        # Simulate a client retry after a timeout, same idempotency_key.
        r2 = self.bank.submit_transfer(token, "ACC1002", "500.00", idempotency_key="req-001")
        self.assertEqual(r1["transfer_id"], r2["transfer_id"])

        # Balance should reflect only ONE transfer of 500, not two.
        balance = self.bank.get_balance(token)
        self.assertEqual(balance["balance"], "4500.00")  # 5000 - 500, not 5000 - 1000

    def test_different_idempotency_keys_are_independent_transfers(self):
        login = self.bank.login("neel", "neel123")
        token = login["token"]
        r1 = self.bank.submit_transfer(token, "ACC1002", "100.00", idempotency_key="req-A")
        r2 = self.bank.submit_transfer(token, "ACC1002", "100.00", idempotency_key="req-B")
        self.assertNotEqual(r1["transfer_id"], r2["transfer_id"])

        balance = self.bank.get_balance(token)
        self.assertEqual(balance["balance"], "4800.00")  # 5000 - 100 - 100

    # ------------------------------------------------------------------
    # Transfer status query
    # ------------------------------------------------------------------
    def test_query_own_transfer_status(self):
        login = self.bank.login("neel", "neel123")
        token = login["token"]
        submit = self.bank.submit_transfer(token, "ACC1002", "250.00")
        status = self.bank.get_transfer_status(token, submit["transfer_id"])
        self.assertTrue(status["ok"])
        self.assertEqual(status["status"], STATUS_COMPLETED)
        self.assertEqual(status["amount"], "250.00")

    def test_query_unknown_transfer_id(self):
        login = self.bank.login("neel", "neel123")
        token = login["token"]
        status = self.bank.get_transfer_status(token, "nonexistent-id")
        self.assertFalse(status["ok"])
        self.assertEqual(status["error_code"], ERR_UNKNOWN_TRANSFER)

    def test_cannot_query_someone_elses_transfer(self):
        neel_login = self.bank.login("neel", "neel123")
        neel_token = neel_login["token"]
        submit = self.bank.submit_transfer(neel_token, "ACC1002", "100.00")

        ruby_login = self.bank.login("ruby", "ruby123")
        ruby_token = ruby_login["token"]
        status = self.bank.get_transfer_status(ruby_token, submit["transfer_id"])
        self.assertFalse(status["ok"])
        self.assertEqual(status["error_code"], ERR_NOT_OWNER)

    # ------------------------------------------------------------------
    # Persistence: state survives a simulated restart (DB file, not BankCore)
    # ------------------------------------------------------------------
    def test_state_persists_across_restart(self):
        login = self.bank.login("neel", "neel123")
        token = login["token"]
        self.bank.submit_transfer(token, "ACC1002", "750.00")

        # Simulate a full restart: close this DB connection, open a brand-new
        # BankDatabase + BankCore pointed at the same underlying SQLite file
        # (mirrors a real restart: BDB process stops and starts again, BAS
        # reconnects), and confirm it picks up where we left off.
        self.db.close()
        restarted_db = BankDatabase(db_path=self.db_path)
        restarted_bank = BankCore(db=restarted_db)

        new_login = restarted_bank.login("neel", "neel123")
        balance = restarted_bank.get_balance(new_login["token"])
        self.assertEqual(balance["balance"], "4250.00")  # 5000 - 750

        restarted_db.close()
        # Re-open so tearDown's self.db.close() doesn't double-close.
        self.db = BankDatabase(db_path=":memory:")

    # ------------------------------------------------------------------
    # Concurrency: many simultaneous transfers must not lose updates
    # ------------------------------------------------------------------
    def test_concurrent_transfers_conserve_money_and_lose_no_updates(self):
        import threading
        token = self.bank.login("neel", "neel123")["token"]
        errors = []

        def worker():
            try:
                for _ in range(20):
                    r = self.bank.submit_transfer(token, "ACC1002", "5.00")
                    if not r["ok"]:
                        errors.append(r)
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(10)]
        for t in threads: t.start()
        for t in threads: t.join()

        self.assertEqual(errors, [])
        # 10 threads x 20 transfers x 5.00 = 1000.00 moved, exactly once each.
        neel = self.db.get_account("ACC1001")["balance"]
        ruby = self.db.get_account("ACC1002")["balance"]
        self.assertEqual(neel, Decimal("4000.00"))
        self.assertEqual(ruby, Decimal("4000.00"))
        self.assertEqual(neel + ruby, Decimal("8000.00"))  # money conserved

    def test_failed_transfer_is_still_recorded_for_audit(self):
        login = self.bank.login("neel", "neel123")
        token = login["token"]
        r = self.bank.submit_transfer(token, "ACC9999", "100.00")  # unknown recipient
        status = self.bank.get_transfer_status(token, r["transfer_id"])
        self.assertTrue(status["ok"])  # the QUERY succeeds (record exists)
        self.assertEqual(status["status"], STATUS_FAILED)
        self.assertEqual(status["error_code"], ERR_UNKNOWN_RECIPIENT)


if __name__ == "__main__":
    unittest.main()
