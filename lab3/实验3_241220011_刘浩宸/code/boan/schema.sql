CREATE TABLE IF NOT EXISTS hotels (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    city TEXT NOT NULL,
    address TEXT NOT NULL,
    stars INTEGER NOT NULL CHECK (stars BETWEEN 1 AND 5),
    facilities TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL CHECK (status IN ('pending','approved','rejected','delisted')),
    frozen INTEGER NOT NULL DEFAULT 0 CHECK (frozen IN (0, 1)),
    stopped INTEGER NOT NULL DEFAULT 0 CHECK (stopped IN (0, 1)),
    check_in_time TEXT NOT NULL,
    check_out_time TEXT NOT NULL,
    latest_arrival_time TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS room_types (
    id TEXT PRIMARY KEY,
    hotel_id TEXT NOT NULL REFERENCES hotels(id),
    name TEXT NOT NULL,
    bed_type TEXT NOT NULL,
    guest_capacity INTEGER NOT NULL CHECK (guest_capacity > 0),
    base_price INTEGER NOT NULL CHECK (base_price > 0),
    stopped INTEGER NOT NULL DEFAULT 0 CHECK (stopped IN (0, 1)),
    version INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS inventory (
    room_type_id TEXT NOT NULL REFERENCES room_types(id),
    day TEXT NOT NULL,
    capacity INTEGER NOT NULL CHECK (capacity >= 0),
    occupied INTEGER NOT NULL DEFAULT 0 CHECK (occupied BETWEEN 0 AND capacity),
    stopped INTEGER NOT NULL DEFAULT 0 CHECK (stopped IN (0, 1)),
    price INTEGER CHECK (price > 0),
    version INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (room_type_id, day)
);
CREATE TABLE IF NOT EXISTS rooms (
    id TEXT PRIMARY KEY,
    hotel_id TEXT NOT NULL REFERENCES hotels(id),
    room_type_id TEXT NOT NULL REFERENCES room_types(id),
    number TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('ready','occupied','dirty','maintenance')),
    UNIQUE (hotel_id, number)
);
CREATE TABLE IF NOT EXISTS accounts (
    id TEXT PRIMARY KEY,
    phone TEXT NOT NULL UNIQUE,
    salt BLOB NOT NULL,
    secret BLOB NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('customer','staff','manager','platform')),
    hotel_id TEXT REFERENCES hotels(id),
    failures INTEGER NOT NULL DEFAULT 0,
    locked_until TEXT,
    CHECK ((role IN ('staff','manager')) = (hotel_id IS NOT NULL))
);
CREATE TABLE IF NOT EXISTS sessions (
    digest TEXT PRIMARY KEY,
    account_id TEXT NOT NULL REFERENCES accounts(id),
    expires_at TEXT NOT NULL,
    verified_until TEXT
);
CREATE TABLE IF NOT EXISTS orders (
    id TEXT PRIMARY KEY,
    customer_id TEXT NOT NULL REFERENCES accounts(id),
    hotel_id TEXT NOT NULL REFERENCES hotels(id),
    room_type_id TEXT NOT NULL REFERENCES room_types(id),
    check_in TEXT NOT NULL,
    check_out TEXT NOT NULL CHECK (check_out > check_in),
    rooms INTEGER NOT NULL CHECK (rooms > 0),
    guests TEXT NOT NULL,
    status TEXT NOT NULL CHECK (
        status IN ('pending','confirmed','staying','done','cancelled','no_show')
    ),
    version INTEGER NOT NULL CHECK (version > 0),
    created_at TEXT NOT NULL,
    pay_deadline TEXT NOT NULL,
    arrival_deadline TEXT NOT NULL,
    departure_at TEXT NOT NULL,
    total INTEGER NOT NULL CHECK (total > 0),
    cancellation_fee INTEGER NOT NULL CHECK (cancellation_fee >= 0),
    no_show_fee INTEGER NOT NULL CHECK (no_show_fee >= 0),
    early_checkout_fee INTEGER NOT NULL CHECK (early_checkout_fee >= 0)
);
CREATE INDEX IF NOT EXISTS order_deadlines
    ON orders(status, pay_deadline, arrival_deadline);
CREATE INDEX IF NOT EXISTS hotel_orders ON orders(hotel_id, status);
CREATE INDEX IF NOT EXISTS order_intent
    ON orders(customer_id, hotel_id, room_type_id, check_in, check_out, rooms, created_at);
CREATE TABLE IF NOT EXISTS order_versions (
    order_id TEXT NOT NULL REFERENCES orders(id),
    version INTEGER NOT NULL,
    snapshot TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (order_id, version)
);
CREATE TABLE IF NOT EXISTS allocations (
    order_id TEXT NOT NULL REFERENCES orders(id),
    room_type_id TEXT NOT NULL,
    day TEXT NOT NULL,
    quantity INTEGER NOT NULL CHECK (quantity > 0),
    PRIMARY KEY (order_id, room_type_id, day),
    FOREIGN KEY (room_type_id, day) REFERENCES inventory(room_type_id, day)
);
CREATE TABLE IF NOT EXISTS allocation_events (
    id INTEGER PRIMARY KEY,
    order_id TEXT NOT NULL REFERENCES orders(id),
    room_type_id TEXT NOT NULL,
    day TEXT NOT NULL,
    delta INTEGER NOT NULL CHECK (delta != 0),
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS payments (
    id TEXT PRIMARY KEY,
    order_id TEXT NOT NULL REFERENCES orders(id),
    amount INTEGER NOT NULL CHECK (amount > 0),
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS payment_orders ON payments(order_id);
CREATE TABLE IF NOT EXISTS refunds (
    id TEXT PRIMARY KEY,
    order_id TEXT NOT NULL REFERENCES orders(id),
    amount INTEGER NOT NULL CHECK (amount > 0),
    status TEXT NOT NULL CHECK (status IN ('processing','refunded')),
    attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT 'settlement'
);
CREATE INDEX IF NOT EXISTS refund_orders ON refunds(order_id, status);
CREATE TABLE IF NOT EXISTS refund_allocations (
    refund_id TEXT NOT NULL REFERENCES refunds(id),
    payment_id TEXT NOT NULL REFERENCES payments(id),
    amount INTEGER NOT NULL CHECK (amount > 0),
    PRIMARY KEY (refund_id, payment_id)
);
CREATE TABLE IF NOT EXISTS requests (
    actor_id TEXT NOT NULL REFERENCES accounts(id),
    action TEXT NOT NULL,
    request_key TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    result TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (actor_id, action, request_key)
);
CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY,
    actor_id TEXT REFERENCES accounts(id),
    action TEXT NOT NULL,
    subject TEXT NOT NULL,
    details TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS audit_subject ON audit_log(subject, id);
CREATE TABLE IF NOT EXISTS stay_records (
    id TEXT PRIMARY KEY,
    order_id TEXT NOT NULL REFERENCES orders(id),
    room_id TEXT NOT NULL REFERENCES rooms(id),
    checked_in_at TEXT NOT NULL,
    checked_out_at TEXT,
    CHECK (checked_out_at IS NULL OR checked_out_at >= checked_in_at)
);
CREATE UNIQUE INDEX IF NOT EXISTS one_live_stay_per_room
    ON stay_records(room_id) WHERE checked_out_at IS NULL;
CREATE TABLE IF NOT EXISTS arrival_arrangements (
    order_id TEXT NOT NULL REFERENCES orders(id),
    version INTEGER NOT NULL,
    latest_arrival_at TEXT NOT NULL,
    operator_id TEXT NOT NULL REFERENCES accounts(id),
    contact_record TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (order_id, version)
);
CREATE TABLE IF NOT EXISTS complaints (
    id TEXT PRIMARY KEY,
    customer_id TEXT NOT NULL REFERENCES accounts(id),
    hotel_id TEXT NOT NULL REFERENCES hotels(id),
    order_id TEXT NOT NULL REFERENCES orders(id),
    text TEXT NOT NULL,
    evidence TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('registered','processing','closed')),
    conclusion TEXT NOT NULL DEFAULT '',
    closed_by TEXT REFERENCES accounts(id),
    created_at TEXT NOT NULL,
    closed_at TEXT
);
CREATE TABLE IF NOT EXISTS complaint_notes (
    id TEXT PRIMARY KEY,
    complaint_id TEXT NOT NULL REFERENCES complaints(id),
    actor_id TEXT NOT NULL REFERENCES accounts(id),
    text TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS booking_intents (
    fingerprint TEXT PRIMARY KEY,
    order_id TEXT NOT NULL REFERENCES orders(id),
    created_at TEXT NOT NULL
);
