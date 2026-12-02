"""
bdb_server.py
--------------
Bank Database (BDB) server -- Phase 2, the third tier. Exposes bdb_core's
BankDatabase over Pyro5 so the BAS server can reach it over the network,
using the same synchronous RMI/RPC communication style (Style i) as the
BC <-> BAS link.

This file is intentionally thin: all storage logic lives in bdb_core.py
(BankDatabase), which is unit-tested on its own without any network
dependency. This file's only job is to:
    1. wrap BankDatabase so its methods are remotely callable
       (@Pyro5.api.expose)
    2. start a Pyro5 Daemon, bind it to a host/port, and register the
       object under a fixed, predictable name, so BAS doesn't need a
       separate Name Server process
    3. run the request loop until the operator stops the server (Ctrl+C)

IMPORTANT (three-tier separation): only bas_server.py should ever connect
to this server. bc_client.py must never construct a proxy to BDB directly
-- it only talks to BAS, and BAS is the only thing that talks to BDB. This
keeps the required separation between the application-logic tier and the
data tier.

Run with:
    python3 bdb_server.py
    python3 bdb_server.py --host 0.0.0.0 --port 9092

Decimal values aren't natively Pyro5/pickle-friendly across all setups, so
every amount crossing this boundary is passed as a plain string and
converted to/from Decimal at the edges (bdb_core already stores everything
as TEXT in SQLite and converts on read, so this wrapper just forwards dicts
as-is -- Pyro5's default serializer (serpent) handles the resulting
str/int/dict/None values natively without extra work).
"""

import argparse
import sys
from decimal import Decimal

import Pyro5.api

from bdb_core import BankDatabase

OBJECT_ID = "bank.bdb"  # fixed, predictable Pyro5 object name
DEFAULT_PORT = 9092


def _decimal_or_none(value):
    return Decimal(value) if value is not None else None


@Pyro5.api.expose
class BankDatabaseServer:
    """
    Thin Pyro5-exposed wrapper around BankDatabase. Every method forwards to
    the corresponding BankDatabase method. Decimal arguments arrive from the
    network as strings (Pyro5's serializer doesn't carry Decimal natively),
    so they're converted back to Decimal here before being handed to
    bdb_core, which expects real Decimal objects.
    """

    def __init__(self, db_path: str):
        self._db = BankDatabase(db_path=db_path)
        print(f"[BDB] Database initialised (file: {db_path})")

    def get_user(self, username: str):
        return self._db.get_user(username)

    def get_account(self, account_id: str):
        account = self._db.get_account(account_id)
        if account is None:
            return None
        return {**account, "balance": str(account["balance"])}

    def create_session(self, token: str, username: str, account_id: str):
        self._db.create_session(token, username, account_id)
        return {"ok": True}

    def get_session(self, token: str):
        return self._db.get_session(token)

    def get_idempotent_transfer_id(self, idempotency_key: str):
        return self._db.get_idempotent_transfer_id(idempotency_key)

    def get_transfer(self, transfer_id: str):
        t = self._db.get_transfer(transfer_id)
        if t is None:
            return None
        return {**t, "amount": str(t["amount"]), "fee": str(t["fee"]), "debit": str(t["debit"])}

    def commit_transfer(self, transfer: dict, idempotency_key: str = None,
                         sender_account_id: str = None, sender_new_balance: str = None,
                         recipient_account_id: str = None, recipient_new_balance: str = None):
        # transfer's amount/fee/debit arrive as strings over the wire;
        # bdb_core.commit_transfer stores them with str(...) anyway, but it
        # also reads transfer["amount"] etc. only to str() them, so passing
        # strings straight through is safe. The balances, however, are used
        # in arithmetic-free assignment only (also just str()'d), so strings
        # are fine there too -- but we convert to Decimal for clarity and to
        # match bdb_core's documented type contract.
        self._db.commit_transfer(
            transfer=transfer,
            idempotency_key=idempotency_key,
            sender_account_id=sender_account_id,
            sender_new_balance=_decimal_or_none(sender_new_balance),
            recipient_account_id=recipient_account_id,
            recipient_new_balance=_decimal_or_none(recipient_new_balance),
        )
        return {"ok": True}

    def add_audit_event(self, event_type: str, username: str = None,
                         account_id: str = None, detail: str = ""):
        self._db.add_audit_event(event_type, username, account_id, detail)
        return {"ok": True}

    def get_audit_events(self):
        return self._db.get_audit_events()

    def ping(self) -> dict:
        return {"ok": True, "message": "BDB server is reachable."}


def main():
    parser = argparse.ArgumentParser(description="Bank Database (BDB) server - Phase 2")
    parser.add_argument("--host", default="0.0.0.0",
                         help="Address to bind the server to. Use 0.0.0.0 to accept "
                              "connections from other machines on the network "
                              "(default: 0.0.0.0). If BAS and BDB run on the SAME "
                              "machine, 127.0.0.1 also works.")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT,
                         help=f"Port to listen on (default: {DEFAULT_PORT}).")
    parser.add_argument("--db-file", default="bdb_data.sqlite3",
                         help="Path to the local SQLite file used for persistence "
                              "(default: bdb_data.sqlite3 in the current directory).")
    args = parser.parse_args()

    try:
        daemon = Pyro5.api.Daemon(host=args.host, port=args.port)
    except OSError as exc:
        print(f"[BDB] ERROR: could not bind to {args.host}:{args.port} -- {exc}")
        print("[BDB] Is another instance of this server already running on that port?")
        sys.exit(1)

    bdb = BankDatabaseServer(db_path=args.db_file)
    uri = daemon.register(bdb, objectId=OBJECT_ID)

    print("=" * 70)
    print("Bank Database (BDB) server is running.")
    print(f"  Listening on : {args.host}:{args.port}")
    print(f"  Object URI   : {uri}")
    print()
    print("This server should ONLY be contacted by bas_server.py, never by")
    print("bc_client.py directly (keeps the required 3-tier separation).")
    print()
    print("Start bas_server.py next, pointing --bdb-host/--bdb-port at this")
    print("server (defaults assume BAS and BDB run on the same machine).")
    print()
    print("Press Ctrl+C to stop the server.")
    print("=" * 70)

    try:
        daemon.requestLoop()
    except KeyboardInterrupt:
        print("\n[BDB] Shutting down.")
    finally:
        daemon.close()


if __name__ == "__main__":
    main()
