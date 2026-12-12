"""FastAPI front door + Dapr workflow runtime (the worker). Run under Diagrid:

    uv run diagrid dev run -f dev.yaml --approve

Workflow runtime and client setup follow catalyst-quickstarts/workflow/python/main.py.
"""
import json
import os
from contextlib import asynccontextmanager
from typing import Optional

from dotenv import load_dotenv

load_dotenv()

import uvicorn  # noqa: E402
from dapr.ext.workflow import DaprWorkflowClient, WorkflowRuntime  # noqa: E402
from fastapi import FastAPI, HTTPException  # noqa: E402
from fastapi.responses import FileResponse  # noqa: E402
from pydantic import BaseModel  # noqa: E402

from app import activities, agents, carrier, fakes, graph, tracing  # noqa: E402
import re  # noqa: E402
import time  # noqa: E402
from pathlib import Path  # noqa: E402
from app.workflow import lost_package_workflow  # noqa: E402

tracing.setup()

runtime = WorkflowRuntime()
runtime.register_workflow(lost_package_workflow)
for act in activities.ALL:
    runtime.register_activity(act)

client: Optional[DaprWorkflowClient] = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    global client
    runtime.start()
    client = DaprWorkflowClient()
    mode = "STUB agents (no OPENAI_API_KEY)" if agents.use_stub() else f"CrewAI agents on {agents.MODEL}"
    print(f">>> worker up: {mode}; graph at {graph.DB_PATH}", flush=True)
    yield
    runtime.shutdown()
    graph.close()


app = FastAPI(lifespan=lifespan, title="Lost Package Resolver")


@app.get("/")
def health():
    return {"ok": True, "agents": "stub" if agents.use_stub() else agents.MODEL}


class RunCase(BaseModel):
    id: str
    order_id: str = "order-77"
    scan_wait_seconds: Optional[int] = None
    # Kill #1: seconds after the carrier claim is filed (i.e. during the scan wait).
    kill_after_seconds: Optional[int] = None
    # Kill #2: seconds after the payment provider records the refund (inside its confirm delay).
    kill_during_refund_seconds: Optional[int] = None


def _state(case_id: str):
    st = client.get_workflow_state(case_id, fetch_payloads=True)
    if st is None:
        return None
    out = st.serialized_output
    return {"id": case_id, "status": st.runtime_status.name,
            "step": st.serialized_custom_status.strip('"') if st.serialized_custom_status else None,
            "output": json.loads(out) if out else None,
            "failure": str(st.failure_details.message) if st.failure_details else None}


@app.post("/cases/run")
def run_case(req: RunCase):
    """Start the workflow under the caller's ID, or attach if that ID already exists."""
    existing = _state(req.id)
    if existing is not None:
        print(f">>> attaching to existing run {req.id} ({existing['status']}); not starting a second one",
              flush=True)
        return {"attached": True, **existing}
    activities.set_kill_plan({"wait": req.kill_after_seconds or 0,
                              "refund": req.kill_during_refund_seconds or 0})
    case = {"id": req.id, "order_id": req.order_id,
            "scan_wait_seconds": req.scan_wait_seconds or int(os.environ.get("SCAN_WAIT_SECONDS", "60"))}
    if graph.order_details(req.order_id) is None:
        raise HTTPException(404, f"unknown order {req.order_id}")
    graph.q("MERGE (k:Case {id:$id}) SET k.started=$now, k.status='opened' "
            "WITH k MATCH (o:Order {id:$oid}) MERGE (k)-[:ABOUT]->(o)",
            {"id": req.id, "oid": req.order_id, "now": time.time()})
    client.schedule_new_workflow(workflow=lost_package_workflow, input=case, instance_id=req.id)
    print(f">>> scheduled run {req.id} for {req.order_id}", flush=True)
    return {"attached": False, "id": req.id, "status": "SCHEDULED", "input": case}


class Scan(BaseModel):
    status: str = "delivered"
    location: str = "front porch"


@app.post("/cases/{case_id}/scan")
def carrier_scan(case_id: str, scan: Scan):
    client.raise_workflow_event(case_id, "carrier_scan", data=scan.model_dump())
    return {"raised": "carrier_scan", "id": case_id, "data": scan.model_dump()}


@app.get("/cases/{case_id}")
def get_case(case_id: str):
    st = _state(case_id)
    if st is None:
        raise HTTPException(404, f"no run {case_id}")
    return st


def _case_order(case_id: str) -> str | None:
    row = graph.q1("MATCH (k:Case {id:$id})-[:ABOUT]->(o:Order) RETURN o.id AS oid", {"id": case_id})
    return row["oid"] if row else None


@app.get("/cases/{case_id}/proof")
def get_proof(case_id: str):
    p = graph.proof(case_id)
    ext = fakes.snapshot()
    p["payment_provider_refunds"] = [r for k, r in ext["refunds"].items() if k.startswith(case_id + ":")]
    p["notifications_sent"] = [n for k, n in ext["notifications"].items() if k.startswith(case_id + ":")]
    p["claim_api_calls"] = {k: v for k, v in ext["claim_calls"].items() if k.startswith(case_id + ":")}
    p["stock"] = ext["stock"]
    oid = _case_order(case_id)
    p["order"] = graph.order_details(oid) if oid else None
    p["tracking"] = graph.shipment_tracking(oid) if oid else None
    return p


@app.post("/cases/{case_id}/scan/refresh")
def refresh_scan(case_id: str):
    """Re-check the REAL carrier (EasyPost) and feed the result to the waiting workflow."""
    oid = _case_order(case_id)
    order = graph.order_details(oid) if oid else None
    if not order or not order.get("tracking_code"):
        raise HTTPException(400, "this case's order has no real tracking number")
    t = carrier.track(order["tracking_code"], order.get("carrier"))
    graph.save_tracking(order["shipment_id"], t)
    client.raise_workflow_event(case_id, "carrier_scan",
                                data={"status": t["status"], "source": t["source"], "last_scan": t["last_scan"]})
    return {"raised": "carrier_scan", "tracking": t}


@app.get("/cases")
def cases():
    return graph.list_cases()


@app.get("/orders")
def orders():
    return graph.list_orders()


class NewOrder(BaseModel):
    tracking_code: str
    carrier: str = "auto"
    item: str = "Package"
    value: float = 50.0
    customer_name: str = "Demo Customer"


@app.post("/orders")
def new_order(o: NewOrder):
    code = re.sub(r"[^A-Za-z0-9]", "", o.tracking_code).upper()
    if not code:
        raise HTTPException(400, "tracking_code required")
    if not carrier.available(code):
        raise HTTPException(400, f"no EasyPost key for this number ({carrier.key_for(code)[1]}); "
                                 "set EASYPOST_TEST_KEY / EASYPOST_PROD_KEY in .env and restart")
    carrier_name = o.carrier if o.carrier.lower() != "auto" else "auto-detect"
    cid = "cu-" + re.sub(r"[^a-z0-9]+", "-", o.customer_name.lower()).strip("-")[:24]
    order = graph.create_order({"oid": f"order-{code[-8:].lower()}", "sid": f"shp-{code[-8:].lower()}",
                                "code": code, "carrier": carrier_name, "value": float(o.value),
                                "sku": "REAL-" + code[-4:], "item": o.item, "cid": cid,
                                "cname": o.customer_name})
    # Check it right away so the UI shows the real carrier status before a case is opened.
    t = carrier.track(code, None if o.carrier.lower() == "auto" else o.carrier)
    graph.save_tracking(order["shipment_id"], t)
    if t.get("carrier") and carrier_name == "auto-detect":
        graph.q("MATCH (s:Shipment {id:$sid})-[r:CARRIED_BY]->() DELETE r "
                "WITH s MERGE (c:Carrier {name:$c}) MERGE (s)-[:CARRIED_BY]->(c)",
                {"sid": order["shipment_id"], "c": t["carrier"]})
    fakes.set_stock(order["sku"], 1)
    return {"order": graph.order_details(order["order_id"]), "tracking": t}


class LabelPhoto(BaseModel):
    image: str  # data URL: data:image/png;base64,...
    value: float | None = None
    create: bool = False


@app.post("/orders/from-image")
def order_from_image(req: LabelPhoto):
    """Read a photo of a shipping label or receipt with a vision model, then add it as an order."""
    if not req.image.startswith("data:image/"):
        raise HTTPException(400, "send the image as a data URL")
    if len(req.image) > 12_000_000:
        raise HTTPException(413, "image too large (max ~8 MB)")
    from openai import OpenAI
    prompt = ("Read this shipping label, packing slip or order receipt. Reply with a JSON object with keys "
              "tracking_code (copied exactly, no spaces), carrier (one of USPS, UPS, FedEx, DHLExpress, OnTrac, "
              "AmazonShipping, or null), item, value (number or null), customer_name, "
              "confidence (high/medium/low). Use null for anything not printed.")
    r = OpenAI().chat.completions.create(
        model=os.environ.get("VISION_MODEL", "gpt-4o"), max_tokens=300,
        messages=[{"role": "user", "content": [{"type": "text", "text": prompt},
                                               {"type": "image_url", "image_url": {"url": req.image, "detail": "high"}}]}])
    msg = r.choices[0].message
    m = re.search(r"\{.*\}", msg.content or "", re.S)
    if not m:
        raise HTTPException(422, f"could not read the label: {msg.refusal or msg.content or 'no answer'}")
    data = json.loads(m.group(0))
    if data.get("tracking_code"):
        data["tracking_code"] = re.sub(r"[^A-Za-z0-9]", "", str(data["tracking_code"])).upper()
    tokens = r.usage.total_tokens if r.usage else 0
    print(f">>> LABEL PHOTO read: {data.get('carrier')} {data.get('tracking_code')} "
          f"({data.get('confidence')}) tokens={tokens}", flush=True)
    out = {"extracted": data, "tokens": tokens}
    if req.create and data.get("tracking_code"):
        try:
            out.update(new_order(NewOrder(
                tracking_code=data["tracking_code"], carrier=data.get("carrier") or "auto",
                item=data.get("item") or "Package", value=float(req.value or data.get("value") or 50.0),
                customer_name=data.get("customer_name") or "Photo Upload")))
        except HTTPException as e:
            out["order_error"] = e.detail
    return out


_UI = Path(__file__).parent / "static" / "index.html"


@app.get("/ui")
def ui():
    return FileResponse(_UI)


class HelpQ(BaseModel):
    question: str
    case: Optional[dict] = None


@app.post("/help/chat")
def help_chat(q: HelpQ):
    from app import help as helper
    return helper.answer(q.question, q.case)


@app.get("/ui/helper.js")
def helper_js():
    return FileResponse(_UI.parent / "helper.js", media_type="application/javascript")


@app.get("/about")
def about():
    return FileResponse(_UI.parent / "about.html")


@app.get("/ui/demo/{name}")
def demo_recording(name: str):
    """Recorded real runs (scripts/record_demo.py) for the UI's replay mode."""
    if not re.fullmatch(r"[a-z0-9-]+\.json", name):
        raise HTTPException(404)
    f = _UI.parent / "demo" / name
    if not f.exists():
        raise HTTPException(404, "no recording; run scripts/record_demo.py")
    return FileResponse(f)


@app.get("/ui/sample-label.png")
def sample_label():
    return FileResponse(_UI.parent / "sample-label.png")


def _run_simple(case_id: str, order_id: str):
    return run_case(RunCase(id=case_id, order_id=order_id, scan_wait_seconds=int(os.environ.get("CHANNEL_SCAN_WAIT", "20"))))


from app import realtime  # noqa: E402

realtime.setup(app, get_state=_state, get_proof=get_proof, run_case=_run_simple,
               raise_event=lambda cid, data: client.raise_workflow_event(cid, "carrier_scan", data=data),
               static_dir=_UI.parent)


@app.post("/crash/kill")
async def crash_kill():
    print(">>> /crash/kill: killing worker", flush=True)
    os._exit(1)


if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("APP_PORT", "8001")), timeout_graceful_shutdown=2)
