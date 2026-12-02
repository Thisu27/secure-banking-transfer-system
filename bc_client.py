"""
bc_client.py
-------------
Bank Client (BC) -- Phase 2 (three-tier system), interactive command-line client that talks to
the Bank Application Server (BAS) over Pyro5 using the synchronous RMI/RPC
communication style (Style i in the assignment brief).

This file contains NO business logic of its own -- it only:
    1. builds a Pyro5 Proxy pointing at the BAS server's object URI
    2. shows a simple text menu (login, view balance, submit transfer,
       check transfer status, logout/exit)
    3. calls the matching method on the proxy and prints the result
    4. handles Pyro5 communication errors (server not running, wrong
       host/port, network unreachable, etc.) with friendly messages
       instead of raw stack traces

Run with:
    python3 bc_client.py
    python3 bc_client.py --host 127.0.0.1 --port 9091

To connect to a BAS server running on a DIFFERENT computer, give --host
the LAN IP address of that machine (the same one printed in the BAS
server's startup banner), and make sure that server was started with
--host 0.0.0.0 so it accepts outside connections.
"""

import argparse
import sys
import uuid

import Pyro5.api
import Pyro5.errors

OBJECT_ID = "bank.bas"  # must match bas_server.py
DEFAULT_PORT = 9091


def build_proxy(host: str, port: int) -> Pyro5.api.Proxy:
    uri = f"PYRO:{OBJECT_ID}@{host}:{port}"
    return Pyro5.api.Proxy(uri)


def call_safely(fn, *args, **kwargs):
    """
    Call a Pyro5 proxy method and translate communication-level failures
    into a plain dict the rest of this client already knows how to print,
    instead of letting a raw traceback reach the user.
    """
    try:
        return fn(*args, **kwargs)
    except Pyro5.errors.CommunicationError as exc:
        return {
            "ok": False,
            "error_code": "SERVER_UNREACHABLE",
            "error_message": (
                "Could not reach the bank server. Check that bas_server.py "
                "is running and that the host/port you gave are correct. "
                f"(details: {exc})"
            ),
        }
    except Pyro5.errors.PyroError as exc:
        return {
            "ok": False,
            "error_code": "SERVER_ERROR",
            "error_message": f"The server reported an unexpected error: {exc}",
        }


MAX_TRANSFER_ATTEMPTS = 3
RETRY_PAUSE_SECONDS = 1.0


def submit_transfer_with_retry(proxy, token, recipient, amount, reference,
                               idempotency_key, max_attempts=MAX_TRANSFER_ATTEMPTS,
                               pause=RETRY_PAUSE_SECONDS):
    """
    Submit a transfer, resending the SAME request (same idempotency key) if the
    network call fails, up to max_attempts times. Because the key is reused, the
    BAS recognises a request it has already processed and returns the original
    result instead of debiting again, so a retry after a lost reply is safe.
    Only communication failures are retried; business errors (for example
    INSUFFICIENT_FUNDS) are final and returned immediately.
    """
    result = None
    for attempt in range(1, max_attempts + 1):
        result = call_safely(
            proxy.submit_transfer, token, recipient, amount,
            reference=reference, idempotency_key=idempotency_key,
        )
        if result.get("error_code") != "SERVER_UNREACHABLE":
            return result
        if attempt < max_attempts:
            print(f"  No reply from the server (attempt {attempt} of {max_attempts}); "
                  f"retrying the same request...")
            time.sleep(pause)
    return result


def print_result(label: str, result: dict):
    print(f"\n--- {label} ---")
    if result.get("ok"):
        for key, value in result.items():
            if key == "ok":
                continue
            print(f"  {key}: {value}")
    else:
        print(f"  FAILED [{result.get('error_code', 'UNKNOWN_ERROR')}]: "
              f"{result.get('error_message', 'No further details.')}")
    print("-" * (len(label) + 8))


def prompt_menu(logged_in: bool) -> str:
    print("\n=== Bank Client (BC) ===")
    if not logged_in:
        print("1. Login")
        print("0. Exit")
    else:
        print("1. View balance")
        print("2. Submit transfer")
        print("3. Check transfer status")
        print("4. Logout")
        print("0. Exit")
    return input("Choose an option: ").strip()


def main():
    parser = argparse.ArgumentParser(description="Bank Client (BC) - Three-tier banking system")
    parser.add_argument("--host", default="127.0.0.1",
                         help="Host/IP address of the BAS server "
                              "(default: 127.0.0.1, i.e. same machine).")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT,
                         help=f"Port the BAS server is listening on "
                              f"(default: {DEFAULT_PORT}).")
    args = parser.parse_args()

    proxy = build_proxy(args.host, args.port)

    print("=" * 70)
    print("Bank Client (BC) - Three-tier banking system")
    print(f"Connecting to BAS server at {args.host}:{args.port} ...")
    print("=" * 70)

    ping_result = call_safely(proxy.ping)
    if not ping_result.get("ok"):
        print_result("Connection check", ping_result)
        print("\nCannot continue without a reachable server. Exiting.")
        sys.exit(1)
    print("Connected to BAS server successfully.")

    try:
        _menu_loop(proxy)
    finally:
        # Close the connection explicitly so Pyro5 does not try to close it
        # while Python is shutting down (which prints an ignored exception).
        proxy._pyroRelease()


def _menu_loop(proxy):
    token = None
    account_id = None

    while True:
        choice = prompt_menu(logged_in=token is not None)

        if not token:
            if choice == "1":
                username = input("Username: ").strip()
                password = input("Password: ").strip()
                result = call_safely(proxy.login, username, password)
                if result.get("ok"):
                    token = result["token"]
                    account_id = result.get("account_id")
                    print(f"\nLogin successful. Welcome, {username} "
                          f"(account {account_id}).")
                else:
                    print_result("Login", result)
            elif choice == "0":
                print("Goodbye.")
                break
            else:
                print("Invalid option, try again.")
            continue

        # Logged-in menu
        if choice == "1":
            result = call_safely(proxy.get_balance, token)
            print_result("Balance", result)

        elif choice == "2":
            recipient = input("Recipient account ID (e.g. ACC1002): ").strip()
            amount = input("Amount (e.g. 100.00): ").strip()
            reference = input("Reference (optional, press Enter to skip): ").strip()
            # A fresh idempotency key per attempt lets the client retry the
            # exact same key if the call times out, without risking a
            # duplicate transfer if the request actually went through.
            idempotency_key = str(uuid.uuid4())
            result = call_safely(
                proxy.submit_transfer, token, recipient, amount,
                reference=reference, idempotency_key=idempotency_key,
            )
            print_result("Transfer", result)

        elif choice == "3":
            transfer_id = input("Transfer ID: ").strip()
            result = call_safely(proxy.get_transfer_status, token, transfer_id)
            print_result("Transfer status", result)

        elif choice == "4":
            token = None
            account_id = None
            print("\nLogged out.")

        elif choice == "0":
            print("Goodbye.")
            break

        else:
            print("Invalid option, try again.")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n\nInterrupted. Goodbye.")
