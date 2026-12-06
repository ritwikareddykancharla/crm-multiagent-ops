-- Contact-Center Ledger Schema (PostgreSQL 16+ / SQLite 3.24+ compatible)
-- Enforces database-level idempotency via UNIQUE(refunds.idempotency_key)
-- so post-commit timeout retries execute INSERT ... ON CONFLICT (idempotency_key) DO NOTHING.

CREATE TABLE IF NOT EXISTS customers (
    customer_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    email TEXT NOT NULL,
    tier TEXT NOT NULL CHECK (tier IN ('Standard', 'VIP', 'Enterprise')),
    lifetime_value_cents INTEGER NOT NULL DEFAULT 0,
    open_disputes INTEGER NOT NULL DEFAULT 0,
    account_age_days INTEGER NOT NULL DEFAULT 0,
    sla_hours INTEGER NOT NULL DEFAULT 24,
    notes TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS orders (
    order_id TEXT PRIMARY KEY,
    customer_id TEXT NOT NULL REFERENCES customers(customer_id),
    item_name TEXT NOT NULL,
    category TEXT NOT NULL CHECK (
        category IN (
            'electronics',
            'apparel',
            'final_sale',
            'digital_license',
            'enterprise_hw',
            'perishable'
        )
    ),
    amount_cents INTEGER NOT NULL CHECK (amount_cents >= 0),
    days_since_delivery INTEGER NOT NULL CHECK (days_since_delivery >= 0),
    status TEXT NOT NULL CHECK (
        status IN (
            'delivered',
            'defective_reported',
            'partially_delivered',
            'in_transit',
            'refunded'
        )
    ),
    warranty_active BOOLEAN NOT NULL DEFAULT TRUE,
    tracking_carrier TEXT NOT NULL DEFAULT 'UPS',
    created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS tickets (
    ticket_id TEXT PRIMARY KEY,
    customer_id TEXT NOT NULL,
    order_id TEXT,
    channel TEXT NOT NULL DEFAULT 'chat',
    message TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open' CHECK (
        status IN ('open', 'resolved_refund', 'escalated')
    ),
    assigned_queue TEXT,
    policy_clause TEXT,
    escalation_reason TEXT,
    resolution_summary TEXT,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS refunds (
    refund_id TEXT PRIMARY KEY,
    idempotency_key TEXT NOT NULL UNIQUE,
    ticket_id TEXT NOT NULL,
    order_id TEXT NOT NULL,
    amount_cents INTEGER NOT NULL CHECK (amount_cents > 0),
    reason TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'issued' CHECK (status IN ('issued', 'already_processed')),
    attempt_count INTEGER NOT NULL DEFAULT 1,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_orders_customer_id ON orders(customer_id);
CREATE INDEX IF NOT EXISTS idx_tickets_customer_id ON tickets(customer_id);
CREATE INDEX IF NOT EXISTS idx_refunds_ticket_order ON refunds(ticket_id, order_id);
