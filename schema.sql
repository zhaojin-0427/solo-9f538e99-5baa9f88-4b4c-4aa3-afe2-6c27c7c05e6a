PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS wiring_tables (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    label       TEXT NOT NULL,
    pairs_json  TEXT NOT NULL,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS test_methods (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    label       TEXT NOT NULL DEFAULT '',
    socket_a    TEXT NOT NULL,
    socket_b    TEXT NOT NULL,
    seconds     INTEGER NOT NULL CHECK (seconds >= 0),
    plugs       INTEGER NOT NULL CHECK (plugs >= 0),
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sockets (
    name        TEXT PRIMARY KEY,
    status      TEXT NOT NULL DEFAULT 'free' CHECK (status IN ('free', 'busy')),
    updated_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS orders (
    id                     INTEGER PRIMARY KEY AUTOINCREMENT,
    status                 TEXT NOT NULL CHECK (status IN ('pending', 'active', 'completed', 'voided')),
    unfinished_slot        INTEGER UNIQUE,
    plan_json              TEXT NOT NULL,
    planned_seconds        INTEGER NOT NULL,
    planned_plugs          INTEGER NOT NULL,
    actual_seconds         INTEGER NOT NULL DEFAULT 0,
    actual_plugs           INTEGER NOT NULL DEFAULT 0,
    current_node           TEXT,
    identified_table_id    INTEGER,
    identified_table_label TEXT,
    void_reason            TEXT,
    created_at             TEXT NOT NULL,
    started_at             TEXT,
    finished_at            TEXT
);

CREATE TABLE IF NOT EXISTS order_reports (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id     INTEGER NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
    node_id      TEXT NOT NULL,
    step_index   INTEGER NOT NULL,
    test_label   TEXT NOT NULL,
    socket_a     TEXT NOT NULL,
    socket_b     TEXT NOT NULL,
    outcome      TEXT NOT NULL CHECK (outcome IN ('connected', 'open')),
    seconds      INTEGER NOT NULL,
    plugs        INTEGER NOT NULL,
    reported_at  TEXT NOT NULL,
    UNIQUE (order_id, node_id)
);

CREATE TABLE IF NOT EXISTS order_events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id    INTEGER NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
    event       TEXT NOT NULL,
    detail      TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_orders_status ON orders(status);
CREATE INDEX IF NOT EXISTS idx_reports_order ON order_reports(order_id);
