"""Local fakes for the three external systems: carrier (logistics), warehouse, payments,
plus the customer notifier.

They persist to data/external.json, NOT to process memory, because a real carrier or
payment provider keeps its records when our worker dies. That is exactly what makes a
killed-mid-refund retry dangerous, and why every call carries an idempotency key that
the fake echoes back instead of acting twice.
"""
import json
import os
import threading
import time
import uuid

from app.graph import DATA_DIR

_PATH = DATA_DIR / "external.json"
_lock = threading.RLock()


class OutOfStock(Exception):
    pass


class CarrierTimeout(Exception):
    pass


def _load() -> dict:
    if _PATH.exists():
        return json.loads(_PATH.read_text())
    return {"claims": {}, "claim_calls": {}, "stock": {}, "reservations": {},
            "shipments": {}, "refunds": {}, "notifications": {}}


def _save(state: dict):
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = _PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2))
    os.replace(tmp, _PATH)


def reset(stock: dict):
    with _lock:
        s = _load()
        s = {k: {} for k in s}
        s["stock"] = dict(stock)
        _save(s)


def set_stock(sku: str, n: int):
    with _lock:
        s = _load()
        s["stock"].setdefault(sku, n)
        _save(s)


def snapshot() -> dict:
    with _lock:
        return _load()


# ── Carrier (logistics) ──────────────────────────────────────────────────────

def carrier_tracking(shipment: dict) -> dict:
    """Real EasyPost tracking when the order has a tracking number and a key is set;
    otherwise the seeded graph data. Either way the result is saved on the Shipment node."""
    from app import carrier, graph
    code = shipment.get("tracking_code")
    if code and carrier.available(code):
        t = carrier.track(code, shipment.get("carrier"))
        graph.save_tracking(shipment["shipment_id"], t)
        return t
    return {"source": "seed", "shipment_id": shipment["shipment_id"], "carrier": shipment["carrier"],
            "status": shipment["shipment_status"], "last_scan": shipment["last_scan"],
            "days_since_scan": shipment["days_since_scan"]}


def file_claim(key: str, carrier: str, order_id: str) -> dict:
    """First call per key hangs past the client timeout; the retry succeeds."""
    with _lock:
        s = _load()
        if key in s["claims"]:
            return {**s["claims"][key], "echo": True}
        calls = s["claim_calls"].get(key, 0) + 1
        s["claim_calls"][key] = calls
        _save(s)
    if calls == 1:
        time.sleep(3)
        raise CarrierTimeout(f"{carrier} claims API timed out (key={key})")
    with _lock:
        s = _load()
        claim = {"claim_id": f"CLM-{uuid.uuid5(uuid.NAMESPACE_URL, key).hex[:8].upper()}",
                 "carrier": carrier, "order_id": order_id, "status": "filed"}
        s["claims"][key] = claim
        _save(s)
        return claim


# ── Warehouse ────────────────────────────────────────────────────────────────

def stock_level(sku: str) -> int:
    return int(snapshot()["stock"].get(sku, 0))


def reserve(key: str, sku: str) -> dict:
    with _lock:
        s = _load()
        if key in s["reservations"]:
            return {**s["reservations"][key], "echo": True}
        if s["stock"].get(sku, 0) < 1:
            raise OutOfStock(f"{sku}: no stock to reserve")
        s["stock"][sku] -= 1
        res = {"reservation_id": f"RSV-{uuid.uuid5(uuid.NAMESPACE_URL, key).hex[:8].upper()}",
               "sku": sku, "status": "held"}
        s["reservations"][key] = res
        _save(s)
        return res


def release(key: str) -> dict:
    with _lock:
        s = _load()
        res = s["reservations"].get(key)
        if not res or res["status"] == "released":
            return {"released": False, "echo": True}
        res["status"] = "released"
        s["stock"][res["sku"]] = s["stock"].get(res["sku"], 0) + 1
        _save(s)
        return {"released": True, "reservation_id": res["reservation_id"]}


def ship(key: str, sku: str, reservation_id: str) -> dict:
    # OUT-1 shows one unit in the stock count, but the bin is empty when the picker gets
    # there. The reservation succeeds and the shipment fails, which is what forces the saga
    # to compensate.
    if sku == "OUT-1":
        raise OutOfStock(f"{sku}: bin empty at pick time, cannot ship {reservation_id}")
    with _lock:
        s = _load()
        if key in s["shipments"]:
            return {**s["shipments"][key], "echo": True}
        shp = {"shipment_id": f"SHP-{uuid.uuid5(uuid.NAMESPACE_URL, key).hex[:8].upper()}",
               "sku": sku, "status": "created"}
        s["shipments"][key] = shp
        _save(s)
        return shp


def cancel_shipment(key: str) -> dict:
    with _lock:
        s = _load()
        shp = s["shipments"].get(key)
        if not shp or shp["status"] == "cancelled":
            return {"cancelled": False, "echo": True}
        shp["status"] = "cancelled"
        _save(s)
        return {"cancelled": True, "shipment_id": shp["shipment_id"]}


# ── Payments ─────────────────────────────────────────────────────────────────

def refund(key: str, order_id: str, amount: float, on_recorded=None) -> dict:
    """The provider moves the money the moment it accepts the request, then takes
    CRASH_DELAY_SECONDS to confirm. A worker killed in that window has moved money it never
    heard about. The retry, sent with the same key, gets the original refund echoed back."""
    with _lock:
        s = _load()
        if key in s["refunds"]:
            return {**s["refunds"][key], "echo": True}
        rf = {"refund_id": f"RF-{uuid.uuid5(uuid.NAMESPACE_URL, key).hex[:8].upper()}",
              "order_id": order_id, "amount": amount, "status": "settled"}
        s["refunds"][key] = rf
        _save(s)
    if on_recorded:
        on_recorded()
    time.sleep(int(os.environ.get("CRASH_DELAY_SECONDS", "10")))
    return rf


def refunds_for(order_id: str) -> list:
    return [r for r in snapshot()["refunds"].values() if r["order_id"] == order_id]


# ── Customer notifier ────────────────────────────────────────────────────────

def notify(key: str, customer_id: str, message: str) -> dict:
    with _lock:
        s = _load()
        if key in s["notifications"]:
            return {**s["notifications"][key], "echo": True}
        n = {"customer_id": customer_id, "message": message, "sent": True}
        s["notifications"][key] = n
        _save(s)
        print(f">>> NOTIFY {customer_id}: {message}", flush=True)
        return n
