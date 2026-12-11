"""The two CrewAI agents. Each is built and kicked off INSIDE its activity, so an LLM call
only ever happens in an activity the workflow engine has not yet recorded as complete.

If OPENAI_API_KEY is not set (or STUB_AGENTS=true), a deterministic stub applies the same
policy so every path can be tested without an LLM.
"""
import json
import os
import re

from app import fakes, graph

MODEL = os.environ.get("AGENT_MODEL", "gpt-4o-mini")


# ── Agent answer cache ───────────────────────────────────────────────────────
# AGENT_CACHE=true replays an agent's earlier REAL answer for the same input, so a live demo
# is fast and gives the same decisions. Recorded tokens are reported as cached, not re-spent.
import hashlib
import threading
_CACHE = graph.DATA_DIR / "agent_cache.json"
_cache_lock = threading.Lock()


def _cache_on() -> bool:
    return os.environ.get("AGENT_CACHE", "").lower() == "true"


def _cache_key(kind: str, payload) -> str:
    return kind + ":" + hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()[:16]


def _cache_get(key):
    if not _cache_on() or not _CACHE.exists():
        return None
    with _cache_lock:
        return json.loads(_CACHE.read_text()).get(key)


def _cache_put(key, result, tokens):
    with _cache_lock:
        d = json.loads(_CACHE.read_text()) if _CACHE.exists() else {}
        d[key] = {"result": result, "tokens": tokens}
        _CACHE.write_text(json.dumps(d, indent=1))


def use_stub() -> bool:
    return os.environ.get("STUB_AGENTS", "").lower() == "true" or not os.environ.get("OPENAI_API_KEY")


def _parse_json(text: str, required: set) -> dict:
    m = re.search(r"\{.*\}", text or "", re.S)
    if not m:
        raise ValueError(f"agent did not return JSON: {text!r:.200}")
    data = json.loads(m.group(0))
    missing = required - set(data)
    if missing:
        raise ValueError(f"agent JSON missing {missing}: {data}")
    return data


def _tokens(result) -> int:
    usage = getattr(result, "token_usage", None)
    return int(getattr(usage, "total_tokens", 0) or 0)


# ── Investigator ─────────────────────────────────────────────────────────────

def investigate(order_id: str) -> tuple[dict, int]:
    order = graph.order_details(order_id)
    if order is None:
        raise ValueError(f"unknown order {order_id}")
    # One carrier call per investigation (real EasyPost when the order has a tracking number).
    tracking = fakes.carrier_tracking(order)
    order = {**order, "last_scan": tracking.get("last_scan") or order["last_scan"],
             "days_since_scan": tracking.get("days_since_scan") if tracking.get("days_since_scan") is not None
             else order["days_since_scan"], "tracking_status": tracking.get("status"),
             "tracking_source": tracking.get("source")}

    if use_stub():
        days = int(order["days_since_scan"] or 0)
        st = tracking.get("status")
        lost = st not in ("delivered", "out_for_delivery", "available_for_pickup") and (
            days >= 7 or st in ("failure", "return_to_sender", "unknown", "error", "cancelled"))
        return {**_base(order), "likely_lost": lost,
                "reasoning": f"[stub] carrier status {st}, last scan {days} days ago"}, 0

    ckey = _cache_key("investigate", {k: order.get(k) for k in ("order_id", "tracking_status", "days_since_scan", "last_scan")})
    hit = _cache_get(ckey)
    if hit:
        print(f">>> agent cache hit: investigator for {order_id} (recorded {hit['tokens']} tokens)", flush=True)
        return hit["result"], 0

    from crewai import Agent, Crew, Task
    from crewai.tools import tool

    @tool("get_order")
    def get_order(order_id: str) -> str:
        """Look up an order: value, SKU, customer and shipment ids."""
        return json.dumps(graph.order_details(order_id))

    @tool("get_warehouse_status")
    def get_warehouse_status(sku: str) -> str:
        """Current warehouse stock count for a SKU."""
        return json.dumps({"sku": sku, "in_stock": fakes.stock_level(sku)})

    @tool("get_carrier_tracking")
    def get_carrier_tracking(order_id: str) -> str:
        """Carrier tracking for the shipment of an order: status, last scan, days since scan."""
        return json.dumps(tracking)

    @tool("graph_customer_history")
    def graph_customer_history(customer_id: str) -> str:
        """Past support cases and their outcomes for a customer, from the graph."""
        return json.dumps(graph.customer_history(customer_id))

    agent = Agent(
        role="Lost-package investigator",
        goal="Decide whether a customer's package is likely lost, using only tool data.",
        backstory="You investigate missing-package reports for an online store. You check the "
                  "order, the carrier tracking, the warehouse and the customer's history. A "
                  "package that is delivered, out for delivery or available for pickup is NOT lost. "
                  "A package with carrier status failure, return_to_sender or unknown, or with no "
                  "carrier scan for 7 or more days, is likely lost.",
        tools=[get_order, get_warehouse_status, get_carrier_tracking, graph_customer_history],
        llm=MODEL, verbose=False, max_iter=6,
    )
    task = Task(
        description=f"Customer reports order {order_id} never arrived. Investigate with your tools. "
                    "Reply with ONLY a JSON object with keys: order_id, value, sku, customer_id, "
                    "carrier, last_scan, days_since_scan, likely_lost (true/false), reasoning.",
        expected_output="A single JSON object.",
        agent=agent,
    )
    result = Crew(agents=[agent], tasks=[task], verbose=False).kickoff()
    data = _parse_json(result.raw, {"likely_lost", "reasoning"})
    # The agent judges; facts the later steps act on come from the system of record.
    out = {**_base(order), "likely_lost": bool(data["likely_lost"]), "reasoning": str(data["reasoning"])}
    _cache_put(ckey, out, _tokens(result))
    return out, _tokens(result)


def _base(order: dict) -> dict:
    return {k: order.get(k) for k in ("order_id", "value", "sku", "item", "customer_id", "customer_name",
                                      "carrier", "last_scan", "days_since_scan", "shipment_id",
                                      "tracking_code", "tracking_status", "tracking_source")}


# ── Resolution agent ─────────────────────────────────────────────────────────

POLICY = (
    "Policy: if the carrier scan shows the package delivered, found, out_for_delivery, "
    "available_for_pickup or in_transit (it is moving again), choose close. "
    "Otherwise, if the SKU is in stock and the customer has fewer than 2 past cases, choose "
    "replace (good customers get the item, not just money). Otherwise choose refund."
)


def decide(findings: dict, scan: dict | None) -> tuple[dict, int]:
    if use_stub():
        if scan and scan.get("status") in ("delivered", "found", "out_for_delivery",
                                            "available_for_pickup", "in_transit"):
            return {"action": "close", "reason": f"[stub] carrier scan shows {scan.get('status')}"}, 0
        hist = graph.customer_history(findings["customer_id"])
        if fakes.stock_level(findings["sku"]) > 0 and hist["past_cases"] < 2:
            return {"action": "replace", "reason": "[stub] in stock, good customer"}, 0
        return {"action": "refund", "reason": "[stub] no stock or repeat claimant"}, 0

    ckey = _cache_key("decide", {"order": findings.get("order_id"), "lost": findings.get("likely_lost"),
                                 "scan": (scan or {}).get("status")})
    hit = _cache_get(ckey)
    if hit:
        print(f">>> agent cache hit: resolution for {findings.get('order_id')} (recorded {hit['tokens']} tokens)", flush=True)
        return hit["result"], 0

    from crewai import Agent, Crew, Task
    from crewai.tools import tool

    @tool("graph_carrier_loss_rate")
    def graph_carrier_loss_rate(carrier: str) -> str:
        """How many shipments this carrier has lost, from the graph."""
        return json.dumps(graph.carrier_loss_rate(carrier))

    @tool("graph_customer_history")
    def graph_customer_history(customer_id: str) -> str:
        """Past support cases and their outcomes for a customer, from the graph."""
        return json.dumps(graph.customer_history(customer_id))

    @tool("check_stock")
    def check_stock(sku: str) -> str:
        """Warehouse stock count for a SKU."""
        return json.dumps({"sku": sku, "in_stock": fakes.stock_level(sku)})

    agent = Agent(
        role="Resolution specialist",
        goal="Choose the right resolution for a lost-package case.",
        backstory="You resolve lost-package cases. " + POLICY,
        tools=[graph_carrier_loss_rate, graph_customer_history, check_stock],
        llm=MODEL, verbose=False, max_iter=6,
    )
    task = Task(
        description=f"Findings: {json.dumps(findings)}\nCarrier scan after waiting: "
                    f"{json.dumps(scan) if scan else 'none (timed out, no new scan)'}\n"
                    "Check the carrier loss rate, customer history and stock with your tools. "
                    + POLICY + " Reply with ONLY a JSON object: "
                    '{"action": "close" | "replace" | "refund", "reason": "..."}',
        expected_output="A single JSON object.",
        agent=agent,
    )
    result = Crew(agents=[agent], tasks=[task], verbose=False).kickoff()
    data = _parse_json(result.raw, {"action", "reason"})
    if data["action"] not in ("close", "replace", "refund"):
        raise ValueError(f"invalid action {data['action']!r}")
    out = {"action": data["action"], "reason": str(data["reason"])}
    _cache_put(ckey, out, _tokens(result))
    return out, _tokens(result)
