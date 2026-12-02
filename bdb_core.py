"""
bdb_core.py
-----------
Core data-access layer for the BDB (Bank Database) server, Phase 2.

This module owns ALL persistent state for the banking system (users,
accounts, sessions, transfers, idempotency keys) in a local SQLite database.
It contains NO business logic (no fee calculation, no validation, no
authentication decisions) -- that stays in bank_core.py / BankCore, which
runs inside the BAS (Application) server. This module's only job is to
store and retrieve data correctly and atomically.

This keeps the three-tier separation required by the brief:
    BC (client)  -->  BAS (application/business logic)  -->  BDB (storage)
The BC client never talks to this module directly; only BAS does, over its
own Pyro5 connection to the BDB server (see bdb_server.py).

This module has no dependency on Pyro5 and can be fully unit-tested on its
own with a plain SQLite file (see test_bdb_core.py).

Concurrency: every method that reads-then-writes, or writes more than one
table, is wrapped in a single sqlite3 transaction AND an additional
threading.RLock, so that two overlapping calls (the Pyro5 Daemon may serve
them on different threads) cannot interleave and corrupt data. This mirrors
the same no-lost-updates guarantee bank_core.py already provides on top of
this layer.
"""

import sqlite3
import threading
from datetime import datetime, timezone
from decimal import Decimal

from security import new_salt, hash_password


TWO_PLACES = Decimal("0.01")


def _row_to_account(row) -> dict:
    return {"account_id": row[0], "owner": row[1], "balance": Decimal(row[2])}


def _row_to_user(row) -> dict:
    return {"username": row[0], "password_hash": row[1], "salt": row[2],
            "account_id": row[3]}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _row_to_transfer(row) -> dict:
    return {
        "transfer_id": row[0],
        "sender_account": row[1],
        "recipient_account": row[2],
        "amount": Decimal(row[3]),
        "fee": Decimal(row[4]),
        "debit": Decimal(row[5]),
        "reference": row[6] or "",
        "status": row[7],
        "error_code": row[8],
        "error_message": row[9],
        "created_at": row[10],
    }


class BankDatabase:
    """
    SQLite-backed storage for the banking system. One instance owns one
    database file (or ':memory:' for tests). Safe to call from multiple
    threads.
    """

    def __init__(self, db_path: str = "bdb_data.sqlite3"):
        self.db_path = db_path
        self._lock = threading.RLock()
        # check_same_thread=False: the Pyro5 Daemon may dispatch different
        # calls on different threads; our own RLock serialises all writes,
        # and sqlite3's own transaction handling covers the rest.
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.execute("PRAGMA foreign_keys = ON;")
        self._create_schema()
        self._seed_if_empty()

    # ------------------------------------------------------------------
    # Schema / seeding
    # ------------------------------------------------------------------
    def _create_schema(self):
        with self._lock, self._conn:
            self._conn.executescript("""
                CREATE TABLE IF NOT EXISTS users (
                    username      TEXT PRIMARY KEY,
                    password_hash TEXT NOT NULL,
                    salt          TEXT NOT NULL,
                    account_id    TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS accounts (
                    account_id TEXT PRIMARY KEY,
                    owner      TEXT NOT NULL,
                    balance    TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS sessions (
                    token      TEXT PRIMARY KEY,
                    username   TEXT NOT NULL,
                    account_id TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS transfers (
                    transfer_id       TEXT PRIMARY KEY,
                    sender_account    TEXT NOT NULL,
                    recipient_account TEXT NOT NULL,
                    amount            TEXT NOT NULL,
                    fee               TEXT NOT NULL,
                    debit             TEXT NOT NULL,
                    reference         TEXT,
                    status            TEXT NOT NULL,
                    error_code        TEXT,
                    error_message     TEXT,
                    created_at        TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS idempotency_keys (
                    idempotency_key TEXT PRIMARY KEY,
                    transfer_id     TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS audit_log (
                    event_id   INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_time TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    username   TEXT,
                    account_id TEXT,
                    detail     TEXT
                );
            """)

    def _seed_if_empty(self):
        with self._lock, self._conn:
            row = self._conn.execute("SELECT COUNT(*) FROM users;").fetchone()
            if row[0] > 0:
                return  # already has data (existing DB file from a prior run)

            mock_users = [("neel", "neel123", "ACC1001"), ("ruby", "ruby123", "ACC1002")]
            rows = []
            for username, password, account_id in mock_users:
                salt = new_salt()
                rows.append((username, hash_password(password, salt), salt, account_id))
            self._conn.executemany(
                "INSERT INTO users (username, password_hash, salt, account_id) "
                "VALUES (?, ?, ?, ?);",
                rows,
            )
            self._conn.executemany(
                "INSERT INTO accounts (account_id, owner, balance) VALUES (?, ?, ?);",
                [
                    ("ACC1001", "neel", "5000.00"),
                    ("ACC1002", "ruby", "3000.00"),
                ],
            )

    # ------------------------------------------------------------------
    # Users / accounts (read-only from BAS's point of view)
    # ------------------------------------------------------------------
    def get_user(self, username: str):
        with self._lock:
            row = self._conn.execute(
                "SELECT username, password_hash, salt, account_id FROM users WHERE username = ?;",
                (username,),
            ).fetchone()
            return _row_to_user(row) if row else None

    def get_account(self, account_id: str):
        with self._lock:
            row = self._conn.execute(
                "SELECT account_id, owner, balance FROM accounts WHERE account_id = ?;",
                (account_id,),
            ).fetchone()
            return _row_to_account(row) if row else None

    # ------------------------------------------------------------------
    # Sessions
    # ------------------------------------------------------------------
    def create_session(self, token: str, username: str, account_id: str):
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO sessions (token, username, account_id) VALUES (?, ?, ?);",
                (token, username, account_id),
            )

    def get_session(self, token: str):
        with self._lock:
            row = self._conn.execute(
                "SELECT username, account_id FROM sessions WHERE token = ?;",
                (token,),
            ).fetchone()
            if row is None:
                return None
            return {"username": row[0], "account_id": row[1]}

    # ------------------------------------------------------------------
    # Idempotency
    # ------------------------------------------------------------------
    def get_idempotent_transfer_id(self, idempotency_key: str):
        with self._lock:
            row = self._conn.execute(
                "SELECT transfer_id FROM idempotency_keys WHERE idempotency_key = ?;",
                (idempotency_key,),
            ).fetchone()
            return row[0] if row else None

    # ------------------------------------------------------------------
    # Transfers
    # ------------------------------------------------------------------
    def get_transfer(self, transfer_id: str):
        with self._lock:
            row = self._conn.execute(
                """SELECT transfer_id, sender_account, recipient_account, amount,
                          fee, debit, reference, status, error_code, error_message,
                          created_at
                   FROM transfers WHERE transfer_id = ?;""",
                (transfer_id,),
            ).fetchone()
            return _row_to_transfer(row) if row else None

    def commit_transfer(self, transfer: dict, idempotency_key: str = None,
                         sender_account_id: str = None, sender_new_balance: Decimal = None,
                         recipient_account_id: str = None, recipient_new_balance: Decimal = None):
        """
        Atomically record a transfer attempt, and -- only when both
        *_new_balance arguments are given (i.e. the transfer succeeded) --
        update both account balances in the same transaction. Used for both
        COMPLETED transfers (balances supplied) and FAILED transfers
        (balances omitted, so only the audit record and optionally the
        idempotency mapping are written). All-or-nothing: either every write
        below lands, or none of them do.
        """
        with self._lock, self._conn:
            if sender_new_balance is not None:
                self._conn.execute(
                    "UPDATE accounts SET balance = ? WHERE account_id = ?;",
                    (str(sender_new_balance.quantize(TWO_PLACES)), sender_account_id),
                )
            if recipient_new_balance is not None:
                self._conn.execute(
                    "UPDATE accounts SET balance = ? WHERE account_id = ?;",
                    (str(recipient_new_balance.quantize(TWO_PLACES)), recipient_account_id),
                )

            self._conn.execute(
                """INSERT INTO transfers
                       (transfer_id, sender_account, recipient_account, amount, fee,
                        debit, reference, status, error_code, error_message, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);""",
                (
                    transfer["transfer_id"], transfer["sender_account"],
                    transfer["recipient_account"], str(transfer["amount"]),
                    str(transfer["fee"]), str(transfer["debit"]),
                    transfer.get("reference", ""), transfer["status"],
                    transfer.get("error_code"), transfer.get("error_message"),
                    transfer["created_at"],
                ),
            )

            if idempotency_key:
                self._conn.execute(
                    "INSERT INTO idempotency_keys (idempotency_key, transfer_id) VALUES (?, ?);",
                    (idempotency_key, transfer["transfer_id"]),
                )

            # Audit record written in the SAME transaction as the transfer,
            # so the audit trail can never disagree with the transfer table.
            detail = (f"transfer {transfer['transfer_id']} to {transfer['recipient_account']} "
                      f"amount={transfer['amount']} fee={transfer['fee']}")
            if transfer.get("error_code"):
                detail += f" error={transfer['error_code']}"
            self._conn.execute(
                "INSERT INTO audit_log (event_time, event_type, username, account_id, detail) "
                "VALUES (?, ?, ?, ?, ?);",
                (_now_iso(), "TRANSFER_" + transfer["status"], None,
                 transfer["sender_account"], detail),
            )

    # ------------------------------------------------------------------
    # Audit log
    # ------------------------------------------------------------------
    def add_audit_event(self, event_type: str, username: str = None,
                         account_id: str = None, detail: str = ""):
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO audit_log (event_time, event_type, username, account_id, detail) "
                "VALUES (?, ?, ?, ?, ?);",
                (_now_iso(), event_type, username, account_id, detail),
            )

    def get_audit_events(self):
        with self._lock:
            rows = self._conn.execute(
                "SELECT event_id, event_time, event_type, username, account_id, detail "
                "FROM audit_log ORDER BY event_id;").fetchall()
            return [{"event_id": r[0], "event_time": r[1], "event_type": r[2],
                     "username": r[3], "account_id": r[4], "detail": r[5]} for r in rows]

    def close(self):
        with self._lock:
            self._conn.close()
