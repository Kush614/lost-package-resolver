"""Seed the Relate graph and the fake external systems. Run with the worker STOPPED
(only one process may write the .rl file):

    uv run python seed.py
"""
import shutil

from app import fakes
from app.graph import DB_PATH, DATA_DIR, q, close

CUSTOMERS = [
    {"id": "cu-1", "name": "Ava Chen"},       # good history: never filed a case
    {"id": "cu-2", "name": "Ben Ortiz"},
    {"id": "cu-3", "name": "Cleo Park"},      # three past cases
]
CARRIERS = [{"name": "ParcelPigeon"}, {"name": "SwiftShip"}]
# ParcelPigeon has a bad loss record (3 of 5 lost); SwiftShip has 0 of 3.
ORDERS = [
    # the demo orders (no past case on them yet)
    {"id": "order-77", "item": "Ceramic pour-over kettle", "cid": "cu-1", "value": 89.0, "sku": "OUT-1", "shp": "shp-77",
     "status": "in_transit", "last_scan": "2026-12-01 Oakland hub", "days": 10, "carrier": "ParcelPigeon"},
    {"id": "order-78", "item": "Merino wool beanie", "cid": "cu-2", "value": 42.5, "sku": "WIDGET-2", "shp": "shp-78",
     "status": "in_transit", "last_scan": "2026-12-03 Fremont hub", "days": 8, "carrier": "ParcelPigeon"},
    {"id": "order-79", "item": "Paperback: The Pragmatic Programmer", "cid": "cu-2", "value": 19.0, "sku": "WIDGET-2", "shp": "shp-79",
     "status": "in_transit", "last_scan": "2026-12-09 SF depot", "days": 2, "carrier": "SwiftShip"},
    # history
    {"id": "order-60", "item": "Mechanical keyboard", "cid": "cu-3", "value": 120.0, "sku": "WIDGET-2", "shp": "shp-60",
     "status": "lost", "last_scan": "2026-10-02", "days": 70, "carrier": "ParcelPigeon"},
    {"id": "order-61", "item": "Noise-cancelling earbuds", "cid": "cu-3", "value": 75.0, "sku": "WIDGET-2", "shp": "shp-61",
     "status": "lost", "last_scan": "2026-10-20", "days": 52, "carrier": "ParcelPigeon"},
    {"id": "order-62", "item": "Desk lamp", "cid": "cu-3", "value": 60.0, "sku": "OUT-1", "shp": "shp-62",
     "status": "delivered", "last_scan": "2026-11-05", "days": 36, "carrier": "SwiftShip"},
    {"id": "order-63", "item": "Phone case", "cid": "cu-2", "value": 33.0, "sku": "WIDGET-2", "shp": "shp-63",
     "status": "lost", "last_scan": "2026-11-11", "days": 30, "carrier": "ParcelPigeon"},
    {"id": "order-64", "item": "Coffee beans 1kg", "cid": "cu-1", "value": 15.0, "sku": "WIDGET-2", "shp": "shp-64",
     "status": "delivered", "last_scan": "2026-11-20", "days": 21, "carrier": "SwiftShip"},
]
PAST_CASES = [
    {"id": "case-900", "oid": "order-60", "outcome": "refunded"},
    {"id": "case-901", "oid": "order-61", "outcome": "refunded"},
    {"id": "case-902", "oid": "order-62", "outcome": "found"},
]
# OUT-1 shows 1 unit in the warehouse count but the bin is empty (see fakes.ship).
STOCK = {"WIDGET-2": 25, "OUT-1": 1}


def main():
    close()
    p = DATA_DIR / "support.rl"
    if p.is_dir():
        shutil.rmtree(p)
    elif p.exists():
        p.unlink()
    for extra in DATA_DIR.glob("support.rl*"):
        shutil.rmtree(extra) if extra.is_dir() else extra.unlink()
    (DATA_DIR / "kill_plan.json").unlink(missing_ok=True)

    q("UNWIND $rows AS r MERGE (c:Customer {id:r.id}) SET c.name=r.name", {"rows": CUSTOMERS})
    q("UNWIND $rows AS r MERGE (c:Carrier {name:r.name})", {"rows": CARRIERS})
    q(
        "UNWIND $rows AS r "
        "MATCH (cu:Customer {id:r.cid}), (ca:Carrier {name:r.carrier}) "
        "MERGE (o:Order {id:r.id}) SET o.value=r.value, o.sku=r.sku, o.item=r.item "
        "MERGE (s:Shipment {id:r.shp}) SET s.status=r.status, s.last_scan=r.last_scan, "
        "s.days_since_scan=r.days "
        "MERGE (cu)-[:PLACED]->(o) MERGE (o)-[:SHIPPED_AS]->(s) MERGE (s)-[:CARRIED_BY]->(ca)",
        {"rows": ORDERS},
    )
    q(
        "UNWIND $rows AS r MATCH (o:Order {id:r.oid}) "
        "MERGE (k:Case {id:r.id}) SET k.status='closed', k.outcome=r.outcome "
        "MERGE (k)-[:ABOUT]->(o)",
        {"rows": PAST_CASES},
    )
    fakes.reset(STOCK)
    counts = q("MATCH (n) RETURN labels(n)[0] AS label, count(n) AS n")
    print("seeded:", {r["label"]: r["n"] for r in counts}, "| stock:", STOCK, "| db:", DB_PATH)
    close()


if __name__ == "__main__":
    main()
