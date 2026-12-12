"""Workflow activities. All I/O lives here; the orchestrator only sequences them.

Every activity runs AT LEAST ONCE, so every external action goes through the idempotency
guard in graph.py with a key of the form  <case>:<action>:<target>.
"""
import functools
import json
import os
import threading
import time

from dapr.ext.workflow import WorkflowActivityContext

from app import agents, fakes, graph, tracing

# ── Failure injection ────────────────────────────────────────────────────────
# The kill plan lives in a file so ONE request can arm both kills: Kill #1 fires during
# the scan wait, the worker restarts, and Kill #2 is still armed for the refund. Each
# entry is popped BEFORE its timer starts, so a resumed step never re-arms its own kill.

_KILL_PLAN = graph.DATA_DIR / "kill_plan.json"
_kill_lock = threading.Lock()


def set_kill_plan(plan: dict):
    _KILL_PLAN.write_text(json.dumps(plan))


def _pop_kill(point: str) -> int:
    with _kill_lock:
        if not _KILL_PLAN.exists():
            return 0
        plan = json.loads(_KILL_PLAN.read_text())
        secs = int(plan.pop(point, 0) or 0)
        _KILL_PLAN.write_text(json.dumps(plan))
        return secs


def arm_kill(point: str, run_id: str):
    secs = _pop_kill(point)
    if not secs:
        return

    def _kill():
        time.sleep(secs)
        print(f">>> CRASH: killing worker {secs}s into '{point}' [run={run_id}] (os._exit)", flush=True)
        os._exit(1)

    print(f">>> CRASH ARMED: worker dies in {secs}s during '{point}' [run={run_id}]", flush=True)
    threading.Thread(target=_kill, daemon=True).start()


# ── Step wrapper: log line, attempt counter in the graph, span, token tally ──

def step(fn):
    name = fn.__name__

    @functools.wraps(fn)
    def wrapper(ctx: WorkflowActivityContext, payload):
        run_id = ctx.workflow_id
        attempt = graph.record_step_start(run_id, name)
        print(f">>> STEP {name} START [run={run_id} attempt={attempt}]", flush=True)
        with tracing.span(f"activity.{name}", **{"run.id": run_id, "step.name": name,
                                                  "process.attempt": attempt}) as sp:
            try:
                result, tokens = fn(run_id, payload)
            except Exception as e:
                print(f">>> STEP {name} FAILED [run={run_id} attempt={attempt}] {type(e).__name__}: {e}",
                      flush=True)
                graph.q("MATCH (s:Step {key:$k}) SET s.status='failed', s.error=$e",
                        {"k": f"{run_id}:{name}", "e": f"{type(e).__name__}: {e}"})
                raise
            if sp is not None:
                sp.set_attribute("llm.token_count.total", tokens)
                print(f">>> TRACE {name} trace_id={sp.get_span_context().trace_id:032x} [run={run_id}]",
                      flush=True)
        graph.record_step_done(run_id, name, tokens)
        extra = f" tokens={tokens}" if tokens else ""
        print(f">>> STEP {name} DONE [run={run_id} attempt={attempt}]{extra}", flush=True)
        return result

    return wrapper


# ── Activities ───────────────────────────────────────────────────────────────

@step
def investigate(run_id, case):
    findings, tokens = agents.investigate(case["order_id"])
    graph.q(
        "MERGE (k:Case {id:$case}) SET k.status='investigating', k.likely_lost=$lost, "
        "k.reasoning=$why WITH k MATCH (o:Order {id:$oid}) MERGE (k)-[:ABOUT]->(o)",
        {"case": run_id, "oid": case["order_id"], "lost": findings["likely_lost"],
         "why": findings["reasoning"]},
    )
    print(f">>> investigate: likely_lost={findings['likely_lost']} — {findings['reasoning']}", flush=True)
    return findings, tokens


@step
def file_carrier_claim(run_id, findings):
    key = f"{run_id}:claim:{findings['order_id']}"
    done = graph.guard_begin("Claim", key, run_id, "FILED")
    if done:
        return done, 0
    claim = fakes.file_claim(key, findings["carrier"], findings["order_id"])
    graph.guard_finish("Claim", key, claim, {"status": claim["status"]})
    graph.q("MATCH (cl:Claim {key:$key}), (c:Carrier {name:$carrier}) MERGE (cl)-[:FILED_WITH]->(c)",
            {"key": key, "carrier": findings["carrier"]})
    graph.q("MATCH (k:Case {id:$case}) SET k.status='waiting_for_scan'", {"case": run_id})
    print(f">>> claim {claim['claim_id']} filed with {findings['carrier']}; waiting for carrier scan",
          flush=True)
    arm_kill("wait", run_id)  # Kill #1 lands while the orchestrator waits on the durable timer
    return claim, 0


@step
def decide_resolution(run_id, payload):
    decision, tokens = agents.decide(payload["findings"], payload.get("scan"))
    graph.q("MATCH (k:Case {id:$case}) SET k.decision=$a, k.decision_reason=$r",
            {"case": run_id, "a": decision["action"], "r": decision["reason"]})
    print(f">>> decision: {decision['action']} — {decision['reason']}", flush=True)
    return decision, tokens


@step
def reserve_stock(run_id, findings):
    key = f"{run_id}:reserve:{findings['sku']}"
    done = graph.guard_begin("Reservation", key, run_id, "RESOLVED_BY")
    if done:
        return done, 0
    res = fakes.reserve(key, findings["sku"])
    res["key"] = key
    graph.guard_finish("Reservation", key, res)
    return res, 0


@step
def create_shipment(run_id, res):
    key = f"{run_id}:ship:{res['sku']}"
    done = graph.guard_begin("Replacement", key, run_id, "RESOLVED_BY")
    if done:
        return done, 0
    shp = fakes.ship(key, res["sku"], res["reservation_id"])  # OUT-1 raises OutOfStock
    shp["key"] = key
    graph.guard_finish("Replacement", key, shp)
    return shp, 0


@step
def release_stock(run_id, res):
    out = fakes.release(res["key"])
    graph.q("MATCH (r:Reservation {key:$key}) SET r.status='released'", {"key": res["key"]})
    print(f">>> COMPENSATE: reservation {res['reservation_id']} released", flush=True)
    return out, 0


@step
def cancel_shipment(run_id, shp):
    out = fakes.cancel_shipment(shp["key"])
    graph.q("MATCH (r:Replacement {key:$key}) SET r.status='cancelled'", {"key": shp["key"]})
    print(f">>> COMPENSATE: shipment {shp['shipment_id']} cancelled", flush=True)
    return out, 0


@step
def issue_refund(run_id, findings):
    key = f"{run_id}:refund:{findings['order_id']}"
    done = graph.guard_begin("Refund", key, run_id, "RESOLVED_BY")
    if done:
        print(f">>> refund {key} already done in graph; returning stored result", flush=True)
        return done, 0
    # Kill #2 is armed once the provider has recorded the refund, inside its confirm delay.
    rf = fakes.refund(key, findings["order_id"], findings["value"],
                      on_recorded=lambda: arm_kill("refund", run_id))
    if rf.get("echo"):
        print(f">>> payment provider echoed existing refund {rf['refund_id']} for key {key}: "
              "no second refund", flush=True)
    graph.guard_finish("Refund", key, rf, {"amount": findings["value"]})
    print(f">>> refund {rf['refund_id']} ${findings['value']:.2f} settled", flush=True)
    return rf, 0


@step
def close_case(run_id, payload):
    outcome = payload["outcome"]
    findings = payload["findings"]
    # The newest carrier status wins: a scan or webhook that arrived during the wait beats the investigation.
    st = ((payload.get("scan") or {}).get("status") or findings.get("tracking_status") or "").replace("_", " ")
    msgs = {"found": (f"Good news: the carrier shows your package as {st}." if st and st != "lost"
                      else "Good news: the carrier found your package and it is on its way."),
            "replaced": "We've shipped you a replacement.",
            "refunded": f"We've refunded ${findings['value']:.2f} to your original payment method."}
    key = f"{run_id}:notify:{findings['customer_id']}"
    if not graph.guard_begin("Notification", key, run_id, "NOTIFIED"):
        n = fakes.notify(key, findings["customer_id"], msgs[outcome])
        graph.guard_finish("Notification", key, n)
    graph.q("MATCH (k:Case {id:$case}) SET k.status='closed', k.outcome=$o", {"case": run_id, "o": outcome})
    return {"case": run_id, "outcome": outcome, **{k: v for k, v in payload.items() if k != "findings"}}, 0


ALL = [investigate, file_carrier_claim, decide_resolution, reserve_stock, create_shipment,
       release_stock, cancel_shipment, issue_refund, close_case]
