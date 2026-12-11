// In-app helper chatbot. Pinned questions answer instantly in the browser (they work even while the
// worker is down); free-form questions go to POST /help/chat, grounded in the live case.
(() => {
  const PINNED = [
    ["What does this app do?", `Resolves a **"my package never arrived"** ticket end to end: an agent investigates, files a carrier claim, waits for the carrier, then **closes, replaces or refunds**. It runs as a durable workflow on **Diagrid Catalyst**, so killing the worker mid-case doesn't lose the case.`],
    ["How do I run the crash demo?", `1. Pick **order-77** and keep both kill switches on.\n2. Press **Start case**. The worker dies during the scan wait (**Kill #1**).\n3. Restart it with \`scripts/worker.sh\`. The same case resumes; Investigate shows **attempt 1** (not re-run).\n4. It dies again mid-refund (**Kill #2**). Restart once more.\n5. Proof counters read **1 refund · 1 Refund node · 1 notification**.\n\nNo time? Use **Replay → double kill refund** in the top bar.`],
    ["Why is the refund only issued once?", `Every side effect carries a key like \`case-1042:refund:order-77\`. Before acting, the graph runs \`MERGE (r:Refund {key}) ON CREATE SET r.done=false\`; if it's already done, the stored result is returned. The payment provider also remembers keys, so a retry after Kill #2 gets the **original refund echoed back** instead of a second one.`],
    ["What happens when the worker is killed?", `The process exits instantly (\`os._exit\`). Workflow history and the durable timer live in **Catalyst**, not in the process. On restart, Catalyst **replays** the orchestrator from history: finished steps return their recorded results (no new LLM tokens), and the step that was cut off runs again as **attempt 2**.`],
    ["What does each sponsor do?", `**Diagrid Catalyst**: durable workflow, timers, events, retries, state.\n**CrewAI**: the Investigator and Resolution agents.\n**Relate by Neo4j**: embedded graph for history, carrier loss rates, step attempts and idempotency keys.\n**Nasiko**: traces and token counts, with one trace per case across kills.\n**EasyPost**: real carrier tracking. **OpenAI**: gpt-4o-mini agents and gpt-4o label reading.`],
    ["How is this better than existing tools?", `Helpdesk macros need a person to follow up days later. Chatbots mostly answer and hand off. Claims apps only pay out by fixed rules. Agents in one process lose everything on a crash. This combines **agent judgment** with **durable, exactly-once execution**: it waits for days, survives crashes, undoes partial work and refunds exactly once. See [/about](/about).`],
    ["How does the label photo work?", `Open **New case → Label photo**, drop a photo of a shipping label (or press **Use sample label**). **GPT-4o** vision reads the tracking number, carrier, item, value and customer into the form for you to check, then the order is created and **EasyPost** fetches real tracking.`],
    ["What's happening in my current case?", null],
  ];
  const css = `
  #lprh-btn{position:fixed;right:22px;bottom:22px;z-index:60;width:58px;height:58px;border-radius:50%;border:0;cursor:pointer;
    background:var(--grad,linear-gradient(135deg,#7c5cff,#22d3ee));color:#fff;box-shadow:0 14px 40px -10px rgba(124,92,255,.7);display:grid;place-items:center;transition:transform .2s}
  #lprh-btn:hover{transform:translateY(-2px) scale(1.04)}
  #lprh{position:fixed;right:22px;bottom:92px;z-index:60;width:390px;max-width:calc(100vw - 28px);height:560px;max-height:calc(100vh - 120px);display:none;flex-direction:column;
    border-radius:20px;border:1px solid var(--stroke2,rgba(255,255,255,.16));background:color-mix(in srgb,var(--bg,#070a13) 88%,transparent);backdrop-filter:blur(22px);
    box-shadow:0 30px 80px -20px rgba(0,0,0,.6);overflow:hidden;font:14px/1.55 Inter,system-ui,sans-serif;color:var(--text,#e8ecf6)}
  #lprh.open{display:flex;animation:lprhIn .18s ease-out}
  @keyframes lprhIn{from{opacity:0;transform:translateY(10px)}to{opacity:1;transform:none}}
  #lprh header{display:flex;align-items:center;gap:10px;padding:14px 16px;border-bottom:1px solid var(--stroke,rgba(255,255,255,.09))}
  #lprh header .av{width:32px;height:32px;border-radius:10px;background:var(--grad,linear-gradient(135deg,#7c5cff,#22d3ee));display:grid;place-items:center}
  #lprh header b{display:block;font-size:14px}#lprh header span{font-size:12px;color:var(--muted,#8a93a8)}
  #lprh header button{margin-left:auto;background:none;border:0;color:var(--muted,#8a93a8);font-size:20px;cursor:pointer}
  #lprh .msgs{flex:1;overflow-y:auto;padding:14px 14px 6px;display:flex;flex-direction:column;gap:10px}
  #lprh .m{max-width:88%;padding:9px 12px;border-radius:14px;white-space:pre-wrap;word-wrap:break-word}
  #lprh .m.bot{background:var(--glass2,rgba(255,255,255,.07));border:1px solid var(--stroke,rgba(255,255,255,.09));border-top-left-radius:4px}
  #lprh .m.me{align-self:flex-end;background:var(--grad,linear-gradient(135deg,#7c5cff,#22d3ee));color:#fff;border-top-right-radius:4px}
  #lprh .m code{font-family:"JetBrains Mono",monospace;font-size:12px;background:rgba(127,127,127,.18);padding:1px 5px;border-radius:5px}
  #lprh .m a{color:var(--a2,#22d3ee)}
  #lprh .meta{font-size:11px;color:var(--dim,#5b6479);margin-top:-6px}
  #lprh .pins{padding:8px 12px 4px;border-top:1px solid var(--stroke,rgba(255,255,255,.09))}
  #lprh .pins .h{font-size:10px;font-weight:700;letter-spacing:.12em;text-transform:uppercase;color:var(--muted,#8a93a8);margin:2px 2px 6px}
  #lprh .chips{display:flex;flex-wrap:wrap;gap:6px;max-height:76px;overflow-y:auto;padding-bottom:6px;scrollbar-width:thin}
  #lprh .chip{flex:none;padding:6px 10px;border-radius:999px;border:1px solid var(--stroke2,rgba(255,255,255,.16));background:var(--glass,rgba(255,255,255,.045));
    color:var(--text,#e8ecf6);font-size:12px;cursor:pointer;white-space:nowrap}
  #lprh .chip:hover{border-color:var(--a1,#7c5cff)}
  #lprh form{display:flex;gap:8px;padding:10px 12px 12px}
  #lprh input{flex:1;padding:10px 12px;border-radius:12px;border:1px solid var(--stroke2,rgba(255,255,255,.16));background:var(--field,rgba(255,255,255,.04));color:var(--text,#e8ecf6);font:inherit;outline:none}
  #lprh input:focus{border-color:var(--a1,#7c5cff)}
  #lprh form button{padding:0 14px;border-radius:12px;border:0;background:var(--grad,linear-gradient(135deg,#7c5cff,#22d3ee));color:#fff;font-weight:600;cursor:pointer}
  #lprh .typing{display:inline-flex;gap:4px}#lprh .typing i{width:6px;height:6px;border-radius:50%;background:var(--muted,#8a93a8);animation:lprhDot 1s infinite}
  #lprh .typing i:nth-child(2){animation-delay:.15s}#lprh .typing i:nth-child(3){animation-delay:.3s}
  @keyframes lprhDot{0%,100%{opacity:.3}50%{opacity:1}}`;
  document.head.insertAdjacentHTML("beforeend", `<style>${css}</style>`);
  document.body.insertAdjacentHTML("beforeend", `
  <button id="lprh-btn" title="Ask the helper" aria-label="Open helper"><svg width="26" height="26" viewBox="0 0 24 24" fill="none" stroke="#fff" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 12a8 8 0 0 1-11.6 7.1L4 20l1-4.6A8 8 0 1 1 21 12z"/><path d="M9.5 9.5a2.5 2.5 0 0 1 4.6 1.3c0 1.7-2.1 2-2.1 3.2M12 17h.01"/></svg></button>
  <div id="lprh" role="dialog" aria-label="Helper">
    <header><div class="av"><svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="#fff" stroke-width="2" stroke-linejoin="round"><path d="M12 2 3 7v10l9 5 9-5V7z"/><path d="m3 7 9 5 9-5M12 12v10"/></svg></div>
      <div><b>Resolver helper</b><span>Ask about the app, the demo or your case</span></div><button aria-label="Close">×</button></header>
    <div class="msgs"></div>
    <div class="pins"><div class="h">📌 Pinned questions</div><div class="chips"></div></div>
    <form><input placeholder="Ask anything…" maxlength="500" autocomplete="off"><button>Send</button></form>
  </div>`);
  const $ = s => document.querySelector(s), box = $("#lprh"), msgs = $("#lprh .msgs"), input = $("#lprh input");
  const esc = s => String(s).replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const md = s => esc(s).replace(/`([^`]+)`/g, "<code>$1</code>").replace(/\*\*([^*]+)\*\*/g, "<b>$1</b>")
    .replace(/\[([^\]]+)\]\((\/[^)\s]*)\)/g, '<a href="$2">$1</a>');
  function add(who, text, meta) {
    const d = document.createElement("div"); d.className = "m " + who; d.innerHTML = who === "bot" ? md(text) : esc(text); msgs.appendChild(d);
    if (meta) { const m = document.createElement("div"); m.className = "meta"; m.textContent = meta; msgs.appendChild(m); }
    msgs.scrollTop = msgs.scrollHeight; return d;
  }
  const caseId = () => (window.lprCurrentCase && window.lprCurrentCase()) || new URLSearchParams(location.search).get("case") || localStorage.getItem("lpr.case");
  async function caseState() {
    const id = caseId(); if (!id) return null;
    try {
      const [st, p] = await Promise.all([fetch(`/cases/${id}`).then(r => r.json()), fetch(`/cases/${id}/proof`).then(r => r.json())]);
      return { id, status: st.status, step: st.step, outcome: st.output && st.output.outcome, decision: p.case && p.case.decision,
        decision_reason: p.case && p.case.decision_reason, likely_lost: p.case && p.case.likely_lost,
        steps: (p.steps || []).map(s => `${s.name} attempt ${s.attempt} ${s.status}${s.error ? " (" + s.error.slice(0, 80) + ")" : ""}`),
        refunds_at_provider: (p.payment_provider_refunds || []).length, refund_nodes: p.refund_nodes, notifications: (p.notifications_sent || []).length };
    } catch (e) { return { id, error: "worker unreachable (it may be down after a kill)" }; }
  }
  function describe(s) {
    if (!s) return "No case selected yet. Start one from **New case**, or pick one under **Recent cases**.";
    if (s.error) return `Case \`${s.id}\`: the worker isn't answering right now, probably because it was just killed. Its state is safe in **Catalyst**. Restart with \`scripts/worker.sh\` and it resumes where it stopped.`;
    const last = s.steps.length ? s.steps[s.steps.length - 1] : "none yet";
    return `Case \`${s.id}\` is **${s.status}**${s.status === "RUNNING" ? ` (now: ${s.step})` : ""}.` +
      (s.outcome ? ` Outcome: **${s.outcome}**.` : "") + (s.decision ? `\nDecision: **${s.decision}**: ${s.decision_reason}` : "") +
      `\nSteps run: ${s.steps.length} · last: ${last}` + `\nProof: ${s.refunds_at_provider} refund(s) at provider · ${s.refund_nodes} Refund node(s) · ${s.notifications} notification(s).`;
  }
  async function ask(q, pinned) {
    add("me", q);
    if (pinned !== undefined) {
      if (pinned === null) { const t = add("bot", "…"); t.innerHTML = md(describe(await caseState())); return; }
      add("bot", pinned, "pinned answer"); return;
    }
    const t = add("bot", ""); t.innerHTML = '<span class="typing"><i></i><i></i><i></i></span>';
    try {
      const r = await fetch("/help/chat", { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ question: q, case: await caseState() }) });
      if (!r.ok) throw new Error(r.status);
      const j = await r.json(); t.innerHTML = md(j.answer);
      const m = document.createElement("div"); m.className = "meta"; m.textContent = j.cached ? "cached answer" : `gpt-4o-mini · ${j.tokens} tokens`; t.after(m);
    } catch (e) { t.innerHTML = md("I can't reach the worker right now (it may be down after a kill). The **pinned questions** below still work."); }
    msgs.scrollTop = msgs.scrollHeight;
  }
  $("#lprh .chips").innerHTML = PINNED.map((p, i) => `<button class="chip" data-i="${i}">${esc(p[0])}</button>`).join("");
  $("#lprh .chips").onclick = e => { const b = e.target.closest(".chip"); if (b) { const p = PINNED[+b.dataset.i]; ask(p[0], p[1]); } };
  $("#lprh form").onsubmit = e => { e.preventDefault(); const q = input.value.trim(); if (q) { input.value = ""; ask(q); } };
  let greeted = false;
  const toggle = open => { box.classList.toggle("open", open); if (open) { input.focus(); if (!greeted) { greeted = true; add("bot", "Hi! I can explain the app, walk you through the crash demo, or tell you what your current case is doing. Tap a **pinned question** or type your own."); } } };
  $("#lprh-btn").onclick = () => toggle(!box.classList.contains("open"));
  $("#lprh header button").onclick = () => toggle(false);
  document.addEventListener("keydown", e => { if (e.key === "Escape") toggle(false); });
  if (new URLSearchParams(location.search).get("help")) toggle(true);
})();
