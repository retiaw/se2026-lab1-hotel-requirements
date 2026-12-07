"""SQLite transaction scopes, identity and shared business primitives."""

from __future__ import annotations

from collections.abc import Callable, Iterator
import contextlib
import dataclasses
import datetime as dt
import hashlib
import hmac
import json
import pathlib
import re
import secrets
import sqlite3
import uuid
import zoneinfo


SHANGHAI = zoneinfo.ZoneInfo("Asia/Shanghai")
_PBKDF2_ROUNDS = 600_000
_LOGIN_LIMIT = 5
_SESSION_HOURS = 8
_DEMO_PASSWORD = "Demo2026"
_PHONE = re.compile(r"1[0-9]{10}")
_DEMO_ACCOUNTS = (
    ("demo-guest", "13800000001", "customer", None),
    ("demo-guest-2", "13800000002", "customer", None),
    ("demo-desk", "13800000003", "staff", "bay"),
    ("demo-manager", "13800000004", "manager", "bay"),
    ("demo-platform", "13800000005", "platform", None),
)


class DomainError(ValueError):
    """An input or business rule violation visible to the user."""


@dataclasses.dataclass(frozen=True)
class Actor:
    """Authenticated session and the scope of its business permissions."""

    id: str
    role: str
    hotel_id: str | None
    verified_until: dt.datetime | None = None


def now() -> dt.datetime:
    """Return the hotel business clock."""
    return dt.datetime.now(SHANGHAI)


def timestamp(moment: dt.datetime) -> str:
    """Encode a zoned instant in Shanghai time for ordered storage."""
    if moment.utcoffset() is None:
        raise ValueError("时间必须带时区")
    return moment.astimezone(SHANGHAI).isoformat(timespec="microseconds")


def new_id() -> str:
    """Return a unique stable object identifier."""
    return uuid.uuid4().hex


def as_json(value: object) -> str:
    """Serialize request and snapshot data deterministically."""
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )


def fingerprint(value: object) -> str:
    """Return a digest of canonical JSON."""
    return hashlib.sha256(as_json(value).encode("utf-8")).hexdigest()


def require(actor: Actor, *roles: str, hotel_id: str | None = None) -> None:
    """Reject an unauthorized role or a mismatched hotel scope."""
    if actor.role not in roles:
        raise DomainError("当前角色无权进行此操作")
    if (
        hotel_id
        and actor.role in ("staff", "manager")
        and actor.hotel_id != hotel_id
    ):
        raise DomainError("当前账号只能操作本酒店")


def require_verified(actor: Actor, moment: dt.datetime) -> None:
    """Require a fresh password verification for a sensitive mutation."""
    if actor.verified_until is None or actor.verified_until <= moment:
        raise DomainError("请在操作前完成密码二次验证，有效期为 5 分钟")


def audit(
    conn: sqlite3.Connection,
    actor: Actor | None,
    action: str,
    subject: str,
    details: object,
    moment: dt.datetime,
) -> None:
    """Append an audit entry within its business transaction."""
    conn.execute(
        "INSERT INTO audit_log(actor_id,action,subject,details,created_at)"
        " VALUES (?,?,?,?,?)",
        (
            actor.id if actor else None,
            action,
            subject,
            as_json(details),
            timestamp(moment),
        ),
    )


def replay(
    conn: sqlite3.Connection,
    actor: Actor,
    action: str,
    key: str,
    payload: object,
) -> dict | None:
    """Replay the recorded result for the same request."""
    if not isinstance(key, str) or not key.strip() or len(key) > 128:
        raise DomainError("请求键不能为空且最多 128 字符")
    previous = conn.execute(
        "SELECT fingerprint,result FROM requests WHERE actor_id=? AND action=?"
        " AND request_key=?",
        (actor.id, action, key),
    ).fetchone()
    if previous is None:
        return None
    if previous["fingerprint"] != fingerprint(payload):
        raise DomainError("这个请求键已用于不同的内容，请为新操作使用新键")
    return json.loads(previous["result"])


def record_request(
    conn: sqlite3.Connection,
    actor: Actor,
    action: str,
    key: str,
    payload: object,
    result: dict,
    moment: dt.datetime,
) -> None:
    """Persist a successful request result alongside its other writes."""
    conn.execute(
        "INSERT INTO requests(actor_id,action,request_key,fingerprint,result,"
        "created_at) VALUES (?,?,?,?,?,?)",
        (
            actor.id,
            action,
            key,
            fingerprint(payload),
            as_json(result),
            timestamp(moment),
        ),
    )


class Store:
    """Open isolated units of work and serialize writers."""

    def __init__(
        self, path: str | pathlib.Path, clock: Callable[[], dt.datetime] = now
    ) -> None:
        self.path = pathlib.Path(path).expanduser()
        self.clock = clock

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, isolation_level=None, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def initialize(self) -> None:
        """Create the local database and constraints idempotently."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        schema = pathlib.Path(__file__).with_name("schema.sql")
        with contextlib.closing(self._connect()) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(
                "BEGIN IMMEDIATE;\n"
                + schema.read_text(encoding="utf-8")
                + "\nCOMMIT;"
            )

    @contextlib.contextmanager
    def read(self) -> Iterator[sqlite3.Connection]:
        """Expose a consistent snapshot, including across multiple queries."""
        with contextlib.closing(self._connect()) as conn:
            conn.execute("BEGIN")
            with conn:
                yield conn

    @contextlib.contextmanager
    def write(self) -> Iterator[sqlite3.Connection]:
        """Commit all changes or roll back on an exception."""
        with contextlib.closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            with conn:
                yield conn


def _derive(password: str, salt: bytes) -> bytes:
    return hashlib.pbkdf2_hmac(
        "sha256", password.encode(), salt, _PBKDF2_ROUNDS
    )


def _add_account(
    conn: sqlite3.Connection,
    user_id: str,
    phone: str,
    password: str,
    role: str,
    hotel_id: str | None = None,
) -> None:
    salt = secrets.token_bytes(16)
    conn.execute(
        "INSERT INTO accounts(id,phone,salt,secret,role,hotel_id)"
        " VALUES (?,?,?,?,?,?)",
        (user_id, phone, salt, _derive(password, salt), role, hotel_id),
    )


def _token_digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _session(
    conn: sqlite3.Connection, token: str, moment: dt.datetime
) -> sqlite3.Row:
    row = conn.execute(
        "SELECT a.*,s.verified_until FROM sessions AS s JOIN accounts AS a"
        " ON a.id=s.account_id WHERE s.digest=? AND s.expires_at>?",
        (_token_digest(token), timestamp(moment)),
    ).fetchone()
    if row is None:
        raise DomainError("登录会话无效或已过期")
    return row


def _actor(row: sqlite3.Row) -> Actor:
    verified = row["verified_until"]
    return Actor(
        row["id"],
        row["role"],
        row["hotel_id"],
        dt.datetime.fromisoformat(verified) if verified else None,
    )


class Identity:
    """Register customers and manage password-authenticated local sessions."""

    def __init__(self, store: Store) -> None:
        self.store = store

    def register(self, phone: str, password: str) -> str:
        """Register a distinct phone number as a customer account."""
        if not _PHONE.fullmatch(phone):
            raise DomainError("手机号须为以 1 开头的 11 位数字")
        if not (
            8 <= len(password) <= 128
            and any(char.isalpha() for char in password)
            and any(char.isdigit() for char in password)
        ):
            raise DomainError("密码须为 8 至 128 个字符，包含字母和数字")
        user_id = new_id()
        with self.store.write() as conn:
            if conn.execute(
                "SELECT 1 FROM accounts WHERE phone=?", (phone,)
            ).fetchone():
                raise DomainError("该手机号已注册")
            _add_account(conn, user_id, phone, password, "customer")
            audit(
                conn,
                Actor(user_id, "customer", None),
                "register",
                user_id,
                {},
                self.store.clock(),
            )
        return user_id

    def login(self, phone: str, password: str) -> str:
        """Issue a session or persist a failed attempt."""
        if len(password) > 128:
            raise DomainError("手机号或密码错误")
        with self.store.write() as conn:
            moment = self.store.clock()
            account = conn.execute(
                "SELECT * FROM accounts WHERE phone=?", (phone,)
            ).fetchone()
            if account is None:
                _derive(password, bytes(16))
                raise DomainError("手机号或密码错误")
            if account["locked_until"] and account["locked_until"] > timestamp(
                moment
            ):
                raise DomainError("账号已锁定，请在锁定期结束后重试")
            if hmac.compare_digest(
                _derive(password, account["salt"]), account["secret"]
            ):
                token = secrets.token_urlsafe(32)
                expires = timestamp(moment + dt.timedelta(hours=_SESSION_HOURS))
                conn.execute(
                    "INSERT INTO sessions(digest,account_id,expires_at) VALUES "
                    "(?,?,?)",
                    (_token_digest(token), account["id"], expires),
                )
                conn.execute(
                    "UPDATE accounts SET failures=0,locked_until=NULL WHERE "
                    "id=?",
                    (account["id"],),
                )
                return token
            failures = 1 if account["locked_until"] else account["failures"] + 1
            lock = (
                moment + dt.timedelta(minutes=15)
                if failures >= _LOGIN_LIMIT
                else None
            )
            conn.execute(
                "UPDATE accounts SET failures=?,locked_until=? WHERE id=?",
                (failures, timestamp(lock) if lock else None, account["id"]),
            )
        raise DomainError("手机号或密码错误")

    def authenticate(self, token: str) -> Actor:
        """Identify the account and role for a current session."""
        with self.store.read() as conn:
            return _actor(_session(conn, token, self.store.clock()))

    def verify(self, token: str, password: str) -> Actor:
        """Set a five-minute verification window on the current session."""
        with self.store.write() as conn:
            moment = self.store.clock()
            row = _session(conn, token, moment)
            if len(password) > 128 or not hmac.compare_digest(
                _derive(password, row["salt"]), row["secret"]
            ):
                raise DomainError("二次验证密码错误")
            verified_until = moment + dt.timedelta(minutes=5)
            conn.execute(
                "UPDATE sessions SET verified_until=? WHERE digest=?",
                (timestamp(verified_until), _token_digest(token)),
            )
            return dataclasses.replace(
                _actor(row), verified_until=verified_until
            )

    def logout(self, token: str) -> None:
        """Invalidate a local session."""
        with self.store.write() as conn:
            conn.execute(
                "DELETE FROM sessions WHERE digest=?", (_token_digest(token),)
            )


def seed_demo(store: Store, today: dt.date | None = None) -> None:
    """Add a fictional hotel and five sample accounts."""
    if today is None:
        today = store.clock().astimezone(SHANGHAI).date()
    with store.write() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO hotels(id,name,city,address,stars,"
            "facilities,status,check_in_time,check_out_time,"
            "latest_arrival_time) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                "bay",
                "海岬酒店",
                "南京",
                "海岬路 12 号",
                4,
                "早餐,停车",
                "approved",
                "14:00",
                "12:00",
                "00:00",
            ),
        )
        types = (
            ("bay-king", "大床房", "大床", 2, 32000, ("301", "302")),
            ("bay-twin", "双床房", "双床", 2, 36000, ("401", "402")),
        )
        for room_type_id, name, bed, guests, price, room_numbers in types:
            conn.execute(
                "INSERT OR IGNORE INTO room_types(id,hotel_id,name,bed_type,"
                "guest_capacity,"
                "base_price) VALUES (?,'bay',?,?,?,?)",
                (room_type_id, name, bed, guests, price),
            )
            conn.executemany(
                "INSERT OR IGNORE INTO rooms(id,hotel_id,room_type_id,number,"
                "status)"
                " VALUES (?,'bay',?,?,'ready')",
                [
                    (f"bay-{number}", room_type_id, number)
                    for number in room_numbers
                ],
            )
            for offset in range(60):
                day = today + dt.timedelta(days=offset)
                day_price = price + 4000 if day.weekday() >= 4 else None
                conn.execute(
                    "INSERT OR IGNORE INTO inventory(room_type_id,day,capacity,"
                    "price)"
                    " VALUES (?,?,?,?)",
                    (
                        room_type_id,
                        day.isoformat(),
                        len(room_numbers),
                        day_price,
                    ),
                )
        for user_id, phone, role, hotel_id in _DEMO_ACCOUNTS:
            existing = conn.execute(
                "SELECT 1 FROM accounts WHERE id=?", (user_id,)
            ).fetchone()
            if not existing:
                _add_account(
                    conn, user_id, phone, _DEMO_PASSWORD, role, hotel_id
                )
