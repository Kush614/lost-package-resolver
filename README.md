# Lost Package Resolver — a support agent that won't quit

Durable Agents Hack Day: *Agents That Won't Quit* (HackerSquad, AWS Builder Loft SF, Dec 11 2026).

**Lost Package Resolver is an AI customer-support agent that takes a "my package never arrived" ticket all the way to a resolution, and keeps going even if its own process is killed.** A customer reports a missing order (in a chat, by SMS, from a photo of the shipping label, or from the support dashboard). Two CrewAI agents check the order, the real carrier tracking (EasyPost) and the customer's history in a Relate graph, decide whether the parcel is lost, file a claim with the carrier, wait for the carrier to respond, and then close the case, ship a replacement or refund the customer. Every step runs as a durable Dapr workflow on Diagrid Catalyst: if the worker crashes or is redeployed mid-case, even in the middle of a refund, the same run resumes where it stopped, skips work it already finished, undoes half-done steps, and pays the customer back exactly once.

![Recorded run case-rec-1531a after two worker kills: 1 refund, 1 Refund node, 1 notification](docs/screens/replay-double-kill.png)

| Customer chat opens a real case | Helper with pinned questions |
|---|---|
| ![customer chat](docs/screens/customer-chat.png) | ![helper](docs/screens/helper.png) |

| About: problem and sponsors | Compared with existing tools | Architecture |
|---|---|---|
| ![about](docs/screens/about-hero.png) | ![comparison](docs/screens/about-comparison.png) | ![architecture](docs/screens/about-architecture.png) |

## For reviewers: verify the recovery in 5 minutes
1. `uv sync && cp .env.example .env` (add `OPENAI_API_KEY`; without it the agents use a deterministic stub and recovery still works), then `diagrid login` and `uv run python seed.py`.
2. Terminal A: `scripts/worker.sh`. Terminal B: `CASE=case-1042 scripts/demo.sh start` (sample input: `order-77`, both kills armed).
3. Before the kill, Terminal A shows `>>> STEP investigate DONE [run=case-1042 attempt=1]` and `file_carrier_claim DONE [... attempt=2]`. Then the worker dies during the scan wait (**Kill #1**).
4. Run `scripts/worker.sh` again: there is no new `investigate` line, and the same `case-1042` continues. It dies again mid-refund (**Kill #2**); restart once more.
5. `CASE=case-1042 scripts/demo.sh proof` → `outcome: refunded`, **1** refund at the provider, **1** `Refund` node, **1** notification, `issue_refund` attempt 2.

Same run before and after: the instance ID `case-1042` appears in every log line, at `GET /cases/case-1042` and in the Catalyst console (Workflows → `case-1042`). Or open `/ui` and press **Kill worker** yourself.

**Who benefits and why resume matters:** support teams can let an agent move money without risk of a double refund or a forgotten case. Customers get one outcome and one message. Engineering can deploy or crash at any time without losing in-flight cases or re-paying for LLM calls already made.

## Problem and result

**Who it's for:** e-commerce support teams. "My package never arrived" is the most common ticket. It is also one of the riskiest to automate, because resolving it touches three outside systems (carrier, warehouse, payments) and waits days for a carrier scan. If an automated agent crashes halfway, the customer can be refunded twice, or never refunded.

**What it does:** a customer reports a missing order. Two CrewAI agents and one Dapr workflow on **Diagrid Catalyst** take the case from start to finish:

1. **Investigator agent** reads the order, the carrier tracking, the warehouse and the customer's history in a **Relate** graph, then decides whether the package is likely lost.
2. The workflow **files a carrier claim**. The fake carrier API times out on the first call, and a retry policy succeeds on the second.
3. The workflow **waits durably** for a `carrier_scan` external event or a timer, whichever comes first.
4. **Resolution agent** uses the graph (the carrier's loss rate, the customer's past cases) and the stock level to choose `close`, `replace` or `refund`.
5. **Replace** = `reserve_stock` → `create_shipment`. SKU `OUT-1` shows one unit in stock, but its bin is empty at pick time, so the shipment raises `OutOfStock`. **Saga compensation** then undoes the earlier steps in reverse order (`release_stock`).
6. **Refund** goes through an idempotent payment API, and the customer is notified **exactly once**.

**Expected output** for `order-77`: `outcome: refunded`, 1 refund at the payment provider, 1 `Refund` node in the graph, 1 customer notification, and the warehouse stock back where it started, even when the worker is killed during the wait **and** again in the middle of the refund.

## UI

Open **http://localhost:8001/ui** while the worker runs. It's a modern glass control room with dark and light themes and a live
**3D parcel** (Three.js): it spins while the case runs, one orbiting marker lights up per completed step, it slumps and pulses red
when the worker is killed, and it glows green when the case closes. From the page you can
pick a store order or enter a **real tracking number**, arm the kills, open a case, and watch each
step, its attempt count, its tokens and the exactly-once counters update live. When the worker dies, the page shows
WORKER DOWN; after `scripts/worker.sh` it picks the same run up again.

![case-2001 after two kills](docs/ui-case-2001.png)

The **Customer chat** link (`/customer`) is the customer side: messages open real cases, and progress streams back live (screenshot above: order-77 from report to the $89 refund).

### Real-time: customer channel, EasyPost webhooks, live push
- **Customer channel** (`/customer`, phone-sized): a customer writes "my package never arrived" with an order or
  tracking number. The message is matched to an order, a durable case opens, and progress messages stream back as
  each workflow step completes (claim filed, decision, refund or replacement, final notice). The same handler serves
  SMS through a Twilio Messaging webhook: point a Twilio number at `POST /sms/twilio` (replies are TwiML).
- **EasyPost webhooks** (`POST /webhooks/easypost`): a `tracker.updated` event updates the graph and raises
  `carrier_scan` on every running case for that tracking number, so a real carrier update closes the case by itself.
  Signatures are checked with `EASYPOST_WEBHOOK_SECRET` (`X-Hmac-Signature: hmac-sha256-hex=…`); without a secret,
  only localhost is accepted. Expose it with `cloudflared tunnel --url http://localhost:8001` and register
  `<tunnel>/webhooks/easypost` in EasyPost. `POST /webhooks/easypost/replay?code=…` pushes a fresh EasyPost fetch
  through the same path when no tunnel is available.
- **Live push**: the dashboard streams case state over Server-Sent Events (`/cases/{id}/stream`) instead of polling,
  and `/events/stream` pops a toast for each webhook, customer message and newly opened case.

Verified: chat "EZ6000000006 never came" → case opened → claim filed → `tracker.updated` (delivered) webhook during
the wait → case closed as found → customer told "the carrier shows your package as delivered".

### Helper chatbot
The chat button (bottom right of `/ui` and `/about`) has eight **pinned questions** answered instantly in the browser, so they still work while the worker is down after a kill. One of them reads the live state of the case on screen. Free-form questions go to `POST /help/chat` (gpt-4o-mini, grounded in a fixed project brief plus that case state, cached per question).

### About page
Open `http://localhost:8001/about` for the problem statement, architecture diagram, workflow flowchart, kill-and-resume sequence, the exactly-once pattern and what each sponsor does here.

### Recorded real runs (replay) and the agent cache
`scripts/record_demo.py` runs four scenarios **for real** (Catalyst, CrewAI on gpt-4o-mini, EasyPost sandbox, GPT-4o
vision, worker killed and restarted by `scripts/worker_loop.sh`) and records every state the UI sees, once a second, into
[`app/static/demo/`](app/static/demo/):

| Recording | Case | Real result |
|---|---|---|
| `double-kill-refund` | order-77, killed during the wait and mid-refund (39 s of the 82 s run with the worker down) | refunded; refunds 1, Refund nodes 1, notifications 1; claim and refund at attempt 2 |
| `easypost-failure` | from the sample label photo → `EZ6000000006` (USPS, Dead Mail) | claim filed (retry), replacement shipped |
| `easypost-delivered` | `EZ4000000004` (USPS, Delivered) | not lost, no claim, closed |
| `carrier-scan` | order-78, `carrier_scan` event during the durable wait | closed as found |

Pick one in the UI's **Replay** control (or open `/ui?replay=double-kill-refund&speed=2`) to play it back exactly,
worker-down gaps included, with no network or LLM calls. Every agent answer is also cached in `data/agent_cache.json`;
with `AGENT_CACHE=true`, a live run on the same input reuses that recorded real answer (logged as `agent cache hit`)
instead of calling the LLM again.

### Label photo upload
In the *Label photo* tab, drop a photo or screenshot of a shipping label, packing slip or receipt (or click *Try the sample
USPS label*). `POST /orders/from-image` sends it to GPT-4o vision, which reads the tracking number, carrier, item, value and
customer and fills the form. You check the fields, then add the order: an OCR slip never becomes an order unreviewed.
On the sample label it returned `EZ6000000006 · USPS · Wireless headphones · $59 · Jordan Lee` (high confidence, 912 tokens).
GPT-4o-mini misread the same label as `EZ60000000006`, so the vision step uses GPT-4o (`VISION_MODEL` to change it).

## Real packages (EasyPost)

The investigator reads **real carrier tracking** through EasyPost's Trackers API ([`app/carrier.py`](app/carrier.py)):

- `EASYPOST_TEST_KEY` (EZTK…): EasyPost sandbox numbers `EZ1000000001` … `EZ7000000007` (pre-transit, in transit, delivered, returned, failure, unknown).
- `EASYPOST_PROD_KEY` (EZAK…): real USPS, UPS, FedEx and DHL tracking numbers. EasyPost charges per tracker in production.

In the UI's *Real tracking #* tab, the number is checked against the carrier and added to the graph as an order. A case
opened on it uses the live status: if the package is delivered or moving, the workflow skips the claim and closes the case. If
the status is `failure`, `return_to_sender` or `unknown`, or the last scan is 7+ days old, the workflow files a claim and waits.
*Re-check real carrier* polls EasyPost again and sends the result to the waiting workflow as the `carrier_scan` event.
Creating a tracker for the same number twice returns EasyPost's existing tracker, so this call is idempotent too.

Verified against EasyPost's sandbox: `EZ4000000004` (USPS, *Delivered, Charleston SC*) → not lost, no claim, case closed as `found`. `EZ6000000006` (USPS, *failure: Dead Mail, North Houston TX*) → likely lost, claim filed with retry, replacement shipped:

![EasyPost sandbox case, light theme](docs/ui-easypost-ez6-light.png)


**EasyPost's own tracking pages** for the two sandbox parcels the agents used (the `public_url` that EasyPost returns for each tracker):

| `EZ6000000006` (USPS · Dead Mail): treated as lost → claim → replacement | `EZ4000000004` (USPS · Delivered): not lost → closed, no claim |
|---|---|
| ![EasyPost tracking EZ6000000006](docs/screens/easypost-ez6-failure.png) | ![EasyPost tracking EZ4000000004](docs/screens/easypost-ez4-delivered.png) |

## Diagrid integration

- Orchestrator: [`app/workflow.py`](app/workflow.py). One workflow instance per case, and the **instance ID is the case ID** (`case-1042`).
- Activities: [`app/activities.py`](app/activities.py). All I/O (LLM calls, Relate writes, fake APIs) lives in activities. The orchestrator does no I/O, reads no clock and uses no randomness, because it is replayed.
- Runtime and client: [`app/main.py`](app/main.py). `WorkflowRuntime` and `DaprWorkflowClient` from `dapr-ext-workflow`, connected to Catalyst with `diagrid dev run -f dev.yaml`.
- What Catalyst handles: retry policies (carrier timeout), `when_any(wait_for_external_event, create_timer)`, compensation in `try/except`, and persisted history, which lets a killed worker resume.

**Recovered steps demonstrated:**

| Kill | Where | What resumes |
|---|---|---|
| #1 | During the **carrier-scan wait** (durable timer) | Same instance. `investigate` and `file_carrier_claim` are **not** re-run; the timer fires after the restart. |
| #2 | In the middle of **`issue_refund`**, after the payment provider has moved the money but before the worker hears back | `issue_refund` runs again (attempt 2) with the **same idempotency key**. The provider echoes the existing refund, so there is no second refund. |

## Run and recovery steps

### Prerequisites
- Python 3.12 or 3.13, [`uv`](https://docs.astral.sh/uv/), [Diagrid CLI](https://docs.diagrid.io/getting-started/install-cli), a free Diagrid account
- An OpenAI key for the CrewAI agents (`gpt-4o-mini`). Without one, the agents fall back to a deterministic stub that applies the same policy, so the durability demo still runs.

### Setup
```bash
uv sync
cp .env.example .env                 # put OPENAI_API_KEY in .env (gitignored)
diagrid login
diagrid project create lost-package --enable-managed-workflow --deploy-managed-kv --deploy-managed-pubsub --wait --use
uv run python seed.py                # 3 customers, 8 orders, 2 carriers, 3 past cases, stock
```

### Run, interrupt, restart
Terminal A (the worker):
```bash
scripts/worker.sh                    # = uv run diagrid dev run -f dev.yaml --approve
```
Wait for `Uvicorn running on http://0.0.0.0:8001`. The first request after startup can return 500 ("context canceled"); retry after about 30 s.

Terminal B (sample input: customer cu-1 reports `order-77` missing):
```bash
CASE=case-1042 scripts/demo.sh start
# = POST /cases/run {"id":"case-1042","order_id":"order-77","scan_wait_seconds":45,
#                    "kill_after_seconds":8,"kill_during_refund_seconds":3}
```
- **Kill #1** (automatic): 8 s after the claim is filed, while the workflow waits for the carrier scan, the worker calls `os._exit(1)`. Terminal A shows `>>> CRASH: killing worker 8s into 'wait'`.
- **Restart:** run `scripts/worker.sh` again, the same command. The log shows no `investigate` START line. The timer fires and the workflow moves on to `decide_resolution`.
- **Kill #2** (automatic): 3 s after the payment provider records the refund. Restart with `scripts/worker.sh` again.
- To kill by hand instead: `scripts/demo.sh kill`, or kill the process in Terminal A.

**Same run before and after:** the instance ID `case-1042` is in every log line (`[run=case-1042 attempt=n]`), at `GET /cases/case-1042`, and in the Catalyst console (catalyst.diagrid.io → project `lost-package` → Workflows → `case-1042`). Re-sending `POST /cases/run` with the same ID **attaches** to the run and never starts a second one (`scripts/demo.sh attach`).

Other paths:
```bash
CASE=case-2 ORDER=order-78 scripts/demo.sh start-nokill   # replace succeeds (WIDGET-2 in stock)
CASE=case-3 ORDER=order-79 scripts/demo.sh start-nokill; sleep 15; CASE=case-3 scripts/demo.sh scan   # carrier scan → close
```

### Proof
```bash
CASE=case-1042 scripts/demo.sh proof
```
Returns the graph proof query `MATCH (r:Refund) WHERE r.key STARTS WITH $case RETURN count(r)` (expected `1`), the payment provider's refunds for the case (expected 1), notifications sent (1), carrier claim API calls (2: the timeout, then the retry), and each step's attempt count and token count from the graph.

## Evidence

Demo video: **TODO: add link** (shows run ID `case-1042`-style instance, `investigate` completing before the kill, and `outcome: refunded` with 1 refund after recovery)

Verified run: **`case-1042`**, `order-77`, real CrewAI agents on `gpt-4o-mini`, worker killed twice. Full log: [`docs/case-1042-worker.log`](docs/case-1042-worker.log). Proof JSON: [`docs/proof-case-1042.json`](docs/proof-case-1042.json). Catalyst's own execution history for the instance (`diagrid workflow get case-1042 --id lost-package-resolver`): [`docs/catalyst-history-case-1042.yaml`](docs/catalyst-history-case-1042.yaml). It shows status `completed` and one `TaskScheduled` per activity; the engine re-dispatched `issue_refund` after Kill #2 without scheduling it a second time.

```
>>> STEP investigate START [run=case-1042 attempt=1]
>>> investigate: likely_lost=True — ... 10 days without further updates from the carrier ...
>>> STEP investigate DONE [run=case-1042 attempt=1] tokens=2512
>>> STEP file_carrier_claim FAILED [run=case-1042 attempt=1] CarrierTimeout: ParcelPigeon claims API timed out
>>> STEP file_carrier_claim START [run=case-1042 attempt=2]
>>> claim CLM-3DFC27CE filed with ParcelPigeon; waiting for carrier scan
>>> WORKFLOW [case-1042] waiting up to 45s for carrier scan
>>> CRASH: killing worker 8s into 'wait' [run=case-1042] (os._exit)            <- KILL #1
=============== RESTART #1 ===============
>>> WORKFLOW [case-1042] scan wait timed out           <- durable timer fired; investigate/claim NOT re-run
>>> STEP decide_resolution DONE [run=case-1042 attempt=1] tokens=1152
>>> decision: replace — The SKU is in stock and the customer has fewer than 2 past cases.
>>> STEP reserve_stock DONE [run=case-1042 attempt=1]
>>> STEP create_shipment FAILED [run=case-1042 attempt=1] OutOfStock: OUT-1: bin empty at pick time
>>> WORKFLOW [case-1042] replacement failed (TaskFailedError); compensating 1 step(s)
>>> COMPENSATE: reservation RSV-ED89E92F released
>>> STEP issue_refund START [run=case-1042 attempt=1]
>>> CRASH: killing worker 3s into 'refund' [run=case-1042] (os._exit)           <- KILL #2 (money already moved)
=============== RESTART #2 ===============
>>> STEP issue_refund START [run=case-1042 attempt=2]
>>> payment provider echoed existing refund RF-67D69992 for key case-1042:refund:order-77: no second refund
>>> NOTIFY cu-1: We've refunded $89.00 to your original payment method.
>>> STEP close_case DONE [run=case-1042 attempt=1]
```
Proof afterwards (`scripts/demo.sh proof`): `refund_nodes: 1`, payment provider refunds: **1** (`RF-67D69992`, $89.00), notifications sent: **1**, carrier claim API calls: 2, stock `OUT-1: 1` (reservation released). Step attempts: `investigate 1` (2512 tokens, spent once), `decide_resolution 1` (1152 tokens), `file_carrier_claim 2` (retry policy), `issue_refund 2` (re-run after the kill, de-duplicated by key), every other step 1.

**Tokens saved by durable resume:** without durable resume, each restart would start from the beginning and re-run `investigate` (2,512 tokens). Two restarts would have cost 2 × 2,512 = **5,024 extra tokens**, plus 1,152 more to re-run `decide_resolution` after Kill #2. The run spent 3,664 tokens in total.

### What was retried
- `file_carrier_claim`: the fake carrier times out on the first call for each key; the Dapr `RetryPolicy` (2 s, ×2 backoff, 3 attempts) succeeds on attempt 2.
- `issue_refund`: re-run by the engine after Kill #2, because the activity never reported completion.
- Nothing that had completed before a kill was re-run. Every step's attempt count is stored in the graph (`(:Case)-[:HAS_STEP]->(:Step {attempt})`), so the counts survive the kill.

### How repeated external actions are handled
Activities run **at least once**, so every side effect goes through one guard ([`app/graph.py`](app/graph.py) `guard_begin` / `guard_finish`):

1. Key = `<case>:<action>:<target>`, e.g. `case-1042:refund:order-77`.
2. `MERGE (r:Refund {key:$key}) ON CREATE SET r.done=false`. If `done` is true, return the stored result and do nothing else.
3. Call the external API **with the same key**. The fake provider ([`app/fakes.py`](app/fakes.py)) stores its records outside the worker's memory, the way a real provider does, and **echoes** the original result for a key it has already seen.
4. `SET r.done=true`.

This is applied to the carrier claim, the stock reservation, the shipment, the refund and the customer notification. Compensations (`release_stock`, `cancel_shipment`) are also safe to repeat.

### Tokens and tracing (Nasiko)
Tracing is on with `ENABLE_TRACING=true`. Spans go over OTLP/HTTP to self-hosted Nasiko (`localhost:4318`; UI `localhost:8080`,
traces in its Tempo at `localhost:3200`). OpenInference instruments CrewAI and OpenAI, and each activity has a manual span
with `run.id`, `step.name`, `process.attempt` and `llm.token_count.total`. Each step logs its trace ID (`>>> TRACE ...`).

Dapr carries the W3C trace context through the workflow, so **the whole case is one trace across both kills**.
For `case-2001` (log: [`docs/case-2001-worker-traced.log`](docs/case-2001-worker-traced.log), trace export:
[`docs/nasiko-trace-case-2001.json`](docs/nasiko-trace-case-2001.json)), trace `ab8299fec77da3cfd61cf3f2c1d202c0` has 60 spans:
the CrewAI crews, each tool call and each `ChatCompletion` with its tokens. It has exactly **one** `activity.investigate` span (2,731 tokens),
two `file_carrier_claim` spans (attempts 1 and 2), and two `issue_refund` spans (before Kill #2, then attempt 2 after). After
the restarts there are no investigator LLM spans: the 2,731 investigation tokens were spent once, not three times.

Token counts are also written per step to the graph (`Step.tokens`) and the log, so the evidence doesn't depend on a trace backend.

## Graph model (Relate, embedded, `data/support.rl`)
```
(:Customer {id})-[:PLACED]->(:Order {id, value, sku})-[:SHIPPED_AS]->(:Shipment {id, status, last_scan})-[:CARRIED_BY]->(:Carrier {name})
(:Case {id, status, outcome})-[:ABOUT]->(:Order)
(:Case)-[:HAS_STEP]->(:Step {key, name, status, attempt, tokens})
(:Case)-[:RESOLVED_BY]->(:Refund|:Reservation|:Replacement {key, done, result})
(:Case)-[:FILED]->(:Claim {key, status})-[:FILED_WITH]->(:Carrier)
(:Case)-[:NOTIFIED]->(:Notification {key, done})
```
Relate connections are thread-affine, so the worker keeps a single connection on one dedicated thread and every activity sends its Cypher to that thread.

## Dependencies and access
- **Pre-existing, credited:** the workflow runtime/client wiring, the `diagrid dev run` YAML and the crash-test pattern (`os._exit(1)`, caller-owned instance IDs, attach on re-send) are adapted from [diagridio/catalyst-quickstarts](https://github.com/diagridio/catalyst-quickstarts) (`workflow/python`, `agents/crewai`).
- **Built today:** everything else, including the customer chat/SMS channel, EasyPost webhooks, live push (SSE), replay recordings, label-photo reading, helper chatbot, About page, the lost-package workflow, the saga, the two CrewAI agents and their tools, the Relate graph model, seed and idempotency guard, the fake carrier, warehouse and payment systems, the two-point kill injection, the proof endpoint, and this README.
- **Services:** Diagrid Catalyst (managed workflow), OpenAI (`gpt-4o-mini`), Relate (`relate-db`, embedded, no server), Nasiko (self-hosted via `docker compose up -d`; on Docker without BuildKit, install the `buildx` plugin first), EasyPost (real carrier tracking). Claims, warehouse and payments are local fakes.
- **Optional:** Nasiko tracing (`ENABLE_TRACING`), EasyPost (`EASYPOST_TEST_KEY`), EasyPost webhooks from outside (`EASYPOST_WEBHOOK_SECRET` + a tunnel), Twilio SMS (point a number at `/sms/twilio`). None is needed to reproduce the recovery.
- **No secrets in the repo:** `.env` is gitignored; logs, screenshots and traces were scrubbed of keys and local paths.
