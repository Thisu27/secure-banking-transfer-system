"""
bank_core.py
------------
Core banking business logic for the BAS (Bank Application Server), Phase 2.

This module is deliberately independent of Pyro5 / any RPC framework, so the
business rules (authentication, validation, fee calculation, balance
consistency, idempotency) can be unit-tested directly in plain Python,
without needing a running server or network connection.

bas_server.py wraps this class with @Pyro5.api.expose and exposes its
methods remotely; it should contain no business logic of its own.

Persistence model (Phase 2):
    All state (users, accounts, sessions, transfers, idempotency keys) now
    lives in the BDB (Bank Database) server, not in this process. BankCore
    takes a `db` object in its constructor -- anything implementing the same
    method surface as bdb_core.BankDatabase -- and never touches a local
    dict or local file itself. In production, BAS passes in a Pyro5 Proxy
    pointed at the BDB server (see bas_server.py), so every read/write
    crosses the network to the storage tier. In tests, a local in-process
    BankDatabase (SQLite file) is passed in instead, which exercises all the
    exact same business logic without needing Pyro5 at all.

    This keeps the required three-tier separation:
        BC (client)  -->  BAS (this class's business logic)  -->  BDB (storage)

Concurrency model:
    A single process-wide lock (self._lock) still serialises every
    state-changing operation within THIS BAS process, exactly as in Phase 1.
    Because there is only one BAS process in this design (the brief does not
    require multiple BAS instances), this lock is still sufficient to
    guarantee no lost updates: two concurrent transfer requests touching the
    same account cannot interleave on the BAS side, and the BDB server's own
    internal lock (see bdb_core.BankDatabase) guarantees the underlying
    writes land atomically too. This two-layer locking is documented as a
    design decision in the written report.
"""

import secrets
import uuid
import threading
from datetime import datetime, timezone
from decimal import Decimal

from fee_calculator import calculate_fee, to_money, FeeCalculationError
from security import verify_password


# ---------------------------------------------------------------------------
# Error codes returned to callers (used by both BAS server and BC client to
# decide what to show the user). Kept as plain strings so they serialise
# cleanly over Pyro5 without needing custom exception classes on both ends.
# ---------------------------------------------------------------------------
ERR_BAD_CREDENTIALS = "BAD_CREDENTIALS"
ERR_INVALID_TOKEN = "INVALID_TOKEN"
ERR_INVALID_AMOUNT = "INVALID_AMOUNT"
ERR_UNKNOWN_RECIPIENT = "UNKNOWN_RECIPIENT"
ERR_SELF_TRANSFER = "SELF_TRANSFER_NOT_ALLOWED"
ERR_INSUFFICIENT_FUNDS = "INSUFFICIENT_FUNDS"
ERR_UNKNOWN_TRANSFER = "UNKNOWN_TRANSFER"
ERR_NOT_OWNER = "NOT_TRANSFER_OWNER"

STATUS_PENDING = "PENDING"
STATUS_COMPLETED = "COMPLETED"
STATUS_FAILED = "FAILED"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class BankCore:
    def __init__(self, db):
        """
        db: an object implementing the same methods as bdb_core.BankDatabase
            (get_user, get_account, create_session, get_session,
            get_idempotent_transfer_id, get_transfer, commit_transfer).
            Either a local BankDatabase instance (tests, or a combined
            single-machine run) or a Pyro5 Proxy pointed at a running BDB
            server (production BAS).
        """
        self.db = db
        # Still serialises every state-changing call made THROUGH THIS BAS
        # process, same guarantee as Phase 1 -- see module docstring.
        self._lock = threading.RLock()

    # ------------------------------------------------------------------
    # Authentication
    # ------------------------------------------------------------------
    def login(self, username: str, password: str) -> dict:
        with self._lock:
            user = self.db.get_user(username)
            # Passwords are stored as salted PBKDF2 hashes and compared in
            # constant time. The same generic error is returned whether the
            # username or the password was wrong (no user enumeration).
            if user is None or not verify_password(password, user["salt"], user["password_hash"]):
                self.db.add_audit_event("LOGIN_FAILURE", username=username,
                                        detail="invalid username or password")
                return {"ok": False, "error_code": ERR_BAD_CREDENTIALS,
                        "error_message": "Invalid username or password."}

            token = secrets.token_hex(16)
            self.db.create_session(token, username, user["account_id"])
            self.db.add_audit_event("LOGIN_SUCCESS", username=username,
                                    account_id=user["account_id"], detail="session created")
            return {"ok": True, "token": token, "account_id": user["account_id"]}

    def _require_session(self, token: str):
        return self.db.get_session(token)

    # ------------------------------------------------------------------
    # Balance query
    # ------------------------------------------------------------------
    def get_balance(self, token: str) -> dict:
        with self._lock:
            session = self._require_session(token)
            if session is None:
                return {"ok": False, "error_code": ERR_INVALID_TOKEN,
                        "error_message": "Session token is invalid or expired. Please log in again."}

            account = self.db.get_account(session["account_id"])
            return {"ok": True, "account_id": session["account_id"],
                    "balance": str(account["balance"])}

    # ------------------------------------------------------------------
    # Transfer submission
    # ------------------------------------------------------------------
    def submit_transfer(self, token: str, recipient_account_id: str, amount,
                         reference: str = "", idempotency_key: str = None) -> dict:
        with self._lock:
            session = self._require_session(token)
            if session is None:
                return {"ok": False, "error_code": ERR_INVALID_TOKEN,
                        "error_message": "Session token is invalid or expired. Please log in again."}

            sender_account_id = session["account_id"]

            # --- Idempotency check: if this exact request was already
            # processed (client retried after a timeout, for example),
            # return the original result instead of processing it again.
            if idempotency_key:
                existing_transfer_id = self.db.get_idempotent_transfer_id(idempotency_key)
                if existing_transfer_id is not None:
                    return self._transfer_result_response(existing_transfer_id)

            transfer_id = uuid.uuid4().hex

            # --- Validation: recipient must exist and not be the sender.
            recipient_account = self.db.get_account(recipient_account_id)
            if recipient_account is None:
                return self._record_failed_transfer(
                    transfer_id, sender_account_id, recipient_account_id,
                    amount_raw=amount, reference=reference,
                    error_code=ERR_UNKNOWN_RECIPIENT,
                    error_message=f"Recipient account '{recipient_account_id}' does not exist.",
                    idempotency_key=idempotency_key,
                )
            if recipient_account_id == sender_account_id:
                return self._record_failed_transfer(
                    transfer_id, sender_account_id, recipient_account_id,
                    amount_raw=amount, reference=reference,
                    error_code=ERR_SELF_TRANSFER,
                    error_message="Cannot transfer to your own account.",
                    idempotency_key=idempotency_key,
                )

            # --- Validation: amount must be a clean, positive 2-dp value.
            try:
                fee_result = calculate_fee(amount)
            except FeeCalculationError as exc:
                return self._record_failed_transfer(
                    transfer_id, sender_account_id, recipient_account_id,
                    amount_raw=amount, reference=reference,
                    error_code=ERR_INVALID_AMOUNT, error_message=str(exc),
                    idempotency_key=idempotency_key,
                )
            if fee_result["amount"] == Decimal("0.00"):
                return self._record_failed_transfer(
                    transfer_id, sender_account_id, recipient_account_id,
                    amount_raw=amount, reference=reference,
                    error_code=ERR_INVALID_AMOUNT,
                    error_message="Transfer amount must be greater than zero.",
                    idempotency_key=idempotency_key,
                )

            sender_account = self.db.get_account(sender_account_id)
            debit = fee_result["debit"]

            # --- Consistency check: sufficient balance?
            if sender_account["balance"] < debit:
                return self._record_failed_transfer(
                    transfer_id, sender_account_id, recipient_account_id,
                    amount_raw=amount, reference=reference,
                    error_code=ERR_INSUFFICIENT_FUNDS,
                    error_message=(
                        f"Insufficient funds: balance {sender_account['balance']} "
                        f"is less than required debit {debit}."
                    ),
                    fee_result=fee_result,
                    idempotency_key=idempotency_key,
                )

            # --- All checks passed: compute new balances and commit the
            # transfer + both balance updates in ONE atomic call to the BDB
            # server, so no other request can ever see a half-applied
            # transfer (e.g. sender debited but recipient not yet credited).
            new_sender_balance = (sender_account["balance"] - debit).quantize(Decimal("0.01"))
            new_recipient_balance = (recipient_account["balance"] + fee_result["credit"]).quantize(Decimal("0.01"))

            transfer_record = {
                "transfer_id": transfer_id,
                "sender_account": sender_account_id,
                "recipient_account": recipient_account_id,
                "amount": fee_result["amount"],
                "fee": fee_result["fee"],
                "debit": debit,
                "reference": reference or "",
                "status": STATUS_COMPLETED,
                "error_code": None,
                "error_message": None,
                "created_at": _now_iso(),
            }

            self.db.commit_transfer(
                transfer=transfer_record,
                idempotency_key=idempotency_key,
                sender_account_id=sender_account_id, sender_new_balance=new_sender_balance,
                recipient_account_id=recipient_account_id, recipient_new_balance=new_recipient_balance,
            )

            return self._transfer_result_response(transfer_id)

    def _record_failed_transfer(self, transfer_id, sender_account_id, recipient_account_id,
                                 amount_raw, reference, error_code, error_message,
                                 fee_result=None, idempotency_key=None):
        """
        Persist a FAILED transfer record for audit purposes (brief requires every
        transfer to be persisted, and FAILED is an explicit status), without
        moving any money.
        """
        # Best-effort to record a normalised amount for the audit trail; fall
        # back to zero if it couldn't be parsed as money at all.
        try:
            amount_value = to_money(amount_raw)
        except Exception:
            amount_value = Decimal("0.00")

        transfer_record = {
            "transfer_id": transfer_id,
            "sender_account": sender_account_id,
            "recipient_account": recipient_account_id,
            "amount": amount_value,
            "fee": fee_result["fee"] if fee_result else Decimal("0.00"),
            "debit": Decimal("0.00"),
            "reference": reference or "",
            "status": STATUS_FAILED,
            "error_code": error_code,
            "error_message": error_message,
            "created_at": _now_iso(),
        }

        self.db.commit_transfer(transfer=transfer_record, idempotency_key=idempotency_key)
        return self._transfer_result_response(transfer_id)

    def _transfer_result_response(self, transfer_id: str) -> dict:
        t = self.db.get_transfer(transfer_id)
        return {
            "ok": t["status"] == STATUS_COMPLETED,
            "transfer_id": t["transfer_id"],
            "status": t["status"],
            "amount": str(t["amount"]),
            "fee": str(t["fee"]),
            "debit": str(t["debit"]),
            "error_code": t["error_code"],
            "error_message": t["error_message"],
        }

    # ------------------------------------------------------------------
    # Transfer status query
    # ------------------------------------------------------------------
    def get_transfer_status(self, token: str, transfer_id: str) -> dict:
        with self._lock:
            session = self._require_session(token)
            if session is None:
                return {"ok": False, "error_code": ERR_INVALID_TOKEN,
                        "error_message": "Session token is invalid or expired. Please log in again."}

            t = self.db.get_transfer(transfer_id)
            if t is None:
                return {"ok": False, "error_code": ERR_UNKNOWN_TRANSFER,
                        "error_message": f"No transfer found with ID '{transfer_id}'."}

            # Only the sender who created the transfer may query its status.
            if t["sender_account"] != session["account_id"]:
                return {"ok": False, "error_code": ERR_NOT_OWNER,
                        "error_message": "You are not authorised to view this transfer."}

            return {
                "ok": True,
                "transfer_id": t["transfer_id"],
                "status": t["status"],
                "sender_account": t["sender_account"],
                "recipient_account": t["recipient_account"],
                "amount": str(t["amount"]),
                "fee": str(t["fee"]),
                "debit": str(t["debit"]),
                "reference": t["reference"],
                "error_code": t["error_code"],
                "error_message": t["error_message"],
                "created_at": t["created_at"],
            }
