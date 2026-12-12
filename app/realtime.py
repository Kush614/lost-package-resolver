"""Real-time features:

1. Live updates: Server-Sent Events push case state + proof to the page the moment they change
   (GET /cases/{id}/stream), plus a global feed of webhook and customer-channel events (GET /events/stream).
2. EasyPost webhooks: POST /webhooks/easypost receives tracker.updated events, verifies the HMAC signature
   (EASYPOST_WEBHOOK_SECRET), saves the new tracking to the graph and raises `carrier_scan` on every
   running case for that tracking number, so a real carrier update resolves the case by itself.
3. Customer channel: a customer writes "my package never arrived" (web chat at /customer, or SMS through a
   Twilio webhook at POST /sms/twilio). The message is matched to an order, a durable case is opened, and the
   customer gets progress messages as the workflow runs.
"""
import asyncio
import collections
import hashlib
import hmac
import json
import os
import re
import time
import unicodedata
import urllib.parse

from fastapi import HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, Response, StreamingResponse
from pydantic import BaseModel

from app import carrier, graph

FEED: collections.deque = collections.deque(maxlen=200)   # (seq, event) for /events/stream
_seq = 0
CONVS: dict = {}                                            # conv id -> {"messages": [...], "case": id}


def publish(kind: str, **data):
    global _seq
    _seq += 1
    FEED.append((_seq, {"kind": kind, "at": time.time(), **data}))
    print(f">>> EVENT {kind} {json.dumps(data, default=str)[:160]}", flush=True)


def _sse(obj) -> str:
    return f"data: {json.dumps(obj, default=str)}\n\n"


# ── customer-facing progress lines, derived from the durable steps ──────────
STEP_TEXT = {
    "investigate": "I've checked your order, the carrier's tracking and our warehouse.",
    "file_carrier_claim": "I've filed a claim with the carrier and asked them to search for the parcel.",
    "decide_resolution": None,  # filled from the decision
    "reserve_stock": "A replacement is reserved for you.",
    "create_shipment": "Your replacement has shipped.",
    "release_stock": "The replacement couldn't ship from the warehouse, so I'm refunding you instead.",
    "issue_refund": "Your refund has been issued.",
}


def _progress(state, proof, sent: set) -> list[str]:
    out = []
    steps = {s["name"]: s for s in (proof or {}).get("steps") or [] if s["status"] == "done"}
    case = (proof or {}).get("case") or {}
    for name in ["investigate", "file_carrier_claim", "decide_resolution", "reserve_stock", "create_shipment",
                 "release_stock", "issue_refund"]:
        if name in steps and name not in sent:
            sent.add(name)
            if name == "investigate":
                lost = case.get("likely_lost")
                out.append(STEP_TEXT[name] + (" It looks like it was lost in transit." if lost
                                              else " Good news: the tracking shows it isn't lost."))
            elif name == "decide_resolution":
                d = case.get("decision")
                out.append({"replace": "I'm sending you a replacement.", "refund": "I'm refunding you in full.",
                            "close": "No action needed on your side."}.get(d, "I've decided how to resolve this.")
                           + (f" ({case.get('decision_reason')})" if case.get("decision_reason") else ""))
            else:
                out.append(STEP_TEXT[name])
    if state and state.get("status") == "COMPLETED" and "done" not in sent:
        sent.add("done")
        notes = (proof or {}).get("notifications_sent") or []
        msg = notes[-1].get("message") if notes and isinstance(notes[-1], dict) else None
        out.append(msg or f"Your case is closed: {((state.get('output') or {}).get('outcome') or 'resolved')}.")
    return out


# ── order matching for the customer channel ─────────────────────────────────
def _match_order(text: str) -> dict | None:
    t = text.lower()
    code = re.search(r"\b(ez\d{10}|[0-9a-z]{12,34})\b", t.replace(" ", ""))
    for o in graph.list_orders():
        tc = (o.get("tracking_code") or "").lower()
        num = o["order_id"].split("-")[-1]
        if tc and code and tc == code.group(1):
            return o
        if re.search(rf"\border[\s#-]*{re.escape(num)}\b", t) or (tc and tc in t.replace(" ", "")):
            return o
    for o in graph.list_orders():   # fall back to the customer's name or the item
        if o.get("customer") and o["customer"].lower() in t:
            return o
        if o.get("item") and len(o["item"]) > 4 and o["item"].lower() in t:
            return o
    return None


def setup(app, *, get_state, get_proof, run_case, raise_event, static_dir):

    async def snapshot(case_id):
        def work():
            try:
                return get_state(case_id), get_proof(case_id)
            except Exception:
                return None, None
        return await run_in_threadpool(work)

    # 1. live updates ─────────────────────────────────────────────────────────
    @app.get("/cases/{case_id}/stream")
    async def case_stream(case_id: str, request: Request):
        async def gen():
            last = None
            yield "retry: 1500\n\n"
            while not await request.is_disconnected():
                st, p = await snapshot(case_id)
                body = json.dumps({"st": st, "p": p}, default=str, sort_keys=True)
                h = hashlib.md5(body.encode()).hexdigest()
                if h != last:
                    last = h
                    yield f"data: {body}\n\n"
                else:
                    yield ": ping\n\n"
                if st and st.get("status") in ("COMPLETED", "FAILED", "TERMINATED") and last == h:
                    await asyncio.sleep(2)
                await asyncio.sleep(0.4)
        return StreamingResponse(gen(), media_type="text/event-stream",
                                 headers={"cache-control": "no-cache", "x-accel-buffering": "no"})

    @app.get("/events/stream")
    async def events_stream(request: Request):
        async def gen():
            seen = FEED[-1][0] if FEED else 0
            yield "retry: 1500\n\n"
            while not await request.is_disconnected():
                for seq, ev in list(FEED):
                    if seq > seen:
                        seen = seq
                        yield _sse(ev)
                await asyncio.sleep(0.5)
        return StreamingResponse(gen(), media_type="text/event-stream", headers={"cache-control": "no-cache"})

    # 2. EasyPost webhooks ────────────────────────────────────────────────────
    def handle_tracker(tracker: dict, verified: bool, source: str):
        code = (tracker.get("tracking_code") or "").upper()
        t = carrier.summarize(tracker, source)
        hits = graph.q("MATCH (k:Case)-[:ABOUT]->(o:Order)-[:SHIPPED_AS]->(s:Shipment {tracking_code:$c}) "
                       "RETURN k.id AS case_id, s.id AS sid", {"c": code})
        sids = {h["sid"] for h in hits} or {r["sid"] for r in graph.q(
            "MATCH (s:Shipment {tracking_code:$c}) RETURN s.id AS sid", {"c": code})}
        for sid in sids:
            graph.save_tracking(sid, t)
        raised = []
        for h in hits:
            st = get_state(h["case_id"])
            if st and st["status"] == "RUNNING":
                raise_event(h["case_id"], {"status": t["status"], "source": "easypost-webhook",
                                           "last_scan": t.get("last_scan")})
                raised.append(h["case_id"])
        publish("easypost.webhook", tracking_code=code, status=t["status"], detail=t.get("status_detail"),
                verified=verified, cases=raised)
        return {"tracking_code": code, "status": t["status"], "raised_on": raised, "verified": verified}

    @app.post("/webhooks/easypost")
    async def easypost_webhook(request: Request):
        raw = await request.body()
        secret = os.environ.get("EASYPOST_WEBHOOK_SECRET", "")
        verified = False
        if secret:
            sent = request.headers.get("x-hmac-signature", "")
            key = unicodedata.normalize("NFKD", secret).encode()
            want = "hmac-sha256-hex=" + hmac.new(key, raw, hashlib.sha256).hexdigest()
            if not hmac.compare_digest(sent, want):
                raise HTTPException(401, "bad webhook signature")
            verified = True
        elif request.client and request.client.host not in ("127.0.0.1", "::1", "localhost"):
            raise HTTPException(401, "set EASYPOST_WEBHOOK_SECRET to accept webhooks from outside")
        ev = json.loads(raw or b"{}")
        if ev.get("object") != "Event" or not str(ev.get("description", "")).startswith("tracker."):
            return {"ignored": ev.get("description")}
        tracker = ev.get("result") or {}
        source = "easypost-test" if str(tracker.get("mode")) == "test" else "easypost-live"
        return await run_in_threadpool(handle_tracker, tracker, verified, source)

    @app.post("/webhooks/easypost/replay")
    def easypost_replay(code: str):
        """Fetch the tracker from EasyPost now and push it through the webhook path (for when no tunnel)."""
        r = carrier.raw_tracker(code)
        return handle_tracker(r, False, "easypost-replay")

    # 3. customer channel ─────────────────────────────────────────────────────
    def handle_message(conv: str, text: str, channel: str) -> list[str]:
        c = CONVS.setdefault(conv, {"messages": [], "case": None, "sent": set(), "channel": channel})
        c["messages"].append({"from": "customer", "text": text, "at": time.time()})
        publish("customer.message", conv=conv[-6:], channel=channel, text=text[:120])
        replies = []
        if c["case"]:
            st = get_state(c["case"])
            if st and st["status"] == "RUNNING":
                replies.append(f"I'm still working on case {c['case']}: {st.get('step') or 'in progress'}. "
                               "I'll message you here as soon as it moves.")
            else:
                c["case"] = None
        if not c["case"] and not replies:
            o = _match_order(text)
            if not o:
                replies.append("Sorry your package hasn't arrived. Which order is it? Send the order number "
                               "(like order-77) or the tracking number from your shipping email.")
            else:
                cid = f"case-{channel}-{int(time.time()) % 100000}"
                run_case(cid, o["order_id"])
                c["case"] = cid
                graph.q("MATCH (k:Case {id:$id}) SET k.channel=$ch", {"id": cid, "ch": channel})
                publish("case.opened", case=cid, order=o["order_id"], channel=channel)
                replies.append(f"Thanks{', ' + o['customer'].split()[0] if o.get('customer') else ''}. I found "
                               f"your {o.get('item') or 'order'} ({o['order_id']}, {o.get('carrier')}). I've opened "
                               f"case {cid} and I'm on it now. Updates will appear here.")
        for r in replies:
            c["messages"].append({"from": "agent", "text": r, "at": time.time()})
        return replies

    class Msg(BaseModel):
        conv: str
        text: str

    @app.post("/channel/message")
    def channel_message(m: Msg):
        if not m.text.strip():
            raise HTTPException(400, "empty message")
        replies = handle_message(m.conv[:64], m.text.strip()[:500], "chat")
        return {"replies": replies, "case": CONVS[m.conv[:64]]["case"]}

    @app.get("/channel/{conv}/stream")
    async def channel_stream(conv: str, request: Request):
        async def gen():
            n = 0
            yield "retry: 1500\n\n"
            while not await request.is_disconnected():
                c = CONVS.get(conv)
                if c and c["case"]:
                    st, p = await snapshot(c["case"])
                    for line in _progress(st, p, c["sent"]):
                        c["messages"].append({"from": "agent", "text": line, "at": time.time()})
                    if st:
                        yield _sse({"kind": "case", "case": c["case"], "status": st["status"], "step": st.get("step")})
                msgs = (c or {}).get("messages", [])
                for msg in msgs[n:]:
                    yield _sse({"kind": "message", **msg})
                n = len(msgs)
                await asyncio.sleep(0.8)
        return StreamingResponse(gen(), media_type="text/event-stream", headers={"cache-control": "no-cache"})

    @app.post("/sms/twilio")
    async def twilio_sms(request: Request):
        """Twilio Messaging webhook (form-encoded From/Body). Replies with TwiML."""
        form = urllib.parse.parse_qs((await request.body()).decode())
        frm, body = form.get("From", ["unknown"])[0], form.get("Body", [""])[0]
        replies = await run_in_threadpool(handle_message, "sms" + re.sub(r"\D", "", frm)[-10:], body, "sms")
        xml = "".join(f"<Message>{_xml(r)}</Message>" for r in replies)
        return Response(f'<?xml version="1.0" encoding="UTF-8"?><Response>{xml}</Response>',
                        media_type="application/xml")

    @app.get("/customer")
    def customer_page():
        return FileResponse(static_dir / "customer.html")


def _xml(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
