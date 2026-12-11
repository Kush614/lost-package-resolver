"""Relate (embedded Neo4j-compatible graph) helpers and the idempotency guard.

Only the worker process opens the .rl file. Activities run on worker threads, so every
statement goes through one lock.
"""
import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import relate

DATA_DIR = Path(os.environ.get("DATA_DIR", Path(__file__).resolve().parent.parent / "data"))
DB_PATH = str(DATA_DIR / "support.rl")

# Relate connections are thread-affine (DB-API threadsafety=1), and activities run on many
# worker threads. So the connection lives on ONE dedicated thread and every statement is
# submitted to it. That also serialises writes, which is what a single-writer file wants.
_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="relate")
_db = None


def _open():
    global _db
    if _db is None:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        _db = relate.connect(DB_PATH)  # autocommit: each statement is durable on its own
    return _db


def _run(cypher, params):
    cur = _open().execute(cypher, params or {})
    return [dict(r) for r in cur.fetchall()]


def q(cypher: str, params: dict | None = None) -> list[dict]:
    return _executor.submit(_run, cypher, params).result()


def q1(cypher: str, params: dict | None = None) -> dict | None:
    rows = q(cypher, params)
    return rows[0] if rows else None


def _close():
    global _db
    if _db is not None:
        _db.close()
        _db = None


def close():
    _executor.submit(_close).result()


# ── Step bookkeeping ──────────────────────────────────────────────────────────
# Attempts are counted in the graph, not in memory, so the count survives a killed
# worker. attempt=2 on a step is the visible proof that the engine re-ran it.

def record_step_start(case_id: str, name: str) -> int:
    row = q1(
        "MERGE (c:Case {id:$case}) "
        "MERGE (s:Step {key:$key}) "
        "ON CREATE SET s.name=$name, s.attempt=0, s.status='new', s.tokens=0 "
        "MERGE (c)-[:HAS_STEP]->(s) "
        "SET s.attempt = s.attempt + 1, s.status='running' "
        "RETURN s.attempt AS attempt",
        {"case": case_id, "key": f"{case_id}:{name}", "name": name},
    )
    return int(row["attempt"])


def record_step_done(case_id: str, name: str, tokens: int = 0):
    q(
        "MATCH (s:Step {key:$key}) SET s.status='done', s.tokens = s.tokens + $tokens",
        {"key": f"{case_id}:{name}", "tokens": int(tokens)},
    )


# ── Idempotency guard ─────────────────────────────────────────────────────────
# Pattern from the brief: MERGE the action node by key; if done, return the stored
# result; else call the external API with the SAME key; then mark done.

def guard_begin(label: str, key: str, case_id: str, rel: str) -> dict | None:
    """Returns the stored result if this action already completed, else None."""
    row = q1(
        f"MERGE (c:Case {{id:$case}}) "
        f"MERGE (n:{label} {{key:$key}}) ON CREATE SET n.done=false, n.result='' "
        f"MERGE (c)-[:{rel}]->(n) "
        f"RETURN n.done AS done, n.result AS result",
        {"case": case_id, "key": key},
    )
    if row and row["done"]:
        return json.loads(row["result"])
    return None


def guard_finish(label: str, key: str, result: dict, extra: dict | None = None):
    sets = "".join(f", n.{k}=${k}" for k in (extra or {}))
    q(
        f"MATCH (n:{label} {{key:$key}}) SET n.done=true, n.result=$result{sets}",
        {"key": key, "result": json.dumps(result), **(extra or {})},
    )


# ── Queries the agents use ───────────────────────────────────────────────────

def carrier_loss_rate(carrier: str) -> dict:
    row = q1(
        "MATCH (c:Carrier {name:$carrier})<-[:CARRIED_BY]-(s:Shipment) "
        "RETURN count(s) AS total, sum(CASE WHEN s.status='lost' THEN 1 ELSE 0 END) AS lost",
        {"carrier": carrier},
    ) or {"total": 0, "lost": 0}
    total, lost = int(row["total"] or 0), int(row["lost"] or 0)
    return {"carrier": carrier, "total": total, "lost": lost,
            "loss_rate": round(lost / total, 2) if total else 0.0}


def customer_history(cid: str) -> dict:
    row = q1(
        "MATCH (cu:Customer {id:$cid})-[:PLACED]->(o:Order)<-[:ABOUT]-(k:Case) "
        "WHERE k.outcome IS NOT NULL "
        "RETURN count(k) AS past_cases, collect(k.outcome) AS outcomes",
        {"cid": cid},
    ) or {"past_cases": 0, "outcomes": []}
    return {"customer_id": cid, "past_cases": int(row["past_cases"] or 0),
            "outcomes": list(row["outcomes"] or [])}


def order_details(order_id: str) -> dict | None:
    return q1(
        "MATCH (cu:Customer)-[:PLACED]->(o:Order {id:$oid})-[:SHIPPED_AS]->(s:Shipment)"
        "-[:CARRIED_BY]->(c:Carrier) "
        "RETURN o.id AS order_id, o.value AS value, o.sku AS sku, cu.id AS customer_id, "
        "cu.name AS customer_name, s.id AS shipment_id, s.status AS shipment_status, "
        "s.last_scan AS last_scan, s.days_since_scan AS days_since_scan, c.name AS carrier",
        {"oid": order_id},
    )


def proof(case_id: str) -> dict:
    """The numbers the demo shows after recovery."""
    p = {"case": case_id}
    p["refund_nodes"] = q1(
        "MATCH (r:Refund) WHERE r.key STARTS WITH $case RETURN count(r) AS n", {"case": case_id}
    )["n"]
    p["notifications"] = q1(
        "MATCH (n:Notification) WHERE n.key STARTS WITH $case RETURN count(n) AS n", {"case": case_id}
    )["n"]
    p["case"] = q1("MATCH (k:Case {id:$case}) RETURN k.id AS id, k.status AS status, "
                   "k.outcome AS outcome", {"case": case_id})
    p["steps"] = q(
        "MATCH (k:Case {id:$case})-[:HAS_STEP]->(s:Step) "
        "RETURN s.name AS name, s.status AS status, s.attempt AS attempt, s.tokens AS tokens",
        {"case": case_id},
    )
    return p
