-- Fake store schema. Shaped like a real e-commerce backend so the agent's tools
-- (Phase 2) and MCP server (Phase 4) can later swap in a real store API.
-- Every business table carries seller_id: multi-tenancy starts on day one.

CREATE TABLE IF NOT EXISTS sellers (
    seller_id   TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    support_tone TEXT NOT NULL,          -- used by the system prompt in Phase 1
    languages   TEXT NOT NULL            -- comma-separated, e.g. "en,hi"
);

CREATE TABLE IF NOT EXISTS customers (
    customer_id TEXT PRIMARY KEY,
    seller_id   TEXT NOT NULL REFERENCES sellers(seller_id),
    name        TEXT NOT NULL,
    phone       TEXT NOT NULL,           -- used for identity checks in Phase 2
    email       TEXT,
    city        TEXT NOT NULL,
    pincode     TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS orders (
    order_id     TEXT PRIMARY KEY,
    seller_id    TEXT NOT NULL REFERENCES sellers(seller_id),
    customer_id  TEXT NOT NULL REFERENCES customers(customer_id),
    product_name TEXT NOT NULL,
    category     TEXT NOT NULL,          -- some categories are non-returnable (see returns policy)
    on_sale      INTEGER NOT NULL DEFAULT 0,
    amount_inr   INTEGER NOT NULL,
    payment_mode TEXT NOT NULL CHECK (payment_mode IN ('prepaid', 'cod')),
    status       TEXT NOT NULL CHECK (status IN
                   ('placed', 'shipped', 'out_for_delivery', 'delivered', 'rto', 'cancelled')),
    created_at   TEXT NOT NULL,          -- ISO date
    delivered_at TEXT                    -- ISO date, only when delivered
);

CREATE TABLE IF NOT EXISTS shipments (
    awb            TEXT PRIMARY KEY,     -- air waybill = courier tracking number
    order_id       TEXT NOT NULL UNIQUE REFERENCES orders(order_id),
    courier        TEXT NOT NULL,
    status         TEXT NOT NULL,
    last_scan_city TEXT,
    last_scan_at   TEXT,
    eta            TEXT                  -- ISO date, null once delivered or returned
);

CREATE TABLE IF NOT EXISTS returns (
    return_id   TEXT PRIMARY KEY,
    order_id    TEXT NOT NULL REFERENCES orders(order_id),
    reason      TEXT NOT NULL,
    status      TEXT NOT NULL CHECK (status IN
                  ('requested', 'pending_approval', 'approved', 'rejected', 'picked_up', 'refunded')),
    created_at  TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_orders_customer ON orders(customer_id);
CREATE INDEX IF NOT EXISTS idx_customers_phone ON customers(phone);
