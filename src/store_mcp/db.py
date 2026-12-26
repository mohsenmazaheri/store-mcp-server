"""SQLite data layer. Swap this module to connect a real shop; the tools stay the same."""

import random
import sqlite3
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path

SCHEMA = """
CREATE TABLE products (
  sku TEXT PRIMARY KEY, name TEXT NOT NULL, category TEXT NOT NULL, description TEXT NOT NULL,
  price_cents INTEGER NOT NULL CHECK (price_cents >= 0),
  stock INTEGER NOT NULL CHECK (stock >= 0), reorder_level INTEGER NOT NULL
);
CREATE TABLE orders (
  id TEXT PRIMARY KEY, customer_name TEXT NOT NULL, customer_email TEXT NOT NULL,
  ordered_on TEXT NOT NULL, status TEXT NOT NULL, tracking_code TEXT
);
CREATE TABLE order_items (
  order_id TEXT NOT NULL REFERENCES orders(id), sku TEXT NOT NULL REFERENCES products(sku),
  quantity INTEGER NOT NULL, unit_price_cents INTEGER NOT NULL
);
CREATE TABLE stock_changes (
  id INTEGER PRIMARY KEY, sku TEXT NOT NULL REFERENCES products(sku), delta INTEGER NOT NULL,
  reason TEXT NOT NULL, changed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX orders_date ON orders(ordered_on);
CREATE INDEX items_order ON order_items(order_id);
"""

PRODUCTS = [
    ("BOOT-01", "Alborz Hiking Boot", "footwear", "Waterproof mid boot for rocky trails", 14900, 23, 10),
    ("SHOE-02", "Dasht Trail Shoe", "footwear", "Light breathable shoe for day walks", 8900, 4, 12),
    ("TENT-01", "Sabalan 2P Tent", "tents", "Three-season double-wall tent, 2.4 kg", 24900, 9, 5),
    ("TENT-02", "Dena 4P Tent", "tents", "Family tent with two entrances", 38900, 0, 3),
    ("PACK-01", "Zagros 50L Pack", "packs", "Adjustable multi-day pack, rain cover", 12900, 17, 8),
    ("PACK-02", "Karun 20L Daypack", "packs", "Small pack with laptop sleeve", 5900, 31, 10),
    ("SLEEP-01", "Kavir Sleeping Bag", "sleep", "Synthetic bag, comfort 0 C", 10900, 6, 6),
    ("SLEEP-02", "Lut Sleeping Mat", "sleep", "Self-inflating mat, 5 cm", 6900, 14, 8),
]
CUSTOMERS = ["Sara Demo", "Ali Sample", "Mina Example", "Reza Test", "Nora Placeholder"]


def seed(path: Path, today: date | None = None) -> None:
    """Create a demo store with 90 days of fictional orders. Refuses to overwrite a file."""
    if path.exists():
        raise FileExistsError(path)
    today = today or date.today()
    rng = random.Random(7)  # same data on every machine
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript(SCHEMA)
        db.executemany("INSERT INTO products VALUES (?,?,?,?,?,?,?)", PRODUCTS)
        for n in range(1, 161):
            age = rng.randrange(90)
            status = rng.choices(["delivered", "cancelled"], [94, 6])[0] if age > 6 else (
                "shipped" if age > 1 else "processing"
            )
            name = rng.choice(CUSTOMERS)
            tracking = f"TRK{n:06d}" if status in ("shipped", "delivered") else None
            db.execute(
                "INSERT INTO orders VALUES (?,?,?,?,?,?)",
                (f"ORD-{1000 + n}", name, f"{name.split()[0].lower()}{n}@example.com",
                 (today - timedelta(days=age)).isoformat(), status, tracking),
            )
            for product in rng.sample(PRODUCTS, rng.choice([1, 1, 2, 3])):
                db.execute(
                    "INSERT INTO order_items VALUES (?,?,?,?)",
                    (f"ORD-{1000 + n}", product[0], rng.choice([1, 1, 1, 2]), product[4]),
                )


class Store:
    def __init__(self, path: Path, writable: bool = False):
        if not path.is_file():
            raise FileNotFoundError(path)
        mode = "rw" if writable else "ro"
        self._uri = f"{path.resolve().as_uri()}?mode={mode}"

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self._uri, uri=True, timeout=5)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        return db

    def query(self, sql: str, params: tuple = ()) -> list[dict]:
        with closing(self._connect()) as db:
            return [dict(row) for row in db.execute(sql, params)]

    def change_stock(self, sku: str, delta: int, reason: str, expected: int) -> int | None:
        """Apply and log a change atomically.

        None if the SKU is unknown, stock is not what the caller expected, or it would go < 0.
        """
        with closing(self._connect()) as db, db:
            row = db.execute(
                "UPDATE products SET stock = stock + ? WHERE sku = ? AND stock = ?"
                " AND stock + ? >= 0 RETURNING stock",
                (delta, sku, expected, delta),
            ).fetchone()
            if row is None:
                return None
            db.execute(
                "INSERT INTO stock_changes(sku, delta, reason) VALUES (?,?,?)", (sku, delta, reason)
            )
            return row["stock"]
