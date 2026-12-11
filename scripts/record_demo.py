"""Run the demo scenarios for real and record what the UI sees, frame by frame, so the
demo can be replayed exactly (including the worker-down gaps) without depending on the
network, the LLM or Catalyst warm-up on stage.

Needs the worker running under an auto-restart loop (scripts/worker_loop.sh), because the
double-kill scenario kills it twice.

    uv run python scripts/record_demo.py
Writes app/static/demo/<scenario>.json and app/static/demo/index.json.
"""
import base64
import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

API = "http://localhost:8001"
OUT = Path(__file__).resolve().parent.parent / "app" / "static" / "demo"
SAMPLE = Path(__file__).resolve().parent.parent / "app" / "static" / "sample-label.png"


def call(path, body=None, timeout=60):
    req = urllib.request.Request(API + path, method="POST" if body is not None else "GET",
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"content-type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read() or b"null")


def up():
    try:
        call("/", timeout=2)
        return True
    except Exception:
        return False


def wait_up(limit=180):
    t0 = time.time()
    while time.time() - t0 < limit:
        if up():
            return True
        time.sleep(2)
    return False


def start(body):
    for _ in range(6):
        try:
            return call("/cases/run", body)
        except Exception as e:
            print("  start retry:", e)
            time.sleep(10)
    raise SystemExit("could not start " + body["id"])


def record(name, title, body, limit=300, scan_after=None):
    print(f"== {name}: {title}")
    wait_up()
    t0 = time.time()
    start(body)
    frames, scanned = [], False
    while time.time() - t0 < limit:
        t = round(time.time() - t0, 1)
        f = {"t": t, "up": up()}
        if f["up"]:
            try:
                f["st"] = call(f"/cases/{body['id']}", timeout=5)
                f["p"] = call(f"/cases/{body['id']}/proof", timeout=5)
            except Exception:
                f["up"] = False
        frames.append(f)
        if scan_after and not scanned and t >= scan_after and f["up"]:
            call(f"/cases/{body['id']}/scan", {"status": "delivered", "location": "front porch"})
            scanned = True
        if f.get("st") and f["st"]["status"] in ("COMPLETED", "FAILED", "TERMINATED"):
            break
        time.sleep(1)
    last = frames[-1]
    print(f"   {last.get('st', {}).get('status')} in {last['t']}s, {len(frames)} frames, "
          f"down frames: {sum(not f['up'] for f in frames)}")
    rec = {"name": name, "title": title, "case": body["id"], "recorded_at": time.strftime("%Y-%m-%d %H:%M:%S %Z"),
           "input": body, "frames": frames}
    (OUT / f"{name}.json").write_text(json.dumps(rec))
    return {"name": name, "title": title, "case": body["id"], "seconds": last["t"],
            "outcome": (last.get("st") or {}).get("output", {}) and last["st"]["output"].get("outcome")}


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%H%M")
    wait_up()
    index = []

    # 1. Label photo: read by GPT-4o vision, then added as an order from real EasyPost tracking.
    img = "data:image/png;base64," + base64.b64encode(SAMPLE.read_bytes()).decode()
    photo = call("/orders/from-image", {"image": img}, timeout=120)
    x = photo["extracted"]
    added = call("/orders", {"tracking_code": x["tracking_code"], "carrier": x.get("carrier") or "auto",
                             "item": x.get("item") or "Package", "value": float(x.get("value") or 59),
                             "customer_name": (x.get("customer_name") or "Jordan Lee").title()})
    (OUT / "photo.json").write_text(json.dumps({"extracted": x, "tokens": photo["tokens"], "order": added["order"],
                                                "tracking": added["tracking"]}))
    print("== photo:", x["tracking_code"], x.get("carrier"), "->", added["order"]["order_id"], added["tracking"]["status"])
    ez6_order = added["order"]["order_id"]
    ez4 = call("/orders", {"tracking_code": "EZ4000000004", "carrier": "USPS", "item": "Running shoes",
                           "value": 120, "customer_name": "Priya Shah"})

    index.append(record("double-kill-refund", "Killed twice: during the scan wait and mid-refund. Replacement out of stock → saga → exactly-once refund",
                        {"id": f"case-rec-{stamp}a", "order_id": "order-77", "scan_wait_seconds": 30,
                         "kill_after_seconds": 6, "kill_during_refund_seconds": 3}))
    index.append(record("easypost-failure", "Real EasyPost tracking (USPS · Dead Mail) from a label photo → claim → replacement",
                        {"id": f"case-rec-{stamp}b", "order_id": ez6_order, "scan_wait_seconds": 15}))
    index.append(record("easypost-delivered", "Real EasyPost tracking shows Delivered → agent says not lost → closed, no claim",
                        {"id": f"case-rec-{stamp}c", "order_id": ez4["order"]["order_id"], "scan_wait_seconds": 15}))
    index.append(record("carrier-scan", "Carrier scan event arrives during the durable wait → case closed as found",
                        {"id": f"case-rec-{stamp}d", "order_id": "order-78", "scan_wait_seconds": 60}, scan_after=12))
    (OUT / "index.json").write_text(json.dumps(index, indent=1))
    print(json.dumps(index, indent=1))


if __name__ == "__main__":
    sys.exit(main())
