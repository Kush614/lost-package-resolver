"""Real carrier tracking through EasyPost's Trackers API.

Two keys, picked by tracking number:
  EZ...  sandbox numbers  -> EASYPOST_TEST_KEY  (EZ1000000001 .. EZ7000000007, one per status)
  other  real numbers     -> EASYPOST_PROD_KEY  (USPS, UPS, FedEx, DHL, ...)

EasyPost de-duplicates trackers by tracking code, so creating the same tracker again is
safe and returns the latest state: the call is idempotent, like every other external call here.
"""
import os
from datetime import datetime, timezone

import httpx

API = "https://api.easypost.com/v2/trackers"

# Statuses that mean the carrier has the package moving or done; the rest mean trouble.
OK_STATUSES = {"pre_transit", "in_transit", "out_for_delivery", "delivered", "available_for_pickup"}


def key_for(code: str) -> tuple[str | None, str]:
    if code.upper().startswith("EZ"):
        return os.environ.get("EASYPOST_TEST_KEY") or None, "easypost-test"
    return os.environ.get("EASYPOST_PROD_KEY") or None, "easypost-live"


def available(code: str) -> bool:
    return key_for(code)[0] is not None


def track(code: str, carrier: str | None = None) -> dict:
    key, source = key_for(code)
    if not key:
        raise RuntimeError(f"no EasyPost key for {code} ({source}); set it in .env")
    body = {"tracker": {"tracking_code": code}}
    if carrier and carrier.lower() != "auto":
        body["tracker"]["carrier"] = carrier
    r = httpx.post(API, json=body, auth=(key, ""), timeout=20)
    if r.status_code >= 400:
        raise RuntimeError(f"EasyPost {r.status_code}: {r.text[:300]}")
    return summarize(r.json(), source)


def raw_tracker(code: str, carrier: str | None = None) -> dict:
    """The raw EasyPost Tracker object (same shape a tracker.updated webhook carries in `result`)."""
    key, _ = key_for(code)
    if not key:
        raise RuntimeError(f"no EasyPost key for {code}")
    body = {"tracker": {"tracking_code": code}}
    if carrier and carrier.lower() != "auto":
        body["tracker"]["carrier"] = carrier
    r = httpx.post(API, json=body, auth=(key, ""), timeout=20)
    r.raise_for_status()
    return r.json()


def summarize(t: dict, source: str) -> dict:
    events = []
    for d in t.get("tracking_details") or []:
        loc = d.get("tracking_location") or {}
        where = ", ".join(x for x in (loc.get("city"), loc.get("state"), loc.get("country")) if x)
        events.append({"at": d.get("datetime"), "status": d.get("status"),
                       "message": d.get("message"), "where": where})
    events.sort(key=lambda e: e["at"] or "")
    last = events[-1] if events else None
    days = None
    if last and last["at"]:
        try:
            ts = datetime.fromisoformat(last["at"].replace("Z", "+00:00"))
            days = (datetime.now(timezone.utc) - ts).days
        except ValueError:
            pass
    return {
        "source": source,
        "tracker_id": t.get("id"),
        "tracking_code": t.get("tracking_code"),
        "carrier": t.get("carrier"),
        "status": t.get("status"),
        "status_detail": t.get("status_detail"),
        "est_delivery_date": t.get("est_delivery_date"),
        "public_url": t.get("public_url"),
        "last_scan": f"{last['at']} {last['where']} — {last['message']}" if last else None,
        "days_since_scan": days,
        "events": events[-8:],
    }
