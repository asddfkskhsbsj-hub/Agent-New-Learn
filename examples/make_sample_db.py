"""Generate examples/shop.db: a small, deterministic e-commerce dataset for the SQL tool.

python examples/make_sample_db.py
"""

from __future__ import annotations

import random
import sqlite3
from datetime import date, timedelta
from pathlib import Path

OUT = Path(__file__).with_name("shop.db")

CATEGORIES = {
    "Electronics": [
        ("Wireless Earbuds", 59.0),
        ("USB-C Hub", 39.0),
        ("Mechanical Keyboard", 119.0),
        ("4K Monitor", 329.0),
        ("Webcam HD", 69.0),
        ("Portable SSD 1TB", 109.0),
    ],
    "Home": [
        ("Pour-Over Kettle", 45.0),
        ("Cast Iron Skillet", 35.0),
        ("Linen Throw", 79.0),
        ("Desk Lamp", 49.0),
        ("Air Purifier", 189.0),
    ],
    "Outdoors": [
        ("Trail Backpack 30L", 99.0),
        ("Insulated Bottle", 29.0),
        ("Camping Stove", 64.0),
        ("Trekking Poles", 74.0),
        ("Rain Shell", 149.0),
    ],
    "Books": [
        ("Designing Data-Intensive Applications", 42.0),
        ("The Pragmatic Programmer", 38.0),
        ("Deep Work", 18.0),
        ("Refactoring", 47.0),
    ],
    "Fitness": [
        ("Yoga Mat", 32.0),
        ("Adjustable Dumbbells", 249.0),
        ("Jump Rope", 15.0),
        ("Foam Roller", 27.0),
    ],
}
COUNTRIES = ["US", "US", "US", "CA", "GB", "DE", "FR", "JP", "AU", "BR"]
FIRST = [
    "Ava",
    "Liam",
    "Mia",
    "Noah",
    "Zoe",
    "Ethan",
    "Isla",
    "Lucas",
    "Maya",
    "Leo",
    "Nora",
    "Omar",
    "Ivy",
    "Kai",
]
LAST = ["Chen", "Garcia", "Smith", "Muller", "Rossi", "Tanaka", "Silva", "Brown", "Dubois", "Kim", "Patel"]


def build(path: Path = OUT, seed: int = 7) -> Path:
    rnd = random.Random(seed)
    path.unlink(missing_ok=True)
    db = sqlite3.connect(path)
    db.executescript(
        """
        CREATE TABLE customers (
            id INTEGER PRIMARY KEY, name TEXT NOT NULL, email TEXT NOT NULL UNIQUE,
            country TEXT NOT NULL, signup_date TEXT NOT NULL
        );
        CREATE TABLE products (
            id INTEGER PRIMARY KEY, name TEXT NOT NULL, category TEXT NOT NULL,
            price REAL NOT NULL, active INTEGER NOT NULL DEFAULT 1
        );
        CREATE TABLE orders (
            id INTEGER PRIMARY KEY, customer_id INTEGER NOT NULL REFERENCES customers(id),
            order_date TEXT NOT NULL, status TEXT NOT NULL CHECK (status IN ('paid','shipped','refunded','cancelled'))
        );
        CREATE TABLE order_items (
            order_id INTEGER NOT NULL REFERENCES orders(id), product_id INTEGER NOT NULL REFERENCES products(id),
            quantity INTEGER NOT NULL, unit_price REAL NOT NULL, PRIMARY KEY (order_id, product_id)
        );
        CREATE INDEX orders_customer ON orders(customer_id);
        CREATE INDEX orders_date ON orders(order_date);
        """
    )
    pid = 0
    products = []
    for cat, items in CATEGORIES.items():
        for name, price in items:
            pid += 1
            products.append((pid, name, cat, price, 0 if rnd.random() < 0.05 else 1))
    db.executemany("INSERT INTO products VALUES (?,?,?,?,?)", products)

    start = date(2025, 1, 1)
    customers = []
    for cid in range(1, 241):
        name = f"{rnd.choice(FIRST)} {rnd.choice(LAST)}"
        email = f"{name.lower().replace(' ', '.')}{cid}@example.com"
        customers.append(
            (cid, name, email, rnd.choice(COUNTRIES), str(start + timedelta(days=rnd.randint(0, 420))))
        )
    db.executemany("INSERT INTO customers VALUES (?,?,?,?,?)", customers)

    oid = 0
    for cid, _, _, _, signup in customers:
        for _ in range(rnd.choice([0, 1, 1, 2, 3, 4, 6, 9])):
            oid += 1
            d = date.fromisoformat(signup) + timedelta(days=rnd.randint(0, 300))
            if d > date(2026, 10, 31):
                d = date(2026, 10, 31) - timedelta(days=rnd.randint(0, 30))
            status = rnd.choices(["paid", "shipped", "refunded", "cancelled"], [25, 60, 8, 7])[0]
            db.execute("INSERT INTO orders VALUES (?,?,?,?)", (oid, cid, str(d), status))
            for p in rnd.sample(products, rnd.randint(1, 4)):
                price = round(p[3] * rnd.choice([1, 1, 1, 0.9, 0.85]), 2)
                db.execute("INSERT INTO order_items VALUES (?,?,?,?)", (oid, p[0], rnd.randint(1, 3), price))
    db.commit()
    db.close()
    return path


if __name__ == "__main__":
    p = build()
    print(f"wrote {p} ({p.stat().st_size // 1024} KB)")
