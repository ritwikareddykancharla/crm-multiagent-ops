"""Contact-center relational store supporting PostgreSQL (psycopg) and SQLite parity.

Executes the 4-table DDL in ``sql/schema.sql`` (`customers`, `orders`, `tickets`, `refunds`)
with a database-level ``UNIQUE`` constraint on ``refunds.idempotency_key`` and identical
``INSERT INTO refunds (...) VALUES (...) ON CONFLICT (idempotency_key) DO NOTHING``
semantics across PostgreSQL and SQLite.
"""

from __future__ import annotations

import os
import sqlite3
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

try:
    import psycopg
    from psycopg.rows import dict_row
except ImportError:  # pragma: no cover - optional in SQLite-only Lambda environments
    psycopg = None  # type: ignore[assignment]
    dict_row = None  # type: ignore[assignment]

SCHEMA_PATH = Path(__file__).resolve().parents[2] / "sql" / "schema.sql"


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def build_refund_idempotency_key(ticket_id: str, order_id: str) -> str:
    """Deterministic idempotency key for refund writes: ``{ticket_id}:{order_id}:refund``."""
    return f"{ticket_id.strip()}:{order_id.strip()}:refund"


NON_RETURNABLE_ALL_TIERS = ("digital_license", "perishable")

TIER_POLICIES: Dict[str, Dict[str, Any]] = {
    "Standard": {
        "tier": "Standard",
        "full_refund_window_days": 30,
        "partial_refund_window_days": 45,
        "partial_refund_pct": 50,
        "auto_refund_cap_cents": 25_000,
        "final_sale_allowed": False,
        "final_sale_window_days": 0,
        "defective_extended_full_days": 30,
        "escalation_sla_minutes": 240,
        "non_returnable_categories": ["final_sale", "digital_license", "perishable"],
    },
    "VIP": {
        "tier": "VIP",
        "full_refund_window_days": 45,
        "partial_refund_window_days": 60,
        "partial_refund_pct": 75,
        "auto_refund_cap_cents": 75_000,
        "final_sale_allowed": True,
        "final_sale_window_days": 30,
        "defective_extended_full_days": 45,
        "escalation_sla_minutes": 60,
        "non_returnable_categories": ["digital_license", "perishable"],
    },
    "Enterprise": {
        "tier": "Enterprise",
        "full_refund_window_days": 60,
        "partial_refund_window_days": 90,
        "partial_refund_pct": 80,
        "auto_refund_cap_cents": 150_000,
        "final_sale_allowed": True,
        "final_sale_window_days": 45,
        "defective_extended_full_days": 90,
        "escalation_sla_minutes": 15,
        "non_returnable_categories": ["digital_license", "perishable"],
    },
}

SEED_CUSTOMERS: List[Dict[str, Any]] = [
    {"customer_id": "CUST-1001", "name": "Elena Rostova", "email": "elena.rostova@acmecloud.io", "tier": "Enterprise", "lifetime_value_cents": 4_820_000, "open_disputes": 0, "account_age_days": 940, "sla_hours": 1, "notes": "Fortune-500 hardware procurement account"},
    {"customer_id": "CUST-1002", "name": "Marcus Vance", "email": "mvance@veridian.co", "tier": "VIP", "lifetime_value_cents": 1_245_000, "open_disputes": 0, "account_age_days": 610, "sla_hours": 2, "notes": "Top-5% repeat buyer, clean history"},
    {"customer_id": "CUST-1003", "name": "Priya Nair", "email": "priya.nair@gmail.com", "tier": "Standard", "lifetime_value_cents": 64_000, "open_disputes": 0, "account_age_days": 180, "sla_hours": 12, "notes": "Standard retail consumer"},
    {"customer_id": "CUST-1004", "name": "Devon Brooks", "email": "dbrooks@northstar.dev", "tier": "VIP", "lifetime_value_cents": 980_000, "open_disputes": 1, "account_age_days": 520, "sla_hours": 2, "notes": "Repeat hardware buyer"},
    {"customer_id": "CUST-1005", "name": "Hannah Lindqvist", "email": "hannah@nordicbiotech.se", "tier": "Enterprise", "lifetime_value_cents": 8_450_000, "open_disputes": 0, "account_age_days": 1240, "sla_hours": 1, "notes": "Global MSA contract with dedicated TAM"},
    {"customer_id": "CUST-1006", "name": "Carlos Mendez", "email": "cmendez@outlook.com", "tier": "Standard", "lifetime_value_cents": 31_000, "open_disputes": 0, "account_age_days": 95, "sla_hours": 24, "notes": "Standard electronics customer"},
    {"customer_id": "CUST-1007", "name": "Aisha Patel", "email": "aisha.patel@meridianfin.com", "tier": "VIP", "lifetime_value_cents": 1_590_000, "open_disputes": 0, "account_age_days": 780, "sla_hours": 2, "notes": "Platinum loyalty account"},
    {"customer_id": "CUST-1008", "name": "Liam O'Connor", "email": "liam.oconnor@mail.io", "tier": "Standard", "lifetime_value_cents": 89_000, "open_disputes": 1, "account_age_days": 245, "sla_hours": 12, "notes": "Multi-order apparel buyer"},
    {"customer_id": "CUST-1009", "name": "Sophia Chen", "email": "schen@quantumdynamics.ai", "tier": "Enterprise", "lifetime_value_cents": 11_200_000, "open_disputes": 0, "account_age_days": 1410, "sla_hours": 1, "notes": "Annual enterprise fleet procurement"},
    {"customer_id": "CUST-1010", "name": "Jordan Taylor", "email": "jtaylor@proton.me", "tier": "Standard", "lifetime_value_cents": 42_000, "open_disputes": 0, "account_age_days": 115, "sla_hours": 24, "notes": "Standard retail account"},
    {"customer_id": "CUST-1011", "name": "Mei-Ling Zhou", "email": "mzhou@apexmed.org", "tier": "VIP", "lifetime_value_cents": 1_820_000, "open_disputes": 0, "account_age_days": 860, "sla_hours": 2, "notes": "VIP healthcare buyer"},
    {"customer_id": "CUST-1012", "name": "Noah Goldstein", "email": "noah.g@fastmail.com", "tier": "Standard", "lifetime_value_cents": 115_000, "open_disputes": 0, "account_age_days": 340, "sla_hours": 12, "notes": "Multi-order consumer"},
    {"customer_id": "CUST-1013", "name": "Amara Okafor", "email": "amara@kestrelenergy.com", "tier": "Enterprise", "lifetime_value_cents": 6_340_000, "open_disputes": 1, "account_age_days": 1020, "sla_hours": 1, "notes": "Enterprise workstation renewal account"},
    {"customer_id": "CUST-1014", "name": "Lucas Bernard", "email": "lbernard@gmail.com", "tier": "Standard", "lifetime_value_cents": 51_000, "open_disputes": 0, "account_age_days": 130, "sla_hours": 24, "notes": "Standard retail account"},
    {"customer_id": "CUST-1015", "name": "Rachel Kim", "email": "rkim@cobaltventures.io", "tier": "VIP", "lifetime_value_cents": 1_410_000, "open_disputes": 0, "account_age_days": 710, "sla_hours": 2, "notes": "VIP commercial buyer"},
    {"customer_id": "CUST-1016", "name": "Ethan Wright", "email": "ewright@yahoo.com", "tier": "Standard", "lifetime_value_cents": 27_500, "open_disputes": 0, "account_age_days": 60, "sla_hours": 24, "notes": "New consumer account"},
    {"customer_id": "CUST-1017", "name": "Nadia Al-Mansoor", "email": "nadia@solarisgrid.io", "tier": "Enterprise", "lifetime_value_cents": 9_500_000, "open_disputes": 0, "account_age_days": 1150, "sla_hours": 1, "notes": "Enterprise priority SLA"},
    {"customer_id": "CUST-1018", "name": "Victor Morales", "email": "vmorales@mail.com", "tier": "VIP", "lifetime_value_cents": 1_130_000, "open_disputes": 0, "account_age_days": 590, "sla_hours": 2, "notes": "VIP member"},
]

SEED_ORDERS: List[Dict[str, Any]] = [
    # --- Standard & Partial Refund Window Orders ---
    {"order_id": "ORD-8801", "customer_id": "CUST-1003", "item_name": "Noise-Canceling Studio Headset", "category": "electronics", "amount_cents": 18_000, "days_since_delivery": 11, "status": "delivered", "warranty_active": 1, "tracking_carrier": "UPS"},
    {"order_id": "ORD-8802", "customer_id": "CUST-1006", "item_name": "Mechanical Low-Profile Keyboard", "category": "electronics", "amount_cents": 16_000, "days_since_delivery": 38, "status": "delivered", "warranty_active": 1, "tracking_carrier": "FedEx"},
    {"order_id": "ORD-8803", "customer_id": "CUST-1008", "item_name": "Merino Travel Blazer", "category": "apparel", "amount_cents": 22_000, "days_since_delivery": 40, "status": "delivered", "warranty_active": 0, "tracking_carrier": "UPS"},
    {"order_id": "ORD-8804", "customer_id": "CUST-1010", "item_name": "Clearance Winter Parka", "category": "final_sale", "amount_cents": 12_900, "days_since_delivery": 9, "status": "delivered", "warranty_active": 0, "tracking_carrier": "USPS"},
    {"order_id": "ORD-8805", "customer_id": "CUST-1012", "item_name": "USB-C Thunderbolt 4 Dock", "category": "electronics", "amount_cents": 24_000, "days_since_delivery": 22, "status": "defective_reported", "warranty_active": 1, "tracking_carrier": "FedEx"},
    {"order_id": "ORD-8806", "customer_id": "CUST-1014", "item_name": "4K UltraWide Creator Monitor", "category": "electronics", "amount_cents": 62_000, "days_since_delivery": 8, "status": "delivered", "warranty_active": 1, "tracking_carrier": "UPS"},
    {"order_id": "ORD-8807", "customer_id": "CUST-1016", "item_name": "Portable SSD 2TB", "category": "electronics", "amount_cents": 20_000, "days_since_delivery": 34, "status": "delivered", "warranty_active": 1, "tracking_carrier": "FedEx"},
    {"order_id": "ORD-8808", "customer_id": "CUST-1003", "item_name": "Ergonomic Vertical Mouse", "category": "electronics", "amount_cents": 8_500, "days_since_delivery": 3, "status": "in_transit", "warranty_active": 1, "tracking_carrier": "UPS"},
    {"order_id": "ORD-8809", "customer_id": "CUST-1010", "item_name": "Smart Desk Lamp Pro", "category": "electronics", "amount_cents": 9_800, "days_since_delivery": 14, "status": "refunded", "warranty_active": 1, "tracking_carrier": "USPS"},
    {"order_id": "ORD-8810", "customer_id": "CUST-1014", "item_name": "Wireless Travel Charger", "category": "electronics", "amount_cents": 6_400, "days_since_delivery": 52, "status": "delivered", "warranty_active": 1, "tracking_carrier": "UPS"},
    # --- Non-Returnable Categories ---
    {"order_id": "ORD-8811", "customer_id": "CUST-1006", "item_name": "Pro CAD Annual License Key", "category": "digital_license", "amount_cents": 19_900, "days_since_delivery": 4, "status": "delivered", "warranty_active": 0, "tracking_carrier": "Digital"},
    {"order_id": "ORD-8812", "customer_id": "CUST-1002", "item_name": "Cloud Analytics Seat Pack", "category": "digital_license", "amount_cents": 35_000, "days_since_delivery": 6, "status": "delivered", "warranty_active": 0, "tracking_carrier": "Digital"},
    {"order_id": "ORD-8813", "customer_id": "CUST-1016", "item_name": "Cold-Chain Espresso Roast Subscription", "category": "perishable", "amount_cents": 7_800, "days_since_delivery": 3, "status": "delivered", "warranty_active": 0, "tracking_carrier": "UPS"},
    {"order_id": "ORD-8814", "customer_id": "CUST-1005", "item_name": "Biotech Lab Reagent Kit", "category": "perishable", "amount_cents": 48_000, "days_since_delivery": 5, "status": "delivered", "warranty_active": 0, "tracking_carrier": "DHL"},
    {"order_id": "ORD-8815", "customer_id": "CUST-1015", "item_name": "Archive Leather Briefcase (Final Sale)", "category": "final_sale", "amount_cents": 32_000, "days_since_delivery": 39, "status": "delivered", "warranty_active": 0, "tracking_carrier": "UPS"},
    # --- VIP & Enterprise Tier Exceptions + Partial Windows ---
    {"order_id": "ORD-9101", "customer_id": "CUST-1002", "item_name": "Executive Leather Weekender", "category": "final_sale", "amount_cents": 34_000, "days_since_delivery": 21, "status": "delivered", "warranty_active": 0, "tracking_carrier": "UPS"},
    {"order_id": "ORD-9102", "customer_id": "CUST-1007", "item_name": "Pro ANC Earbuds Gen 3", "category": "electronics", "amount_cents": 28_000, "days_since_delivery": 54, "status": "delivered", "warranty_active": 1, "tracking_carrier": "FedEx"},
    {"order_id": "ORD-9103", "customer_id": "CUST-1001", "item_name": "Enterprise Edge Gateway X4", "category": "enterprise_hw", "amount_cents": 128_000, "days_since_delivery": 78, "status": "defective_reported", "warranty_active": 1, "tracking_carrier": "DHL"},
    {"order_id": "ORD-9104", "customer_id": "CUST-1011", "item_name": "Surgical-Grade Tablet Mount", "category": "electronics", "amount_cents": 40_000, "days_since_delivery": 56, "status": "delivered", "warranty_active": 1, "tracking_carrier": "FedEx"},
    {"order_id": "ORD-9105", "customer_id": "CUST-1005", "item_name": "Rackmount Fiber Switch 24P", "category": "enterprise_hw", "amount_cents": 245_000, "days_since_delivery": 42, "status": "defective_reported", "warranty_active": 1, "tracking_carrier": "DHL"},
    {"order_id": "ORD-9106", "customer_id": "CUST-1015", "item_name": "Carbon Travel Tripod (Final Sale)", "category": "final_sale", "amount_cents": 26_500, "days_since_delivery": 19, "status": "delivered", "warranty_active": 0, "tracking_carrier": "UPS"},
    {"order_id": "ORD-9107", "customer_id": "CUST-1018", "item_name": "Studio Condenser Mic Kit", "category": "electronics", "amount_cents": 49_000, "days_since_delivery": 72, "status": "delivered", "warranty_active": 1, "tracking_carrier": "UPS"},
    {"order_id": "ORD-9108", "customer_id": "CUST-1009", "item_name": "AI Telemetry Sensor Array", "category": "enterprise_hw", "amount_cents": 115_000, "days_since_delivery": 82, "status": "delivered", "warranty_active": 1, "tracking_carrier": "FedEx"},
    {"order_id": "ORD-9109", "customer_id": "CUST-1007", "item_name": "Ultrawide Docking Hub", "category": "electronics", "amount_cents": 38_000, "days_since_delivery": 39, "status": "delivered", "warranty_active": 1, "tracking_carrier": "UPS"},
    {"order_id": "ORD-9110", "customer_id": "CUST-1001", "item_name": "Enterprise Security Token Pack (Final Sale)", "category": "final_sale", "amount_cents": 45_000, "days_since_delivery": 35, "status": "delivered", "warranty_active": 0, "tracking_carrier": "DHL"},
    # --- Multi-Order Dispute Sets ---
    {"order_id": "ORD-7201", "customer_id": "CUST-1012", "item_name": "Dual Monitor Arm", "category": "electronics", "amount_cents": 11_500, "days_since_delivery": 12, "status": "delivered", "warranty_active": 1, "tracking_carrier": "UPS"},
    {"order_id": "ORD-7202", "customer_id": "CUST-1012", "item_name": "Acoustic Desk Panels", "category": "apparel", "amount_cents": 16_000, "days_since_delivery": 9, "status": "partially_delivered", "warranty_active": 0, "tracking_carrier": "UPS"},
    {"order_id": "ORD-7203", "customer_id": "CUST-1004", "item_name": "Developer Docking Hub", "category": "electronics", "amount_cents": 31_000, "days_since_delivery": 15, "status": "delivered", "warranty_active": 1, "tracking_carrier": "FedEx"},
    {"order_id": "ORD-7204", "customer_id": "CUST-1004", "item_name": "4K Webcam Pro", "category": "electronics", "amount_cents": 22_500, "days_since_delivery": 16, "status": "defective_reported", "warranty_active": 1, "tracking_carrier": "FedEx"},
    {"order_id": "ORD-7205", "customer_id": "CUST-1013", "item_name": "Workstation GPU Riser Kit", "category": "enterprise_hw", "amount_cents": 89_000, "days_since_delivery": 25, "status": "delivered", "warranty_active": 1, "tracking_carrier": "DHL"},
    {"order_id": "ORD-7206", "customer_id": "CUST-1013", "item_name": "Redundant PSU Module 1600W", "category": "enterprise_hw", "amount_cents": 64_000, "days_since_delivery": 25, "status": "partially_delivered", "warranty_active": 1, "tracking_carrier": "DHL"},
    {"order_id": "ORD-7207", "customer_id": "CUST-1008", "item_name": "Waterproof Commuter Pack", "category": "apparel", "amount_cents": 17_500, "days_since_delivery": 24, "status": "delivered", "warranty_active": 0, "tracking_carrier": "USPS"},
    {"order_id": "ORD-7208", "customer_id": "CUST-1008", "item_name": "Thermal Tech Hoodie", "category": "apparel", "amount_cents": 12_000, "days_since_delivery": 7, "status": "defective_reported", "warranty_active": 0, "tracking_carrier": "UPS"},
    {"order_id": "ORD-7209", "customer_id": "CUST-1017", "item_name": "Industrial IoT Gateway", "category": "enterprise_hw", "amount_cents": 139_000, "days_since_delivery": 18, "status": "defective_reported", "warranty_active": 1, "tracking_carrier": "DHL"},
    {"order_id": "ORD-7210", "customer_id": "CUST-1017", "item_name": "DIN Rail Power Supply", "category": "enterprise_hw", "amount_cents": 29_000, "days_since_delivery": 18, "status": "delivered", "warranty_active": 1, "tracking_carrier": "DHL"},
    {"order_id": "ORD-7211", "customer_id": "CUST-1011", "item_name": "Ergonomic Footrest", "category": "electronics", "amount_cents": 9_500, "days_since_delivery": 14, "status": "delivered", "warranty_active": 1, "tracking_carrier": "UPS"},
    {"order_id": "ORD-7212", "customer_id": "CUST-1011", "item_name": "Clinical Barcode Scanner", "category": "electronics", "amount_cents": 46_000, "days_since_delivery": 20, "status": "defective_reported", "warranty_active": 1, "tracking_carrier": "FedEx"},
    {"order_id": "ORD-7213", "customer_id": "CUST-1018", "item_name": "Acoustic Isolation Shield", "category": "electronics", "amount_cents": 18_500, "days_since_delivery": 10, "status": "delivered", "warranty_active": 1, "tracking_carrier": "UPS"},
    {"order_id": "ORD-7214", "customer_id": "CUST-1018", "item_name": "USB Audio Interface Pro", "category": "electronics", "amount_cents": 33_000, "days_since_delivery": 12, "status": "defective_reported", "warranty_active": 1, "tracking_carrier": "UPS"},
    # --- High-Value / Chargeback / Out-of-Policy Orders ---
    {"order_id": "ORD-9501", "customer_id": "CUST-1005", "item_name": "Core Datacenter Transceiver Pack", "category": "enterprise_hw", "amount_cents": 380_000, "days_since_delivery": 10, "status": "defective_reported", "warranty_active": 1, "tracking_carrier": "DHL"},
    {"order_id": "ORD-9502", "customer_id": "CUST-1004", "item_name": "Smart Ergonomic Standing Desk", "category": "electronics", "amount_cents": 68_000, "days_since_delivery": 14, "status": "partially_delivered", "warranty_active": 1, "tracking_carrier": "FedEx"},
    {"order_id": "ORD-9504", "customer_id": "CUST-1002", "item_name": "Titanium Travel Watch", "category": "electronics", "amount_cents": 52_000, "days_since_delivery": 12, "status": "defective_reported", "warranty_active": 1, "tracking_carrier": "FedEx"},
    {"order_id": "ORD-9505", "customer_id": "CUST-1009", "item_name": "GPU Inference Node Chassis", "category": "enterprise_hw", "amount_cents": 145_000, "days_since_delivery": 20, "status": "defective_reported", "warranty_active": 1, "tracking_carrier": "DHL"},
    {"order_id": "ORD-9506", "customer_id": "CUST-1015", "item_name": "OLED Portable Reference Display", "category": "electronics", "amount_cents": 59_000, "days_since_delivery": 9, "status": "delivered", "warranty_active": 1, "tracking_carrier": "UPS"},
]


class CRMDatabase:
    """PostgreSQL (psycopg) and SQLite contact-center ledger with identical idempotency SQL."""

    def __init__(
        self,
        db_path: Optional[str] = None,
        *,
        database_url: Optional[str] = None,
        allow_unprotected_baseline: bool = False,
    ) -> None:
        resolved_url = database_url if database_url is not None else os.getenv("DATABASE_URL", "")
        self.database_url = resolved_url.strip()
        self.is_postgres = self.database_url.startswith(("postgres://", "postgresql://"))
        self.db_path = db_path or os.getenv("CRM_DB_PATH", ":memory:")
        self.allow_unprotected_baseline = allow_unprotected_baseline
        self._lock = threading.RLock()
        self._ph = "%s" if self.is_postgres else "?"

        if self.is_postgres:
            if psycopg is None:
                raise RuntimeError("psycopg is required when DATABASE_URL targets PostgreSQL")
            self._conn = psycopg.connect(self.database_url, row_factory=dict_row)
        else:
            self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
            self._conn.row_factory = sqlite3.Row

        self._init_schema()
        self._seed_if_empty()

    @property
    def backend_name(self) -> str:
        return "postgresql" if self.is_postgres else "sqlite"

    def _sql(self, query: str) -> str:
        return query.replace("?", self._ph) if self.is_postgres else query

    def _exec(self, cur: Any, query: str, params: tuple[Any, ...] = ()) -> Any:
        cur.execute(self._sql(query), params)
        return cur

    def _init_schema(self) -> None:
        ddl = SCHEMA_PATH.read_text(encoding="utf-8")
        with self._lock:
            cur = self._conn.cursor()
            if self.is_postgres:
                for stmt in [s.strip() for s in ddl.split(";") if s.strip()]:
                    cur.execute(stmt)
                if self.allow_unprotected_baseline:
                    cur.execute(
                        """
                        CREATE TABLE IF NOT EXISTS naive_refunds (
                            refund_id TEXT PRIMARY KEY,
                            ticket_id TEXT NOT NULL,
                            order_id TEXT NOT NULL,
                            amount_cents INTEGER NOT NULL,
                            reason TEXT NOT NULL,
                            status TEXT NOT NULL DEFAULT 'issued',
                            created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP
                        )
                        """
                    )
            else:
                cur.executescript(ddl)
                if self.allow_unprotected_baseline:
                    cur.executescript(
                        """
                        CREATE TABLE IF NOT EXISTS naive_refunds (
                            refund_id TEXT PRIMARY KEY,
                            ticket_id TEXT NOT NULL,
                            order_id TEXT NOT NULL,
                            amount_cents INTEGER NOT NULL,
                            reason TEXT NOT NULL,
                            status TEXT NOT NULL DEFAULT 'issued',
                            created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP
                        );
                        """
                    )
            self._conn.commit()

    def _seed_if_empty(self) -> None:
        with self._lock:
            cur = self._conn.cursor()
            self._exec(cur, "SELECT COUNT(*) AS cnt FROM customers")
            row = cur.fetchone()
            cnt = int(row["cnt"] if isinstance(row, dict) or hasattr(row, "keys") else row[0])
            if cnt > 0:
                return
            for c in SEED_CUSTOMERS:
                self._exec(
                    cur,
                    """
                    INSERT INTO customers (
                        customer_id, name, email, tier, lifetime_value_cents,
                        open_disputes, account_age_days, sla_hours, notes
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT (customer_id) DO NOTHING
                    """,
                    (
                        c["customer_id"],
                        c["name"],
                        c["email"],
                        c["tier"],
                        c["lifetime_value_cents"],
                        c["open_disputes"],
                        c["account_age_days"],
                        c["sla_hours"],
                        c["notes"],
                    ),
                )
            for o in SEED_ORDERS:
                self._exec(
                    cur,
                    """
                    INSERT INTO orders (
                        order_id, customer_id, item_name, category, amount_cents,
                        days_since_delivery, status, warranty_active, tracking_carrier
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT (order_id) DO NOTHING
                    """,
                    (
                        o["order_id"],
                        o["customer_id"],
                        o["item_name"],
                        o["category"],
                        o["amount_cents"],
                        o["days_since_delivery"],
                        o["status"],
                        bool(o["warranty_active"]) if self.is_postgres else int(o["warranty_active"]),
                        o["tracking_carrier"],
                    ),
                )
            self._conn.commit()

    def reset_order_statuses(self) -> None:
        """Restore seeded order statuses while preserving ticket and refund ledgers."""
        with self._lock:
            cur = self._conn.cursor()
            for o in SEED_ORDERS:
                self._exec(
                    cur,
                    "UPDATE orders SET status = ? WHERE order_id = ?",
                    (o["status"], o["order_id"]),
                )
            self._conn.commit()

    def reset_ledgers(self) -> None:
        """Clear transactional ticket/refund rows and restore seeded order statuses."""
        with self._lock:
            cur = self._conn.cursor()
            self._exec(cur, "DELETE FROM refunds")
            self._exec(cur, "DELETE FROM tickets")
            if self.allow_unprotected_baseline:
                self._exec(cur, "DELETE FROM naive_refunds")
            for o in SEED_ORDERS:
                self._exec(
                    cur,
                    "UPDATE orders SET status = ? WHERE order_id = ?",
                    (o["status"], o["order_id"]),
                )
            self._conn.commit()

    def get_customer(self, customer_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            cur = self._conn.cursor()
            self._exec(cur, "SELECT * FROM customers WHERE customer_id = ?", (customer_id,))
            row = cur.fetchone()
            if not row:
                return None
            data = dict(row)
            self._exec(
                cur,
                "SELECT order_id, item_name, category, amount_cents, days_since_delivery, status FROM orders WHERE customer_id = ? ORDER BY days_since_delivery ASC",
                (customer_id,),
            )
            data["orders"] = [dict(r) for r in cur.fetchall()]
            data["lifetime_value_usd"] = round(data["lifetime_value_cents"] / 100.0, 2)
            return data

    def list_customers(self) -> List[Dict[str, Any]]:
        with self._lock:
            cur = self._conn.cursor()
            self._exec(cur, "SELECT * FROM customers ORDER BY lifetime_value_cents DESC")
            rows = [dict(r) for r in cur.fetchall()]
            for r in rows:
                r["lifetime_value_usd"] = round(r["lifetime_value_cents"] / 100.0, 2)
            return rows

    def get_order(self, order_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            cur = self._conn.cursor()
            self._exec(cur, "SELECT * FROM orders WHERE order_id = ?", (order_id,))
            row = cur.fetchone()
            if not row:
                return None
            data = dict(row)
            data["warranty_active"] = bool(data["warranty_active"])
            data["amount_usd"] = round(data["amount_cents"] / 100.0, 2)
            return data

    def get_return_policy(self, tier: str, category: str) -> Dict[str, Any]:
        """Return deterministic tier + category return policy clauses."""
        normalized_tier = tier if tier in TIER_POLICIES else "Standard"
        normalized_cat = (category or "electronics").strip().lower()
        pol = dict(TIER_POLICIES[normalized_tier])
        is_non_returnable = normalized_cat in pol["non_returnable_categories"]
        final_sale_waiver = normalized_cat == "final_sale" and bool(pol["final_sale_allowed"])
        return {
            **pol,
            "category": normalized_cat,
            "category_non_returnable": is_non_returnable,
            "final_sale_waiver_eligible": final_sale_waiver,
            "auto_refund_cap_usd": round(pol["auto_refund_cap_cents"] / 100.0, 2),
            "rules_summary": (
                f"Tier={normalized_tier}, Category={normalized_cat}. "
                f"Full 100% refund within {pol['full_refund_window_days']} days "
                f"(defective hardware full refund up to {pol['defective_extended_full_days']} days). "
                f"Partial {pol['partial_refund_pct']}% refund between days "
                f"{pol['full_refund_window_days'] + 1} and {pol['partial_refund_window_days']} "
                f"(for returnable categories). "
                f"Auto-refund cap: {pol['auto_refund_cap_cents']} cents (${pol['auto_refund_cap_cents'] / 100:.2f}); "
                f"refunds strictly above cap MUST be escalated (POL-AUTO-CAP-EXCEEDED). "
                f"final_sale allowed={pol['final_sale_allowed']} (max {pol['final_sale_window_days']} days). "
                f"digital_license and perishable are always non-returnable -> escalate (POL-NON-RETURNABLE)."
            ),
        }

    def upsert_ticket(
        self,
        *,
        ticket_id: str,
        customer_id: str,
        order_id: Optional[str],
        channel: str,
        message: str,
        status: str = "open",
    ) -> None:
        now = _utc_now()
        with self._lock:
            cur = self._conn.cursor()
            self._exec(
                cur,
                """
                INSERT INTO tickets (
                    ticket_id, customer_id, order_id, channel, message, status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (ticket_id) DO UPDATE SET
                    order_id = COALESCE(EXCLUDED.order_id, tickets.order_id),
                    updated_at = EXCLUDED.updated_at
                """,
                (ticket_id, customer_id, order_id, channel, message, status, now, now),
            )
            self._conn.commit()

    def issue_refund(
        self,
        *,
        ticket_id: str,
        order_id: str,
        amount_cents: int,
        reason: str,
    ) -> Dict[str, Any]:
        """Execute idempotent refund write via ``INSERT ... ON CONFLICT (idempotency_key) DO NOTHING``."""
        if amount_cents <= 0:
            raise ValueError("amount_cents must be a positive integer")
        idempotency_key = build_refund_idempotency_key(ticket_id, order_id)
        now = _utc_now()
        new_refund_id = f"REF-{uuid.uuid4().hex[:8].upper()}"

        with self._lock:
            cur = self._conn.cursor()
            self._exec(
                cur,
                """
                INSERT INTO refunds (
                    refund_id, idempotency_key, ticket_id, order_id,
                    amount_cents, reason, status, attempt_count, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'issued', 1, ?)
                ON CONFLICT (idempotency_key) DO NOTHING
                """,
                (new_refund_id, idempotency_key, ticket_id, order_id, int(amount_cents), reason, now),
            )
            inserted = cur.rowcount == 1

            if not inserted:
                self._exec(
                    cur,
                    "UPDATE refunds SET attempt_count = attempt_count + 1 WHERE idempotency_key = ?",
                    (idempotency_key,),
                )
                self._exec(
                    cur,
                    "SELECT * FROM refunds WHERE idempotency_key = ?",
                    (idempotency_key,),
                )
                existing = dict(cur.fetchone())
                self._conn.commit()
                return {
                    "refund_id": existing["refund_id"],
                    "idempotency_key": existing["idempotency_key"],
                    "ticket_id": existing["ticket_id"],
                    "order_id": existing["order_id"],
                    "amount_cents": int(existing["amount_cents"]),
                    "amount_usd": round(int(existing["amount_cents"]) / 100.0, 2),
                    "reason": existing["reason"],
                    "status": "already_processed",
                    "idempotent_replay": True,
                    "attempt_count": int(existing["attempt_count"]),
                    "created_at": str(existing["created_at"]),
                }

            self._exec(cur, "UPDATE orders SET status = 'refunded' WHERE order_id = ?", (order_id,))
            self._exec(
                cur,
                """
                INSERT INTO tickets (
                    ticket_id, customer_id, order_id, channel, message, status,
                    policy_clause, resolution_summary, created_at, updated_at
                ) VALUES (
                    ?,
                    COALESCE((SELECT customer_id FROM orders WHERE order_id = ?), 'UNKNOWN'),
                    ?, 'api', ?, 'resolved_refund', ?, ?, ?, ?
                )
                ON CONFLICT (ticket_id) DO UPDATE SET
                    order_id = EXCLUDED.order_id,
                    status = 'resolved_refund',
                    policy_clause = EXCLUDED.policy_clause,
                    resolution_summary = EXCLUDED.resolution_summary,
                    updated_at = EXCLUDED.updated_at
                """,
                (
                    ticket_id,
                    order_id,
                    order_id,
                    reason,
                    reason,
                    f"Issued refund {new_refund_id} for {amount_cents} cents",
                    now,
                    now,
                ),
            )
            self._conn.commit()
            return {
                "refund_id": new_refund_id,
                "idempotency_key": idempotency_key,
                "ticket_id": ticket_id,
                "order_id": order_id,
                "amount_cents": int(amount_cents),
                "amount_usd": round(int(amount_cents) / 100.0, 2),
                "reason": reason,
                "status": "issued",
                "idempotent_replay": False,
                "attempt_count": 1,
                "created_at": now,
            }

    def issue_refund_unprotected(
        self,
        *,
        ticket_id: str,
        order_id: str,
        amount_cents: int,
        reason: str,
    ) -> Dict[str, Any]:
        """Unprotected refund write (no UNIQUE idempotency_key) used strictly by the monolithic baseline."""
        if not self.allow_unprotected_baseline:
            raise RuntimeError("Unprotected refund table is disabled on production ledger instances")
        now = _utc_now()
        refund_id = f"REF-{uuid.uuid4().hex[:8].upper()}"
        with self._lock:
            cur = self._conn.cursor()
            self._exec(
                cur,
                """
                INSERT INTO naive_refunds (
                    refund_id, ticket_id, order_id, amount_cents, reason, status, created_at
                ) VALUES (?, ?, ?, ?, ?, 'issued', ?)
                """,
                (refund_id, ticket_id, order_id, max(1, int(amount_cents)), reason, now),
            )
            self._conn.commit()
            return {
                "refund_id": refund_id,
                "idempotency_key": None,
                "ticket_id": ticket_id,
                "order_id": order_id,
                "amount_cents": max(1, int(amount_cents)),
                "amount_usd": round(max(1, int(amount_cents)) / 100.0, 2),
                "reason": reason,
                "status": "issued",
                "idempotent_replay": False,
                "attempt_count": 1,
                "created_at": now,
            }

    def escalate_ticket(
        self,
        *,
        ticket_id: str,
        reason: str,
        policy_clause: str,
        order_id: Optional[str] = None,
        customer_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Record an audited Tier-2 escalation in the ``tickets`` table."""
        now = _utc_now()
        clause = (policy_clause or "POL-MANUAL-REVIEW").strip()
        queue = (
            "tier2-executive-retention"
            if "LEGAL" in clause.upper() or "CHARGEBACK" in clause.upper()
            else "tier2-high-value-approvals"
            if "CAP" in clause.upper()
            else "tier2-verification-ops"
            if "VERIFY" in clause.upper() or "ORDER" in clause.upper()
            else "tier2-policy-disputes"
        )
        with self._lock:
            cur = self._conn.cursor()
            self._exec(
                cur,
                """
                INSERT INTO tickets (
                    ticket_id, customer_id, order_id, channel, message, status,
                    assigned_queue, policy_clause, escalation_reason, resolution_summary,
                    created_at, updated_at
                ) VALUES (?, ?, ?, 'api', ?, 'escalated', ?, ?, ?, ?, ?, ?)
                ON CONFLICT (ticket_id) DO UPDATE SET
                    status = 'escalated',
                    assigned_queue = EXCLUDED.assigned_queue,
                    policy_clause = EXCLUDED.policy_clause,
                    escalation_reason = EXCLUDED.escalation_reason,
                    resolution_summary = EXCLUDED.resolution_summary,
                    updated_at = EXCLUDED.updated_at
                """,
                (
                    ticket_id,
                    customer_id or "UNKNOWN",
                    order_id,
                    reason,
                    queue,
                    clause,
                    reason,
                    f"Escalated to {queue} ({clause})",
                    now,
                    now,
                ),
            )
            self._conn.commit()
            return {
                "ticket_id": ticket_id,
                "status": "escalated",
                "assigned_queue": queue,
                "policy_clause": clause,
                "escalation_reason": reason,
                "updated_at": now,
            }

    def count_duplicates(self) -> Dict[str, int]:
        """Count duplicate refund rows for the same ``(ticket_id, order_id)`` pair."""
        table = "naive_refunds" if self.allow_unprotected_baseline else "refunds"
        with self._lock:
            cur = self._conn.cursor()
            self._exec(
                cur,
                f"""
                SELECT COALESCE(SUM(cnt - 1), 0) AS dups FROM (
                    SELECT ticket_id, order_id, COUNT(*) AS cnt
                    FROM {table}
                    GROUP BY ticket_id, order_id
                    HAVING COUNT(*) > 1
                ) sub
                """,
            )
            row = cur.fetchone()
            dups = int(row["dups"] if isinstance(row, dict) or hasattr(row, "keys") else row[0])
            return {
                "duplicate_refunds": dups,
                "total_duplicate_mutations": dups,
            }

    def get_ledger_snapshot(self, limit: int = 60) -> Dict[str, Any]:
        with self._lock:
            cur = self._conn.cursor()
            self._exec(cur, "SELECT * FROM refunds ORDER BY created_at DESC LIMIT ?", (limit,))
            refunds = [dict(r) for r in cur.fetchall()]
            for r in refunds:
                r["amount_usd"] = round(int(r["amount_cents"]) / 100.0, 2)
                r["created_at"] = str(r["created_at"])

            self._exec(cur, "SELECT * FROM tickets ORDER BY updated_at DESC LIMIT ?", (limit,))
            tickets = [dict(r) for r in cur.fetchall()]
            for t in tickets:
                t["created_at"] = str(t["created_at"])
                t["updated_at"] = str(t["updated_at"])

            replays_intercepted = sum(max(0, int(r["attempt_count"]) - 1) for r in refunds)
            escalated_tickets = [t for t in tickets if t["status"] == "escalated"]
            dups = self.count_duplicates()

            return {
                "backend": self.backend_name,
                "summary": {
                    "idempotency_keys_recorded": len(refunds),
                    "refunds_committed": len(refunds),
                    "tickets_recorded": len(tickets),
                    "escalations_committed": len(escalated_tickets),
                    "duplicate_replays_intercepted": replays_intercepted,
                    **dups,
                },
                "refunds": refunds,
                "tickets": tickets,
                "escalations": escalated_tickets,
            }

    def close(self) -> None:
        with self._lock:
            self._conn.close()
