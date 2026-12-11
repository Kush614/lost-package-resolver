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
from pydantic import BaseModel  # noqa: E402

from app import activities, agents, fakes, graph, tracing  # noqa: E402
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


@app.get("/cases/{case_id}/proof")
def get_proof(case_id: str, order_id: str = "order-77"):
    p = graph.proof(case_id)
    ext = fakes.snapshot()
    p["payment_provider_refunds"] = [r for k, r in ext["refunds"].items() if k.startswith(case_id)]
    p["notifications_sent"] = [n for k, n in ext["notifications"].items() if k.startswith(case_id)]
    p["claim_api_calls"] = {k: v for k, v in ext["claim_calls"].items() if k.startswith(case_id)}
    p["stock"] = ext["stock"]
    return p


@app.post("/crash/kill")
async def crash_kill():
    print(">>> /crash/kill: killing worker", flush=True)
    os._exit(1)


if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("APP_PORT", "8001")))
