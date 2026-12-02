"""
bas_server.py
--------------
Bank Application Server (BAS) -- Phase 2, the middle tier. Exposed over
Pyro5 to the BC client using the synchronous RMI/RPC communication style
(Style i in the assignment brief), and itself talks to the BDB (database)
server over its own, separate Pyro5 connection.

Three-tier chain:
    BC (bc_client.py)  -->  BAS (this file)  -->  BDB (bdb_server.py)

This file is intentionally thin on business logic: all of that lives in
bank_core.py (BankCore), which is unit-tested on its own without any
network dependency (using a local BankDatabase instead of the remote proxy
built here). This file's job is to:
    1. connect to a running BDB server (as a Pyro5 client) and wrap that
       connection in RemoteBankDatabase, which converts Decimal <-> str at
       the network boundary (bdb_core.BankDatabase expects real Decimal
       objects; Pyro5's default serializer doesn't carry Decimal natively)
    2. construct a BankCore using that remote database
    3. wrap BankCore so its methods are remotely callable
       (@Pyro5.api.expose), exactly as Phase 1 did
    4. start a Pyro5 Daemon for BC clients to connect to, and run the
       request loop until the operator stops the server (Ctrl+C)

Run with (after bdb_server.py is already running):
    python3 bas_server.py
    python3 bas_server.py --host 0.0.0.0 --port 9091 --bdb-host 127.0.0.1 --bdb-port 9092

If BDB runs on a DIFFERENT machine than BAS, point --bdb-host at that
machine's LAN IP (the one printed in bdb_server.py's own startup banner).
"""

import argparse
import sys
import threading
from decimal import Decimal

import Pyro5.api
import Pyro5.errors

from bank_core import BankCore

BAS_OBJECT_ID = "bank.bas"       # fixed, predictable Pyro5 object name for BC clients
BDB_OBJECT_ID = "bank.bdb"       # must match bdb_server.py
DEFAULT_PORT = 9091
DEFAULT_BDB_PORT = 9092


class RemoteBankDatabase:
    """
    Adapter that makes a Pyro5 Proxy to the BDB server look exactly like a
    local bdb_core.BankDatabase to BankCore -- same method names, same
    return shapes, with Decimal <-> str conversion done here so BankCore
    never has to know whether it's talking to a local database or a remote
    one over the network.
    """

    def __init__(self, bdb_uri: str):
        # A Pyro5 Proxy may only be used by the thread that created it, and
        # the BAS Daemon serves each BC request on its own worker thread.
        # So instead of sharing one proxy, every thread lazily creates its
        # own proxy to the same BDB URI (thread-local storage).
        self._bdb_uri = bdb_uri
        self._local = threading.local()

    @property
    def _proxy(self) -> Pyro5.api.Proxy:
        proxy = getattr(self._local, "proxy", None)
        if proxy is None:
            proxy = Pyro5.api.Proxy(self._bdb_uri)
            self._local.proxy = proxy
        return proxy

    def get_user(self, username: str):
        return self._proxy.get_user(username)

    def get_account(self, account_id: str):
        account = self._proxy.get_account(account_id)
        if account is None:
            return None
        return {**account, "balance": Decimal(account["balance"])}

    def create_session(self, token: str, username: str, account_id: str):
        self._proxy.create_session(token, username, account_id)

    def get_session(self, token: str):
        return self._proxy.get_session(token)

    def get_idempotent_transfer_id(self, idempotency_key: str):
        return self._proxy.get_idempotent_transfer_id(idempotency_key)

    def get_transfer(self, transfer_id: str):
        t = self._proxy.get_transfer(transfer_id)
        if t is None:
            return None
        return {**t, "amount": Decimal(t["amount"]), "fee": Decimal(t["fee"]),
                "debit": Decimal(t["debit"])}

    def add_audit_event(self, event_type: str, username: str = None,
                         account_id: str = None, detail: str = ""):
        self._proxy.add_audit_event(event_type, username, account_id, detail)

    def commit_transfer(self, transfer: dict, idempotency_key: str = None,
                         sender_account_id: str = None, sender_new_balance=None,
                         recipient_account_id: str = None, recipient_new_balance=None):
        wire_transfer = {
            **transfer,
            "amount": str(transfer["amount"]),
            "fee": str(transfer["fee"]),
            "debit": str(transfer["debit"]),
        }
        self._proxy.commit_transfer(
            transfer=wire_transfer,
            idempotency_key=idempotency_key,
            sender_account_id=sender_account_id,
            sender_new_balance=str(sender_new_balance) if sender_new_balance is not None else None,
            recipient_account_id=recipient_account_id,
            recipient_new_balance=str(recipient_new_balance) if recipient_new_balance is not None else None,
        )


@Pyro5.api.expose
class BankApplicationServer:
    """
    Thin Pyro5-exposed wrapper around BankCore. Every method here just
    forwards to the corresponding BankCore method and returns its (already
    JSON/Pyro5-serialisable) dict response. No business logic should be
    added here -- it belongs in bank_core.py so it stays testable without
    a network connection.
    """

    def __init__(self, bank_core: BankCore):
        self._core = bank_core

    def login(self, username: str, password: str) -> dict:
        return self._core.login(username, password)

    def get_balance(self, token: str) -> dict:
        return self._core.get_balance(token)

    def submit_transfer(self, token: str, recipient_account_id: str, amount,
                         reference: str = "", idempotency_key: str = None) -> dict:
        return self._core.submit_transfer(
            token, recipient_account_id, amount,
            reference=reference, idempotency_key=idempotency_key,
        )

    def get_transfer_status(self, token: str, transfer_id: str) -> dict:
        return self._core.get_transfer_status(token, transfer_id)

    def ping(self) -> dict:
        """Simple liveness check the client can call to confirm connectivity."""
        return {"ok": True, "message": "BAS server is reachable."}


def connect_to_bdb(bdb_host: str, bdb_port: int) -> str:
    """Check BDB is reachable (startup health check) and return its URI."""
    uri = f"PYRO:{BDB_OBJECT_ID}@{bdb_host}:{bdb_port}"
    proxy = Pyro5.api.Proxy(uri)
    try:
        result = proxy.ping()
    except Pyro5.errors.CommunicationError as exc:
        print(f"[BAS] ERROR: could not reach the BDB server at {bdb_host}:{bdb_port}.")
        print(f"[BAS]        {exc}")
        print("[BAS] Make sure bdb_server.py is already running before starting bas_server.py.")
        sys.exit(1)
    if not result.get("ok"):
        print("[BAS] ERROR: BDB server responded but reported it is not healthy.")
        sys.exit(1)
    print(f"[BAS] Connected to BDB server at {bdb_host}:{bdb_port}.")
    proxy._pyroRelease()  # this startup proxy is no longer needed
    return uri


def main():
    parser = argparse.ArgumentParser(description="Bank Application Server (BAS) - Phase 2")
    parser.add_argument("--host", default="0.0.0.0",
                         help="Address to bind this server to, for BC clients to connect "
                              "to. Use 0.0.0.0 to accept connections from other machines "
                              "(default: 0.0.0.0).")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT,
                         help=f"Port to listen on for BC clients (default: {DEFAULT_PORT}).")
    parser.add_argument("--bdb-host", default="127.0.0.1",
                         help="Host/IP of the BDB server this BAS should connect to "
                              "(default: 127.0.0.1, i.e. same machine). If BDB runs on "
                              "a different machine, give its LAN IP here.")
    parser.add_argument("--bdb-port", type=int, default=DEFAULT_BDB_PORT,
                         help=f"Port the BDB server is listening on (default: {DEFAULT_BDB_PORT}).")
    args = parser.parse_args()

    # Connect to BDB FIRST -- BAS cannot do anything useful without storage.
    bdb_uri = connect_to_bdb(args.bdb_host, args.bdb_port)
    remote_db = RemoteBankDatabase(bdb_uri)
    bank_core = BankCore(db=remote_db)

    try:
        daemon = Pyro5.api.Daemon(host=args.host, port=args.port)
    except OSError as exc:
        print(f"[BAS] ERROR: could not bind to {args.host}:{args.port} -- {exc}")
        print("[BAS] Is another instance of this server already running on that port?")
        sys.exit(1)

    bas = BankApplicationServer(bank_core=bank_core)
    uri = daemon.register(bas, objectId=BAS_OBJECT_ID)

    print("=" * 70)
    print("Bank Application Server (BAS) is running.")
    print(f"  Listening on   : {args.host}:{args.port}")
    print(f"  Object URI     : {uri}")
    print(f"  Connected BDB  : {args.bdb_host}:{args.bdb_port}")
    print()
    print("To connect a BC client from THIS machine, use host: 127.0.0.1")
    print("To connect from ANOTHER machine on the same network, find this")
    print("machine's LAN IP (ipconfig / ifconfig / ip addr) and give that")
    print("IP address to the client.")
    print()
    print("Mock test accounts (seeded on BDB's first run):")
    print("  username=neel  password=neel123  account=ACC1001  balance=5000.00")
    print("  username=ruby  password=ruby123  account=ACC1002  balance=3000.00")
    print()
    print("Press Ctrl+C to stop the server.")
    print("=" * 70)

    try:
        daemon.requestLoop()
    except KeyboardInterrupt:
        print("\n[BAS] Shutting down.")
    finally:
        daemon.close()


if __name__ == "__main__":
    main()
