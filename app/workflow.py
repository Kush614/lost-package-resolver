"""The orchestrator. One Dapr workflow instance per support case; instance ID = case ID.

This function is REPLAYED from history after a crash, so it does no I/O, reads no clock,
no env vars and no randomness. Everything with a side effect is an activity.
"""
from datetime import timedelta

from dapr.ext.workflow import DaprWorkflowContext, RetryPolicy, when_any

from app.activities import (cancel_shipment, close_case, create_shipment, decide_resolution,
                            file_carrier_claim, investigate, issue_refund, release_stock,
                            reserve_stock)

RETRY = RetryPolicy(first_retry_interval=timedelta(seconds=2), max_number_of_attempts=3,
                    backoff_coefficient=2.0)


def lost_package_workflow(ctx: DaprWorkflowContext, case: dict):
    def status(s):
        ctx.set_custom_status(s)
        if not ctx.is_replaying:
            print(f">>> WORKFLOW [{ctx.instance_id}] {s}", flush=True)

    status("investigating")
    findings = yield ctx.call_activity(investigate, input=case, retry_policy=RETRY)

    if findings["likely_lost"]:
        status("filing carrier claim")
        yield ctx.call_activity(file_carrier_claim, input=findings, retry_policy=RETRY)

        # Durable wait: a carrier scan event OR the timer, whichever comes first. The timer lives
        # in the workflow engine, not in this process, so it still fires after a kill.
        status(f"waiting up to {case['scan_wait_seconds']}s for carrier scan")
        scan_task = ctx.wait_for_external_event("carrier_scan")
        timer = ctx.create_timer(timedelta(seconds=case["scan_wait_seconds"]))
        winner = yield when_any([scan_task, timer])
        scan = scan_task.get_result() if winner == scan_task else None
        status("scan received" if scan else "scan wait timed out")
    else:
        # The carrier already shows it moving or delivered: no claim, no wait.
        scan = {"status": findings.get("tracking_status") or "in_transit", "source": "investigation"}
        status(f"not lost (carrier: {scan['status']})")

    status("deciding resolution")
    decision = yield ctx.call_activity(decide_resolution, input={"findings": findings, "scan": scan},
                                       retry_policy=RETRY)

    status(f"decided: {decision['action']}")
    if decision["action"] == "close":
        return (yield ctx.call_activity(close_case, input={"outcome": "found", "findings": findings,
                                                           "decision": decision, "scan": scan}))

    if decision["action"] == "replace":
        compensations = []
        try:
            status("replacing: reserving stock")
            res = yield ctx.call_activity(reserve_stock, input=findings)
            compensations.append((release_stock, res))
            status("replacing: creating shipment")
            shp = yield ctx.call_activity(create_shipment, input=res)
            compensations.append((cancel_shipment, shp))
            return (yield ctx.call_activity(close_case, input={"outcome": "replaced", "findings": findings,
                                                               "decision": decision, "shipment": shp}))
        except Exception as e:
            status(f"replacement failed ({type(e).__name__}); compensating {len(compensations)} step(s)")
            for comp, arg in reversed(compensations):
                yield ctx.call_activity(comp, input=arg, retry_policy=RETRY)

    status("issuing refund")
    refund = yield ctx.call_activity(issue_refund, input=findings, retry_policy=RETRY)
    return (yield ctx.call_activity(close_case, input={"outcome": "refunded", "findings": findings,
                                                       "decision": decision, "refund": refund}))
