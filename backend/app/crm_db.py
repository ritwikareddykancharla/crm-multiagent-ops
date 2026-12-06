"""Simulated CRM, Orders, Policies, and Idempotency Ledger store (SQLite / Postgres-compatible).

Provides deterministic seed data for 18+ customers across Standard, VIP, and Enterprise tiers,
30+ multi-category orders, tier-specific return policy tables, and strict UNIQUE-constrained
idempotency & financial action ledgers so retries can never double-issue refunds or credits.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


SEED_POLICIES: List[Dict[str, Any]] = [
    {
        "tier": "Standard",
        "standard_window_days": 30,
        "extended_exception_days": 30,
        "auto_refund_cap_usd": 250.0,
        "max_goodwill_credit_usd": 25.0,
        "restocking_fee_waived": 0,
        "final_sale_exception_allowed": 0,
        "escalation_sla_minutes": 240,
    },
    {
        "tier": "VIP",
        "standard_window_days": 45,
        "extended_exception_days": 60,
        "auto_refund_cap_usd": 750.0,
        "max_goodwill_credit_usd": 75.0,
        "restocking_fee_waived": 1,
        "final_sale_exception_allowed": 1,
        "escalation_sla_minutes": 60,
    },
    {
        "tier": "Enterprise",
        "standard_window_days": 60,
        "extended_exception_days": 90,
        "auto_refund_cap_usd": 1500.0,
        "max_goodwill_credit_usd": 150.0,
        "restocking_fee_waived": 1,
        "final_sale_exception_allowed": 1,
        "escalation_sla_minutes": 15,
    },
]

SEED_CUSTOMERS: List[Dict[str, Any]] = [
    {"customer_id": "CUST-1001", "name": "Elena Rostova", "email": "elena.rostova@acmecloud.io", "tier": "Enterprise", "lifetime_value": 48200.0, "open_disputes": 0, "account_age_days": 940, "sla_hours": 1, "notes": "Strategic Fortune-500 hardware buyer"},
    {"customer_id": "CUST-1002", "name": "Marcus Vance", "email": "mvance@veridian.co", "tier": "VIP", "lifetime_value": 12450.0, "open_disputes": 0, "account_age_days": 610, "sla_hours": 2, "notes": "Top-5% repeat buyer, zero fraud flags"},
    {"customer_id": "CUST-1003", "name": "Priya Nair", "email": "priya.nair@gmail.com", "tier": "Standard", "lifetime_value": 640.0, "open_disputes": 0, "account_age_days": 180, "sla_hours": 12, "notes": "Standard retail consumer"},
    {"customer_id": "CUST-1004", "name": "Devon Brooks", "email": "dbrooks@northstar.dev", "tier": "VIP", "lifetime_value": 9800.0, "open_disputes": 1, "account_age_days": 520, "sla_hours": 2, "notes": "Prior shipping delay noted"},
    {"customer_id": "CUST-1005", "name": "Hannah Lindqvist", "email": "hannah@nordicbiotech.se", "tier": "Enterprise", "lifetime_value": 84500.0, "open_disputes": 0, "account_age_days": 1240, "sla_hours": 1, "notes": "Global MSA contract with dedicated TAM"},
    {"customer_id": "CUST-1006", "name": "Carlos Mendez", "email": "cmendez@outlook.com", "tier": "Standard", "lifetime_value": 310.0, "open_disputes": 0, "account_age_days": 95, "sla_hours": 24, "notes": "First-time electronics purchaser"},
    {"customer_id": "CUST-1007", "name": "Aisha Patel", "email": "aisha.patel@meridianfin.com", "tier": "VIP", "lifetime_value": 15900.0, "open_disputes": 0, "account_age_days": 780, "sla_hours": 2, "notes": "Loyalty Platinum member"},
    {"customer_id": "CUST-1008", "name": "Liam O'Connor", "email": "liam.oconnor@mail.io", "tier": "Standard", "lifetime_value": 890.0, "open_disputes": 1, "account_age_days": 245, "sla_hours": 12, "notes": "Frequent apparel shopper"},
    {"customer_id": "CUST-1009", "name": "Sophia Chen", "email": "schen@quantumdynamics.ai", "tier": "Enterprise", "lifetime_value": 112000.0, "open_disputes": 0, "account_age_days": 1410, "sla_hours": 1, "notes": "Annual enterprise fleet procurement"},
    {"customer_id": "CUST-1010", "name": "Jordan Taylor", "email": "jtaylor@proton.me", "tier": "Standard", "lifetime_value": 420.0, "open_disputes": 0, "account_age_days": 115, "sla_hours": 24, "notes": "Standard account"},
    {"customer_id": "CUST-1011", "name": "Mei-Ling Zhou", "email": "mzhou@apexmed.org", "tier": "VIP", "lifetime_value": 18200.0, "open_disputes": 0, "account_age_days": 860, "sla_hours": 2, "notes": "High-CSAT VIP healthcare buyer"},
    {"customer_id": "CUST-1012", "name": "Noah Goldstein", "email": "noah.g@fastmail.com", "tier": "Standard", "lifetime_value": 1150.0, "open_disputes": 0, "account_age_days": 340, "sla_hours": 12, "notes": "Multi-order consumer"},
    {"customer_id": "CUST-1013", "name": "Amara Okafor", "email": "amara@kestrelenergy.com", "tier": "Enterprise", "lifetime_value": 63400.0, "open_disputes": 1, "account_age_days": 1020, "sla_hours": 1, "notes": "Enterprise workstation renewal account"},
    {"customer_id": "CUST-1014", "name": "Lucas Bernard", "email": "lbernard@gmail.com", "tier": "Standard", "lifetime_value": 510.0, "open_disputes": 0, "account_age_days": 130, "sla_hours": 24, "notes": "Standard account"},
    {"customer_id": "CUST-1015", "name": "Rachel Kim", "email": "rkim@cobaltventures.io", "tier": "VIP", "lifetime_value": 14100.0, "open_disputes": 0, "account_age_days": 710, "sla_hours": 2, "notes": "VIP early adopter"},
    {"customer_id": "CUST-1016", "name": "Ethan Wright", "email": "ewright@yahoo.com", "tier": "Standard", "lifetime_value": 275.0, "open_disputes": 0, "account_age_days": 60, "sla_hours": 24, "notes": "New consumer account"},
    {"customer_id": "CUST-1017", "name": "Nadia Al-Mansoor", "email": "nadia@solarisgrid.io", "tier": "Enterprise", "lifetime_value": 95000.0, "open_disputes": 0, "account_age_days": 1150, "sla_hours": 1, "notes": "Enterprise priority SLA"},
    {"customer_id": "CUST-1018", "name": "Victor Morales", "email": "vmorales@mail.com", "tier": "VIP", "lifetime_value": 11300.0, "open_disputes": 0, "account_age_days": 590, "sla_hours": 2, "notes": "VIP member"},
]

SEED_ORDERS: List[Dict[str, Any]] = [
    # Standard refund eligibility orders
    {"order_id": "ORD-8801", "customer_id": "CUST-1003", "item_name": "Noise-Canceling Studio Headset", "category": "electronics", "amount_usd": 189.0, "days_since_delivery": 11, "status": "delivered", "warranty_active": 1, "tracking_carrier": "UPS"},
    {"order_id": "ORD-8802", "customer_id": "CUST-1006", "item_name": "Mechanical Low-Profile Keyboard", "category": "electronics", "amount_usd": 145.0, "days_since_delivery": 44, "status": "delivered", "warranty_active": 1, "tracking_carrier": "FedEx"},
    {"order_id": "ORD-8803", "customer_id": "CUST-1008", "item_name": "Merino Travel Blazer", "category": "apparel", "amount_usd": 210.0, "days_since_delivery": 18, "status": "delivered", "warranty_active": 0, "tracking_carrier": "UPS"},
    {"order_id": "ORD-8804", "customer_id": "CUST-1010", "item_name": "Clearance Winter Parka", "category": "final_sale", "amount_usd": 129.0, "days_since_delivery": 9, "status": "delivered", "warranty_active": 0, "tracking_carrier": "USPS"},
    {"order_id": "ORD-8805", "customer_id": "CUST-1012", "item_name": "USB-C Thunderbolt 4 Dock", "category": "electronics", "amount_usd": 240.0, "days_since_delivery": 22, "status": "defective_reported", "warranty_active": 1, "tracking_carrier": "FedEx"},
    {"order_id": "ORD-8806", "customer_id": "CUST-1014", "item_name": "4K UltraWide Creator Monitor", "category": "electronics", "amount_usd": 620.0, "days_since_delivery": 8, "status": "delivered", "warranty_active": 1, "tracking_carrier": "UPS"},
    {"order_id": "ORD-8807", "customer_id": "CUST-1016", "item_name": "Portable SSD 2TB", "category": "electronics", "amount_usd": 175.0, "days_since_delivery": 5, "status": "delivered", "warranty_active": 1, "tracking_carrier": "FedEx"},
    {"order_id": "ORD-8808", "customer_id": "CUST-1003", "item_name": "Ergonomic Vertical Mouse", "category": "electronics", "amount_usd": 85.0, "days_since_delivery": 3, "status": "in_transit", "warranty_active": 1, "tracking_carrier": "UPS"},
    {"order_id": "ORD-8809", "customer_id": "CUST-1010", "item_name": "Smart Desk Lamp Pro", "category": "electronics", "amount_usd": 98.0, "days_since_delivery": 14, "status": "refunded", "warranty_active": 1, "tracking_carrier": "USPS"},
    {"order_id": "ORD-8810", "customer_id": "CUST-1014", "item_name": "Wireless Travel Charger", "category": "electronics", "amount_usd": 64.0, "days_since_delivery": 28, "status": "delivered", "warranty_active": 1, "tracking_carrier": "UPS"},
    # VIP & Enterprise policy exception orders
    {"order_id": "ORD-9101", "customer_id": "CUST-1002", "item_name": "Executive Leather Weekender", "category": "final_sale", "amount_usd": 340.0, "days_since_delivery": 21, "status": "delivered", "warranty_active": 0, "tracking_carrier": "UPS"},
    {"order_id": "ORD-9102", "customer_id": "CUST-1007", "item_name": "Pro ANC Earbuds Gen 3", "category": "electronics", "amount_usd": 295.0, "days_since_delivery": 54, "status": "delivered", "warranty_active": 1, "tracking_carrier": "FedEx"},
    {"order_id": "ORD-9103", "customer_id": "CUST-1001", "item_name": "Enterprise Edge Gateway X4", "category": "enterprise_hw", "amount_usd": 1280.0, "days_since_delivery": 78, "status": "defective_reported", "warranty_active": 1, "tracking_carrier": "DHL"},
    {"order_id": "ORD-9104", "customer_id": "CUST-1011", "item_name": "Surgical-Grade Tablet Mount", "category": "electronics", "amount_usd": 420.0, "days_since_delivery": 58, "status": "delivered", "warranty_active": 1, "tracking_carrier": "FedEx"},
    {"order_id": "ORD-9105", "customer_id": "CUST-1005", "item_name": "Rackmount Fiber Switch 24P", "category": "enterprise_hw", "amount_usd": 2450.0, "days_since_delivery": 42, "status": "defective_reported", "warranty_active": 1, "tracking_carrier": "DHL"},
    {"order_id": "ORD-9106", "customer_id": "CUST-1015", "item_name": "Carbon Travel Tripod (Final Sale)", "category": "final_sale", "amount_usd": 265.0, "days_since_delivery": 19, "status": "delivered", "warranty_active": 0, "tracking_carrier": "UPS"},
    {"order_id": "ORD-9107", "customer_id": "CUST-1018", "item_name": "Studio Condenser Mic Kit", "category": "electronics", "amount_usd": 490.0, "days_since_delivery": 72, "status": "delivered", "warranty_active": 1, "tracking_carrier": "UPS"},
    {"order_id": "ORD-9108", "customer_id": "CUST-1009", "item_name": "AI Telemetry Sensor Array", "category": "enterprise_hw", "amount_usd": 1150.0, "days_since_delivery": 82, "status": "delivered", "warranty_active": 1, "tracking_carrier": "FedEx"},
    # Multi-order dispute sets (same customer has multiple orders!)
    {"order_id": "ORD-7201", "customer_id": "CUST-1012", "item_name": "Dual Monitor Arm", "category": "electronics", "amount_usd": 115.0, "days_since_delivery": 12, "status": "delivered", "warranty_active": 1, "tracking_carrier": "UPS"},
    {"order_id": "ORD-7202", "customer_id": "CUST-1012", "item_name": "Acoustic Desk Panels", "category": "apparel", "amount_usd": 160.0, "days_since_delivery": 9, "status": "partially_delivered", "warranty_active": 0, "tracking_carrier": "UPS"},
    {"order_id": "ORD-7203", "customer_id": "CUST-1004", "item_name": "Developer Docking Hub", "category": "electronics", "amount_usd": 310.0, "days_since_delivery": 15, "status": "delivered", "warranty_active": 1, "tracking_carrier": "FedEx"},
    {"order_id": "ORD-7204", "customer_id": "CUST-1004", "item_name": "4K Webcam Pro", "category": "electronics", "amount_usd": 225.0, "days_since_delivery": 16, "status": "defective_reported", "warranty_active": 1, "tracking_carrier": "FedEx"},
    {"order_id": "ORD-7205", "customer_id": "CUST-1013", "item_name": "Workstation GPU Riser Kit", "category": "enterprise_hw", "amount_usd": 890.0, "days_since_delivery": 25, "status": "delivered", "warranty_active": 1, "tracking_carrier": "DHL"},
    {"order_id": "ORD-7206", "customer_id": "CUST-1013", "item_name": "Redundant PSU Module 1600W", "category": "enterprise_hw", "amount_usd": 640.0, "days_since_delivery": 25, "status": "partially_delivered", "warranty_active": 1, "tracking_carrier": "DHL"},
    {"order_id": "ORD-7207", "customer_id": "CUST-1008", "item_name": "Waterproof Commuter Pack", "category": "apparel", "amount_usd": 175.0, "days_since_delivery": 48, "status": "delivered", "warranty_active": 0, "tracking_carrier": "USPS"},
    {"order_id": "ORD-7208", "customer_id": "CUST-1008", "item_name": "Thermal Tech Hoodie", "category": "apparel", "amount_usd": 120.0, "days_since_delivery": 7, "status": "defective_reported", "warranty_active": 0, "tracking_carrier": "UPS"},
    {"order_id": "ORD-7209", "customer_id": "CUST-1017", "item_name": "Industrial IoT Gateway", "category": "enterprise_hw", "amount_usd": 1390.0, "days_since_delivery": 18, "status": "defective_reported", "warranty_active": 1, "tracking_carrier": "DHL"},
    {"order_id": "ORD-7210", "customer_id": "CUST-1017", "item_name": "DIN Rail Power Supply", "category": "enterprise_hw", "amount_usd": 290.0, "days_since_delivery": 18, "status": "delivered", "warranty_active": 1, "tracking_carrier": "DHL"},
    # Angry / escalation & chaos orders
    {"order_id": "ORD-9501", "customer_id": "CUST-1005", "item_name": "Core Datacenter Transceiver Pack", "category": "enterprise_hw", "amount_usd": 3800.0, "days_since_delivery": 10, "status": "defective_reported", "warranty_active": 1, "tracking_carrier": "DHL"},
    {"order_id": "ORD-9502", "customer_id": "CUST-1004", "item_name": "Smart Ergonomic Standing Desk", "category": "electronics", "amount_usd": 680.0, "days_since_delivery": 14, "status": "partially_delivered", "warranty_active": 1, "tracking_carrier": "FedEx"},
    {"order_id": "ORD-9503", "customer_id": "CUST-1006", "item_name": "Bluetooth Conference Speaker", "category": "electronics", "amount_usd": 195.0, "days_since_delivery": 6, "status": "defective_reported", "warranty_active": 1, "tracking_carrier": "UPS"},
    {"order_id": "ORD-9504", "customer_id": "CUST-1002", "item_name": "Titanium Travel Watch", "category": "electronics", "amount_usd": 520.0, "days_since_delivery": 12, "status": "defective_reported", "warranty_active": 1, "tracking_carrier": "FedEx"},
    {"order_id": "ORD-9505", "customer_id": "CUST-1009", "item_name": "GPU Inference Node Chassis", "category": "enterprise_hw", "amount_usd": 1450.0, "days_since_delivery": 20, "status": "defective_reported", "warranty_active": 1, "tracking_carrier": "DHL"},
    {"order_id": "ORD-9506", "customer_id": "CUST-1015", "item_name": "OLED Portable Reference Display", "category": "electronics", "amount_usd": 590.0, "days_since_delivery": 9, "status": "delivered", "warranty_active": 1, "tracking_carrier": "UPS"},
]


class CRMDatabase:
    """SQLite-backed CRM + Order + Idempotency Ledger store (Postgres-compatible schema)."""

    def __init__(self, db_path: Optional[str] = None) -> None:
        self.db_path = db_path or os.getenv("CRM_DB_PATH", ":memory:")
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()
        self._seed_if_empty()

    def _init_schema(self) -> None:
        with self._lock:
            cur = self._conn.cursor()
            cur.executescript(
                """
                CREATE TABLE IF NOT EXISTS customers (
                    customer_id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    email TEXT NOT NULL,
                    tier TEXT NOT NULL,
                    lifetime_value REAL NOT NULL,
                    open_disputes INTEGER NOT NULL DEFAULT 0,
                    account_age_days INTEGER NOT NULL DEFAULT 0,
                    sla_hours INTEGER NOT NULL DEFAULT 24,
                    notes TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS orders (
                    order_id TEXT PRIMARY KEY,
                    customer_id TEXT NOT NULL,
                    item_name TEXT NOT NULL,
                    category TEXT NOT NULL,
                    amount_usd REAL NOT NULL,
                    days_since_delivery INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    warranty_active INTEGER NOT NULL DEFAULT 1,
                    tracking_carrier TEXT NOT NULL DEFAULT 'UPS',
                    FOREIGN KEY (customer_id) REFERENCES customers(customer_id)
                );

                CREATE TABLE IF NOT EXISTS return_policies (
                    tier TEXT PRIMARY KEY,
                    standard_window_days INTEGER NOT NULL,
                    extended_exception_days INTEGER NOT NULL,
                    auto_refund_cap_usd REAL NOT NULL,
                    max_goodwill_credit_usd REAL NOT NULL,
                    restocking_fee_waived INTEGER NOT NULL,
                    final_sale_exception_allowed INTEGER NOT NULL,
                    escalation_sla_minutes INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS idempotency_ledger (
                    idempotency_key TEXT PRIMARY KEY,
                    tool_name TEXT NOT NULL,
                    ticket_id TEXT NOT NULL,
                    customer_id TEXT NOT NULL,
                    order_id TEXT,
                    action_type TEXT NOT NULL,
                    amount_usd REAL NOT NULL DEFAULT 0.0,
                    request_hash TEXT NOT NULL,
                    response_json TEXT NOT NULL,
                    status TEXT NOT NULL,
                    attempt_count INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS refund_ledger (
                    refund_id TEXT PRIMARY KEY,
                    idempotency_key TEXT UNIQUE,
                    ticket_id TEXT NOT NULL,
                    order_id TEXT NOT NULL,
                    customer_id TEXT NOT NULL,
                    amount_usd REAL NOT NULL,
                    reason TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS credit_ledger (
                    credit_id TEXT PRIMARY KEY,
                    idempotency_key TEXT UNIQUE,
                    ticket_id TEXT NOT NULL,
                    customer_id TEXT NOT NULL,
                    amount_usd REAL NOT NULL,
                    reason TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS escalation_tickets (
                    escalation_id TEXT PRIMARY KEY,
                    idempotency_key TEXT UNIQUE,
                    ticket_id TEXT NOT NULL,
                    customer_id TEXT NOT NULL,
                    order_id TEXT,
                    priority TEXT NOT NULL,
                    queue TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                """
            )
            self._conn.commit()

    def _seed_if_empty(self) -> None:
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("SELECT COUNT(*) FROM customers")
            if cur.fetchone()[0] > 0:
                return
            cur.executemany(
                """
                INSERT INTO return_policies (
                    tier, standard_window_days, extended_exception_days,
                    auto_refund_cap_usd, max_goodwill_credit_usd,
                    restocking_fee_waived, final_sale_exception_allowed,
                    escalation_sla_minutes
                ) VALUES (
                    :tier, :standard_window_days, :extended_exception_days,
                    :auto_refund_cap_usd, :max_goodwill_credit_usd,
                    :restocking_fee_waived, :final_sale_exception_allowed,
                    :escalation_sla_minutes
                )
                """,
                SEED_POLICIES,
            )
            cur.executemany(
                """
                INSERT INTO customers (
                    customer_id, name, email, tier, lifetime_value,
                    open_disputes, account_age_days, sla_hours, notes
                ) VALUES (
                    :customer_id, :name, :email, :tier, :lifetime_value,
                    :open_disputes, :account_age_days, :sla_hours, :notes
                )
                """,
                SEED_CUSTOMERS,
            )
            cur.executemany(
                """
                INSERT INTO orders (
                    order_id, customer_id, item_name, category, amount_usd,
                    days_since_delivery, status, warranty_active, tracking_carrier
                ) VALUES (
                    :order_id, :customer_id, :item_name, :category, :amount_usd,
                    :days_since_delivery, :status, :warranty_active, :tracking_carrier
                )
                """,
                SEED_ORDERS,
            )
            self._conn.commit()

    def reset_order_statuses(self) -> None:
        """Restore seeded order statuses while preserving transactional & idempotency ledgers."""
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("DELETE FROM orders")
            cur.executemany(
                """
                INSERT INTO orders (
                    order_id, customer_id, item_name, category, amount_usd,
                    days_since_delivery, status, warranty_active, tracking_carrier
                ) VALUES (
                    :order_id, :customer_id, :item_name, :category, :amount_usd,
                    :days_since_delivery, :status, :warranty_active, :tracking_carrier
                )
                """,
                SEED_ORDERS,
            )
            self._conn.commit()

    def reset_ledgers(self) -> None:
        """Clear transactional ledgers and restore seeded order statuses (useful for benchmarks & tests)."""
        with self._lock:
            cur = self._conn.cursor()
            cur.executescript(
                """
                DELETE FROM idempotency_ledger;
                DELETE FROM refund_ledger;
                DELETE FROM credit_ledger;
                DELETE FROM escalation_tickets;
                DELETE FROM orders;
                """
            )
            cur.executemany(
                """
                INSERT INTO orders (
                    order_id, customer_id, item_name, category, amount_usd,
                    days_since_delivery, status, warranty_active, tracking_carrier
                ) VALUES (
                    :order_id, :customer_id, :item_name, :category, :amount_usd,
                    :days_since_delivery, :status, :warranty_active, :tracking_carrier
                )
                """,
                SEED_ORDERS,
            )
            self._conn.commit()

    def get_customer(self, customer_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM customers WHERE customer_id = ?", (customer_id,)
            ).fetchone()
            return dict(row) if row else None

    def list_customers(self) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM customers ORDER BY lifetime_value DESC"
            ).fetchall()
            return [dict(r) for r in rows]

    def get_orders_for_customer(
        self, customer_id: str, order_id: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        with self._lock:
            if order_id:
                rows = self._conn.execute(
                    "SELECT * FROM orders WHERE customer_id = ? AND order_id = ?",
                    (customer_id, order_id),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM orders WHERE customer_id = ? ORDER BY days_since_delivery ASC",
                    (customer_id,),
                ).fetchall()
            return [dict(r) for r in rows]

    def get_order(self, order_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM orders WHERE order_id = ?", (order_id,)
            ).fetchone()
            return dict(row) if row else None

    def get_return_policy(self, tier: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM return_policies WHERE tier = ?", (tier,)
            ).fetchone()
            return dict(row) if row else None

    def get_idempotency_record(self, idempotency_key: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM idempotency_ledger WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
            return dict(row) if row else None

    def increment_idempotency_attempt(self, idempotency_key: str) -> int:
        with self._lock:
            self._conn.execute(
                "UPDATE idempotency_ledger SET attempt_count = attempt_count + 1 WHERE idempotency_key = ?",
                (idempotency_key,),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT attempt_count FROM idempotency_ledger WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
            return int(row["attempt_count"]) if row else 1

    def commit_refund(
        self,
        *,
        ticket_id: str,
        customer_id: str,
        order_id: str,
        amount_usd: float,
        reason: str,
        idempotency_key: Optional[str],
        request_hash: str,
    ) -> Dict[str, Any]:
        with self._lock:
            now = _utc_now()
            refund_id = f"REF-{uuid.uuid4().hex[:8].upper()}"
            response = {
                "refund_id": refund_id,
                "ticket_id": ticket_id,
                "order_id": order_id,
                "customer_id": customer_id,
                "amount_usd": round(amount_usd, 2),
                "status": "issued",
                "idempotency_key": idempotency_key,
                "created_at": now,
            }
            cur = self._conn.cursor()
            cur.execute(
                """
                INSERT INTO refund_ledger (
                    refund_id, idempotency_key, ticket_id, order_id,
                    customer_id, amount_usd, reason, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    refund_id,
                    idempotency_key,
                    ticket_id,
                    order_id,
                    customer_id,
                    round(amount_usd, 2),
                    reason,
                    now,
                ),
            )
            cur.execute(
                "UPDATE orders SET status = 'refunded' WHERE order_id = ?",
                (order_id,),
            )
            if idempotency_key:
                cur.execute(
                    """
                    INSERT INTO idempotency_ledger (
                        idempotency_key, tool_name, ticket_id, customer_id, order_id,
                        action_type, amount_usd, request_hash, response_json,
                        status, attempt_count, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        idempotency_key,
                        "issue_refund",
                        ticket_id,
                        customer_id,
                        order_id,
                        "refund",
                        round(amount_usd, 2),
                        request_hash,
                        json.dumps(response),
                        "committed",
                        1,
                        now,
                    ),
                )
            self._conn.commit()
            return response

    def commit_credit(
        self,
        *,
        ticket_id: str,
        customer_id: str,
        amount_usd: float,
        reason: str,
        idempotency_key: Optional[str],
        request_hash: str,
    ) -> Dict[str, Any]:
        with self._lock:
            now = _utc_now()
            credit_id = f"CRD-{uuid.uuid4().hex[:8].upper()}"
            response = {
                "credit_id": credit_id,
                "ticket_id": ticket_id,
                "customer_id": customer_id,
                "amount_usd": round(amount_usd, 2),
                "status": "applied",
                "idempotency_key": idempotency_key,
                "created_at": now,
            }
            cur = self._conn.cursor()
            cur.execute(
                """
                INSERT INTO credit_ledger (
                    credit_id, idempotency_key, ticket_id, customer_id,
                    amount_usd, reason, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    credit_id,
                    idempotency_key,
                    ticket_id,
                    customer_id,
                    round(amount_usd, 2),
                    reason,
                    now,
                ),
            )
            if idempotency_key:
                cur.execute(
                    """
                    INSERT INTO idempotency_ledger (
                        idempotency_key, tool_name, ticket_id, customer_id, order_id,
                        action_type, amount_usd, request_hash, response_json,
                        status, attempt_count, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        idempotency_key,
                        "apply_account_credit",
                        ticket_id,
                        customer_id,
                        None,
                        "account_credit",
                        round(amount_usd, 2),
                        request_hash,
                        json.dumps(response),
                        "committed",
                        1,
                        now,
                    ),
                )
            self._conn.commit()
            return response

    def commit_escalation(
        self,
        *,
        ticket_id: str,
        customer_id: str,
        order_id: Optional[str],
        priority: str,
        queue: str,
        summary: str,
        idempotency_key: Optional[str],
        request_hash: str,
    ) -> Dict[str, Any]:
        with self._lock:
            now = _utc_now()
            escalation_id = f"ESC-{uuid.uuid4().hex[:8].upper()}"
            response = {
                "escalation_id": escalation_id,
                "ticket_id": ticket_id,
                "customer_id": customer_id,
                "order_id": order_id,
                "priority": priority,
                "queue": queue,
                "status": "escalated",
                "idempotency_key": idempotency_key,
                "created_at": now,
            }
            cur = self._conn.cursor()
            cur.execute(
                """
                INSERT INTO escalation_tickets (
                    escalation_id, idempotency_key, ticket_id, customer_id,
                    order_id, priority, queue, summary, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    escalation_id,
                    idempotency_key,
                    ticket_id,
                    customer_id,
                    order_id,
                    priority,
                    queue,
                    summary,
                    now,
                ),
            )
            if idempotency_key:
                cur.execute(
                    """
                    INSERT INTO idempotency_ledger (
                        idempotency_key, tool_name, ticket_id, customer_id, order_id,
                        action_type, amount_usd, request_hash, response_json,
                        status, attempt_count, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        idempotency_key,
                        "create_escalation_ticket",
                        ticket_id,
                        customer_id,
                        order_id,
                        "escalation",
                        0.0,
                        request_hash,
                        json.dumps(response),
                        "committed",
                        1,
                        now,
                    ),
                )
            self._conn.commit()
            return response

    def count_duplicates(self) -> Dict[str, int]:
        """Count duplicate mutating rows across refund, credit, and escalation ledgers for the same ticket."""
        with self._lock:
            dup_refunds = self._conn.execute(
                """
                SELECT COALESCE(SUM(cnt - 1), 0) AS dups FROM (
                    SELECT ticket_id, order_id, COUNT(*) AS cnt
                    FROM refund_ledger
                    GROUP BY ticket_id, order_id
                    HAVING COUNT(*) > 1
                )
                """
            ).fetchone()["dups"]
            dup_credits = self._conn.execute(
                """
                SELECT COALESCE(SUM(cnt - 1), 0) AS dups FROM (
                    SELECT ticket_id, customer_id, COUNT(*) AS cnt
                    FROM credit_ledger
                    GROUP BY ticket_id, customer_id
                    HAVING COUNT(*) > 1
                )
                """
            ).fetchone()["dups"]
            dup_escalations = self._conn.execute(
                """
                SELECT COALESCE(SUM(cnt - 1), 0) AS dups FROM (
                    SELECT ticket_id, customer_id, COUNT(*) AS cnt
                    FROM escalation_tickets
                    GROUP BY ticket_id, customer_id
                    HAVING COUNT(*) > 1
                )
                """
            ).fetchone()["dups"]
            return {
                "duplicate_refunds": int(dup_refunds),
                "duplicate_credits": int(dup_credits),
                "duplicate_escalations": int(dup_escalations),
                "total_duplicate_mutations": int(dup_refunds + dup_credits + dup_escalations),
            }

    def get_ledger_snapshot(self, limit: int = 50) -> Dict[str, Any]:
        with self._lock:
            idem_rows = [
                dict(r)
                for r in self._conn.execute(
                    "SELECT * FROM idempotency_ledger ORDER BY created_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            ]
            refunds = [
                dict(r)
                for r in self._conn.execute(
                    "SELECT * FROM refund_ledger ORDER BY created_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            ]
            credits = [
                dict(r)
                for r in self._conn.execute(
                    "SELECT * FROM credit_ledger ORDER BY created_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            ]
            escalations = [
                dict(r)
                for r in self._conn.execute(
                    "SELECT * FROM escalation_tickets ORDER BY created_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            ]
            replays_blocked = sum(max(0, int(r["attempt_count"]) - 1) for r in idem_rows)
            dups = self.count_duplicates()
            return {
                "summary": {
                    "idempotency_keys_recorded": len(idem_rows),
                    "refunds_committed": len(refunds),
                    "credits_committed": len(credits),
                    "escalations_committed": len(escalations),
                    "duplicate_replays_intercepted": replays_blocked,
                    **dups,
                },
                "idempotency_ledger": idem_rows,
                "refund_ledger": refunds,
                "credit_ledger": credits,
                "escalation_tickets": escalations,
            }

    def close(self) -> None:
        with self._lock:
            self._conn.close()


def build_idempotency_key(
    ticket_id: str,
    tool_name: str,
    target_id: str,
    amount_usd: float = 0.0,
) -> str:
    """Create a deterministic, collision-resistant idempotency key for a mutating MCP tool call."""
    clean_tool = tool_name.strip().lower()
    canonical = f"{ticket_id.strip().upper()}|{clean_tool}|{target_id.strip().upper()}|{round(amount_usd, 2):.2f}"
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]
    return f"idem_{clean_tool}_{digest}"
