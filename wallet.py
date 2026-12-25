"""Core rules and durable state for the local wallet exercise."""
from contextlib import closing, contextmanager
from decimal import Decimal, InvalidOperation
from hashlib import scrypt
from pathlib import Path
import re
import secrets
import sqlite3
import time
from uuid import uuid4

MAX_CENTS = 999_999_999_999
SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY, name TEXT NOT NULL, document TEXT NOT NULL UNIQUE,
    email TEXT NOT NULL UNIQUE, password_hash TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('common', 'merchant')),
    balance INTEGER NOT NULL DEFAULT 0 CHECK (balance BETWEEN 0 AND 999999999999)
);
CREATE TABLE IF NOT EXISTS transfers (
    id TEXT PRIMARY KEY, payer INTEGER NOT NULL REFERENCES users(id),
    payee INTEGER NOT NULL REFERENCES users(id), cents INTEGER NOT NULL CHECK (cents > 0),
    request_key TEXT UNIQUE, created INTEGER NOT NULL,
    CHECK (payer <> payee)
);
CREATE TABLE IF NOT EXISTS outbox (
    transfer_id TEXT PRIMARY KEY REFERENCES transfers(id),
    attempts INTEGER NOT NULL DEFAULT 0, next_attempt INTEGER NOT NULL DEFAULT 0,
    lease_until INTEGER NOT NULL DEFAULT 0, lease_token TEXT, delivered_at INTEGER
);
CREATE INDEX IF NOT EXISTS outbox_pending
    ON outbox(next_attempt, lease_until) WHERE delivered_at IS NULL;
"""


class WalletError(Exception):
    def __init__(self, status, code):
        super().__init__(code)
        self.status, self.code = status, code


def money_cents(raw):
    if isinstance(raw, bool) or not isinstance(raw, (Decimal, int, str)):
        raise WalletError(400, "invalid_value")
    try:
        value = Decimal(raw)
        if not value.is_finite() or not 0 < value <= Decimal(MAX_CENTS).scaleb(-2):
            raise InvalidOperation
        if value != value.quantize(Decimal("0.01")):
            raise InvalidOperation
        return int(value.scaleb(2))
    except (InvalidOperation, ValueError, OverflowError):
        raise WalletError(400, "invalid_value") from None


def user_id(raw):
    if type(raw) is not int or not 0 < raw <= (1 << 63) - 1:
        raise WalletError(400, "invalid_user_id")
    return raw


def value_text(cents):
    return f"{cents // 100}.{cents % 100:02d}"


def required(data, key, low, high):
    value = data.get(key)
    if not isinstance(value, str) or not low <= len(value) <= high:
        raise WalletError(400, f"invalid_{key}")
    return value


class Wallet:
    def __init__(self, path, authorizer):
        self.path = Path(path)
        self.authorizer = authorizer
        with closing(self.connect()) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(SCHEMA)

    def connect(self):
        db = sqlite3.connect(self.path, timeout=5, isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        return db

    @contextmanager
    def write(self):
        with closing(self.connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                yield db
                db.commit()
            except BaseException:
                db.rollback()
                raise

    def create_user(self, data):
        name = required(data, "name", 1, 120).strip()
        document = re.sub(r"[.\-/ ]", "", required(data, "document", 11, 24))
        email = required(data, "email", 3, 254).strip().casefold()
        password = required(data, "password", 8, 128)
        kind = required(data, "kind", 1, 16)
        if not name:
            raise WalletError(400, "invalid_name")
        if not re.fullmatch(r"(?:[0-9]{11}|[0-9]{14})", document):
            raise WalletError(400, "invalid_document")
        if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
            raise WalletError(400, "invalid_email")
        if kind not in ("common", "merchant"):
            raise WalletError(400, "invalid_kind")
        salt = secrets.token_bytes(16)
        digest = scrypt(password.encode(), salt=salt, n=16384, r=8, p=1)
        password_hash = f"scrypt:{salt.hex()}:{digest.hex()}"
        with self.write() as db:
            try:
                cursor = db.execute(
                    "INSERT INTO users(name,document,email,password_hash,kind) VALUES(?,?,?,?,?)",
                    (name, document, email, password_hash, kind),
                )
            except sqlite3.IntegrityError:
                raise WalletError(409, "user_exists") from None
            return {"id": cursor.lastrowid, "kind": kind, "balance": "0.00"}

    def deposit(self, owner, value):
        owner, cents = user_id(owner), money_cents(value)
        with self.write() as db:
            row = db.execute("SELECT balance FROM users WHERE id=?", (owner,)).fetchone()
            if row is None:
                raise WalletError(404, "user_not_found")
            balance = row["balance"] + cents
            if balance > MAX_CENTS:
                raise WalletError(409, "balance_limit")
            db.execute("UPDATE users SET balance=? WHERE id=?", (balance, owner))
        return {"id": owner, "balance": value_text(balance)}

    def balance(self, owner):
        with closing(self.connect()) as db:
            row = db.execute("SELECT balance FROM users WHERE id=?", (user_id(owner),)).fetchone()
        if row is None:
            raise WalletError(404, "user_not_found")
        return {"id": owner, "balance": value_text(row["balance"])}

    @staticmethod
    def _available(db, payer, payee, cents):
        source = db.execute("SELECT kind,balance FROM users WHERE id=?", (payer,)).fetchone()
        target = db.execute("SELECT balance FROM users WHERE id=?", (payee,)).fetchone()
        if source is None or target is None:
            raise WalletError(404, "user_not_found")
        if source["kind"] != "common":
            raise WalletError(403, "merchant_cannot_send")
        if source["balance"] < cents:
            raise WalletError(409, "insufficient_funds")
        if target["balance"] + cents > MAX_CENTS:
            raise WalletError(409, "balance_limit")

    @staticmethod
    def _replay(db, key, payer, payee, cents):
        if key is not None:
            record = db.execute("SELECT * FROM transfers WHERE request_key=?", (key,)).fetchone()
            if record is not None:
                if (record["payer"], record["payee"], record["cents"]) != (payer, payee, cents):
                    raise WalletError(409, "idempotency_conflict")
                return record["id"]
        return None

    def transfer(self, payer, payee, value, key=None):
        payer, payee, cents = user_id(payer), user_id(payee), money_cents(value)
        if payer == payee:
            raise WalletError(400, "same_wallet")
        if key is not None and not re.fullmatch(r"[A-Za-z0-9_.:-]{1,100}", key):
            raise WalletError(400, "invalid_idempotency_key")

        def response(identifier):
            return {"id": identifier, "payer": payer, "payee": payee, "value": value_text(cents)}

        with closing(self.connect()) as db:
            replay = self._replay(db, key, payer, payee, cents)
            if replay is not None:
                return response(replay), True
            self._available(db, payer, payee, cents)
        if not self.authorizer():
            raise WalletError(403, "authorization_denied")

        # Do not hold SQLite's write lock during the upstream GET. Recheck all
        # balances once the lock is acquired; concurrent debits may have won.
        with self.write() as db:
            replay = self._replay(db, key, payer, payee, cents)
            if replay is not None:
                return response(replay), True
            self._available(db, payer, payee, cents)
            identifier = uuid4().hex
            db.execute("UPDATE users SET balance=balance-? WHERE id=?", (cents, payer))
            db.execute("UPDATE users SET balance=balance+? WHERE id=?", (cents, payee))
            db.execute(
                "INSERT INTO transfers(id,payer,payee,cents,request_key,created) VALUES(?,?,?,?,?,?)",
                (identifier, payer, payee, cents, key, int(time.time())),
            )
            db.execute("INSERT INTO outbox(transfer_id) VALUES(?)", (identifier,))
        return response(identifier), False
