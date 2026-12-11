"""Helper chatbot: answers questions about this app, grounded in a fixed brief plus the
live state of the case the user is looking at. Answers are cached per (question, case state)."""
import hashlib
import json
import os

KB = """
Lost Package Resolver: a durable customer-support agent for "my package never arrived" tickets, built for the
Durable Agents Hack Day (HackerSquad, AWS Builder Loft SF, Dec 11 2026).

Flow (one Dapr workflow instance per case, instance id = case id): investigate (CrewAI Investigator agent: order,
carrier tracking, warehouse, customer history -> likely_lost + reasoning) -> if likely lost: file carrier claim
(first call times out, retry policy recovers) -> durable wait: when_any(carrier_scan external event, durable timer)
-> decide (CrewAI Resolution agent: close / replace / refund, using carrier loss rate, customer history, stock)
-> replace: reserve stock, create shipment; if shipment fails (OutOfStock) compensate in reverse (release stock,
cancel shipment) then refund -> refund: idempotent by key -> close case + notify customer exactly once.
If the package is not lost (delivered or moving per tracking), no claim is filed and the case closes as found.

Durability: Diagrid Catalyst (managed Dapr Workflow) stores workflow history outside the worker process. The
orchestrator does no I/O and is replayed after a crash; completed activities are not re-run, so investigate's LLM
tokens are spent once. Demo kill points: Kill #1 during the scan wait, Kill #2 inside issue_refund after the
provider recorded the money but before the reply. Restart the worker with the same command (scripts/worker.sh);
the same run resumes.

Exactly once: every side effect uses key <case>:<action>:<target>, e.g. case-1042:refund:order-77. The graph
does MERGE (r:Refund {key}) ON CREATE SET r.done=false; if done, return the stored result; otherwise call the
provider with the same key (the provider echoes the original refund for a repeated key); then SET done=true.
Proof endpoint GET /cases/{id}/proof shows refunds at provider = 1, Refund nodes = 1, notifications = 1.

Sponsors: Diagrid Catalyst = durable workflow engine and state (required). CrewAI = the two agents (gpt-4o-mini).
Relate by Neo4j = embedded Cypher graph (customers, orders, carriers, cases, steps, idempotency nodes; ParcelPigeon
lost 3 of 5 parcels). Nasiko = OpenTelemetry traces and token counts; one case is one trace across both kills
(case-2001: 60 spans). EasyPost = real carrier tracking (sandbox numbers EZ1000000001..EZ7000000007 with a test
key). OpenAI gpt-4o reads shipping-label photos into tracking number, carrier, item, value, customer.

UI (/ui): orders, tracking-number or label-photo intake, timeline of steps with attempt counts, carrier card,
agents card, proof counters, Kill worker button, Send carrier scan button. Replay control plays recorded real
runs (double-kill-refund, easypost-failure, easypost-delivered, carrier-scan) with no network calls.
AGENT_CACHE=true reuses recorded real agent answers for the same input. About page: /about.

Seed data: order-77 ceramic pour-over kettle $89, Ava Chen, ParcelPigeon, SKU OUT-1 (1 in stock but ship fails ->
saga -> refund). order-78 beanie (WIDGET-2, in stock). order-79 paperback on SwiftShip (2 days, not lost).

Compared with existing tools: helpdesk macros need manual follow-up days later; AI chatbots mostly answer and hand
off, and an action interrupted mid-way can repeat; shipping-protection/claims apps apply fixed rules and only pay
out; rules engines have no judgment, long waits or compensation; agents in one process lose state on a crash and
re-spend tokens. This build combines agent judgment with durable, exactly-once execution.

Run: uv sync; cp .env.example .env (OPENAI_API_KEY, optional EASYPOST_TEST_KEY); uv run python seed.py with the
worker stopped; scripts/worker.sh; open http://localhost:8001/ui. Repo: github.com/Kush614/lost-package-resolver.
"""

_cache: dict = {}


def answer(question: str, case_state: dict | None) -> dict:
    question = question.strip()[:500]
    state = json.dumps(case_state or {}, default=str)[:4000]
    key = hashlib.sha256((question.lower() + state).encode()).hexdigest()
    if key in _cache:
        return {**_cache[key], "cached": True}
    if not os.environ.get("OPENAI_API_KEY"):
        return {"answer": "The helper needs OPENAI_API_KEY for free-form questions. The pinned questions work without it.",
                "tokens": 0, "cached": False}
    from openai import OpenAI
    r = OpenAI().chat.completions.create(
        model=os.environ.get("HELP_MODEL", "gpt-4o-mini"), temperature=0.2, max_tokens=350,
        messages=[{"role": "system", "content":
                   "You are the in-app helper for Lost Package Resolver. Answer briefly (under 120 words), plainly, "
                   "using only the brief and the live case state below. Use **bold** and `code` sparingly. If the "
                   "answer is not there, say so and point to the README or /about. Never invent numbers.\n\nBRIEF:\n"
                   + KB + "\nLIVE CASE STATE (may be empty):\n" + state},
                  {"role": "user", "content": question}])
    out = {"answer": (r.choices[0].message.content or "").strip(), "tokens": r.usage.total_tokens if r.usage else 0}
    _cache[key] = out
    print(f">>> HELP q={question[:60]!r} tokens={out['tokens']}", flush=True)
    return {**out, "cached": False}
