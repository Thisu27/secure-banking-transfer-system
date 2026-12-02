# Secure Banking Transfer System (Three-Tier, Python + Pyro5)

A small teaching version of an online banking system, built as a university project for **CSI3344 Distributed Systems** at Edith Cowan University. It lets a customer sign in, check a balance, send a money transfer and check the transfer's status. The whole system runs on mock data only. No real money or real bank is involved.

## Architecture

The system has three tiers. Each tier only talks to the one next to it.

```
BC client  ──►  BAS application server  ──►  BDB database server
(bc_client.py)   (bas_server.py)              (bdb_server.py)
 command line     business rules               SQLite database
```

| Tier | File | What it does |
| --- | --- | --- |
| BC (Bank Client) | `bc_client.py` | Text menu for login, balance, transfer and status. Contains no business logic. |
| BAS (Bank Application Server) | `bas_server.py`, `bank_core.py`, `fee_calculator.py` | Checks logins, validates requests, calculates the transfer fee and coordinates processing. |
| BDB (Bank Database Server) | `bdb_server.py`, `bdb_core.py` | Owns the SQLite database. Only the BAS is meant to connect to it. |

Because the client never touches the database, a bug or attack on the client can't skip the banking rules.

The tiers talk to each other using **Pyro5** remote procedure calls (synchronous request/response).

## Key design decisions

- **Money uses fixed-point decimals, never floats.** Amounts use Python's `Decimal` with half-up rounding to 2 decimal places. They cross the network as strings because Pyro5's default serializer doesn't carry `Decimal`.
- **Fixed fee order:** work out the raw fee, round it, then apply the cap for that tier. The sender pays the fee.
- **One SQL transaction per transfer.** The balances, the transfer record and the audit log row change together, or not at all.
- **Idempotency keys are stored.** If the same request is sent twice, the original result is returned and the customer is not charged twice.
- **Passwords are salted PBKDF2 hashes**, compared in constant time (see `security.py`).
- **Session tokens** are random and issued on login. Failed logins return a generic message, so usernames can't be guessed.
- **Audit log:** important events are recorded in the database.

## Requirements

- Python 3 (developed and tested on Python 3.13)
- Pyro5

```
pip install -r requirements.txt
```

## How to run (everything on one computer)

Open **three terminals** in the project folder and start the tiers in this order.

**Terminal 1: database server**
```
python bdb_server.py
```

**Terminal 2: application server**
```
python bas_server.py
```

**Terminal 3: client**
```
python bc_client.py
```

On the first run the database is created and seeded with two demo users (`neel` and `ruby`). The demo passwords are in the seed function in `bdb_core.py`. They are **mock credentials for testing only**.

## Running on two or more computers

Start each server with `--host 0.0.0.0` so it accepts connections from other machines, and point the next tier at it:

```
# Computer A (database)
python bdb_server.py --host 0.0.0.0 --port 9092

# Computer B (application server)
python bas_server.py --host 0.0.0.0 --port 9091 --bdb-host <IP of computer A> --bdb-port 9092

# Computer C (client)
python bc_client.py --host <IP of computer B> --port 9091
```

All computers must be on the same network, and the ports (9091, 9092) must be allowed through the firewall.

## Transfer fee tiers

| Amount | Fee rate | Cap |
| --- | --- | --- |
| 0.00 to 2,000.00 | Free | none |
| 2,000.01 to 10,000.00 | 0.25% | 20.00 |
| 10,000.01 to 20,000.00 | 0.20% | 25.00 |
| 20,000.01 to 50,000.00 | 0.125% | 40.00 |
| 50,000.01 to 100,000.00 | 0.08% | 60.00 |
| above 100,000.00 | 0.06% | 250.00 |

## Testing

53 automated tests cover fee-tier boundaries, rounding, transfer validation, concurrency, rollback and restart persistence.

```
python -m unittest test_fee_calculator.py -v
python -m unittest test_bank_core.py -v
python -m unittest test_bdb_core.py -v
```

To dump the database tables to CSV files for inspection:

```
python export_db.py
```

## Known limitations

This is a learning project, so a few things were left out on purpose:

- **No transport encryption.** Traffic between tiers is not protected with TLS. It is designed for a trusted lab network.
- **Sessions never expire.**
- **Single application server.** There is no load balancing or failover.

With more time, the first fixes would be TLS between the tiers, session expiry, and running more than one application server.

## My part in the project

I built the full system for this unit: the three tiers, the fee logic, the database layer and the test suite.

## Tech used

Python 3, Pyro5 (RPC), SQLite, `decimal`, PBKDF2-HMAC-SHA256, `unittest`.
