// The task owns the input. A new snapshot must not replace a message that the owner is typing.
let providers = [], channel = null;
const providerNames = { claude: "Claude", codex: "Codex" };
const TURN_KINDS = { lead: " · Orchestrator", event: " · Orchestrator", work: " · Work agent", review: " · Independent check" };
// The owner did not write these. An agent or the program started the turn.
const NOT_OWNER = { event: "Event: ", work: "Order: ", review: "Order: " };
const conversations = new Map();
// A new task gets an orchestrator when Claude is there. The bot makes the same decision in live.py.
const isLed = task => Boolean(task.live ? task.live.lead : task.state === "draft" && providers.includes("claude"));
const usesAgent = task => Boolean(task.live || app && providers.length && task.state === "draft");
function conversationFor(task) {
  if (!conversations.has(task.number)) {
    const box = el("textarea", { rows: "2", maxlength: "12000", "aria-label": "Message the agent" });
    const log = el("div", { class: "turns", role: "log", "aria-label": "Task conversation", tabindex: "0" });
    const status = el("small", { class: "muted", role: "status" });
    conversations.set(task.number, { box, log, status, nodes: new Map(), provider: task.live?.provider || providers[0] });
  }
  return conversations.get(task.number);
}
function showTurns(view, turns) {
  const log = view.log, follow = log.scrollHeight - log.scrollTop - log.clientHeight < 54;
  for (const turn of turns) {
    let node = view.nodes.get(turn.id);
    if (!node) {
      const reply = el("div", { class: "agent-text" });
      const state = el("small", { class: "muted" });
      const item = el("article", null, el("p", { class: NOT_OWNER[turn.kind] ? "muted" : "owner-text" }, (NOT_OWNER[turn.kind] || "") + turn.message),
        el("div", { class: "row" }, icon("bot"), el("strong", null, providerNames[turn.provider],
          TURN_KINDS[turn.kind] || ""), state), reply);
      node = { item, state, reply };
      log.append(item);
      view.nodes.set(turn.id, node);
    }
    node.state.textContent = turn.state === "done" ? "" : turn.activity || turn.state;
    node.reply.textContent = turn.answer;
    node.state.className = ["failed", "stopped", "interrupted", "cancelled"].includes(turn.state) ? "warn" : "muted";
  }
  if (follow) log.scrollTop = log.scrollHeight;
}
function selectStream(task) {
  const number = task?.number && !task.kind && (task.live || usesAgent(task)) ? task.number : 0;
  if (number === channel?.number) return;
  channel?.abort();
  channel = null;
  if (!number || typeof streamTurns !== "function") return;
  const view = conversationFor(task), controller = new AbortController();
  channel = Object.assign(controller, { number });
  const listen = async () => {
    try {
      await streamTurns(number, controller.signal, turns => {
        if (controller.signal.aborted) return;
        view.status.textContent = "";
        showTurns(view, turns);
      });
    } catch {
      // Retry with a fresh snapshot. No command is sent on reconnect.
    }
    if (!controller.signal.aborted) {
      view.status.textContent = "Reconnecting to the conversation…";
      setTimeout(() => { if (!controller.signal.aborted) listen(); }, 1500);
    }
  };
  listen();
}
function agentPanel(task) {
  const live = task.live, view = conversationFor(task), { box, log, status } = view;
  const closed = task.column === "closed";
  const moving = !live && task.state === "working", led = isLed(task);
  const busy = live?.busy, reviewing = busy && live.busy_kind === "review";
  const pending = orders.get(task.id)?.waits;
  if (busy || live?.lead || !providers.includes(view.provider)) view.provider = live?.provider || providers[0];
  const provider = view.provider, label = providerNames[provider] || "Agent";
  const select = el("select", { "aria-label": led ? "Work agent" : "Task agent" }, providers.map(name =>
    el("option", { value: name }, providerNames[name])));
  select.value = provider;
  select.disabled = busy || live?.lead || pending || !botRuns;
  select.onchange = () => { view.provider = select.value; redraw(); };
  const send = (action, ask = "", note = "", field = null) =>
    give(task, "agent_" + action, task.number, { provider, ask: String(ask), note, box: field });
  const button = (text, click, primary = false) => {
    const b = el("button", { type: "button", class: primary ? "button next" : "button", onclick: click }, text);
    b.disabled = !botRuns || pending || !provider;
    return b;
  };
  const change = live && live.stage !== "intake" && provider !== live.provider;
  const actions = [];
  const plan = () => send("plan", live?.turn || "");
  // The owner decides about each test in a browser. Only Claude has the tools for it.
  const browserCheck = () => provider === "claude" ? button("Check in a browser", () => send("review", "browser")) : null;
  let hint = "Discuss the request before you start a plan. The agent does not change files.";
  if (closed) hint = "Conversation history";
  else if (led && busy) {
    hint = "Your message does not stop the work. The orchestrator reads it after this turn.";
    actions.push(button("Stop", () => send("stop", live.turn)));
  } else if (led && !live) {
    hint = "One orchestrator leads the work and check agents of this task. It shows you a plan before a file changes.";
    if (!many(task.draft?.missing).length) actions.push(button("Start", plan, true));
  } else if (led) {
    hint = live.waits || "Write the next step here, for example \"commit and deploy\". A push asks you first.";
    if (live.plan) actions.push(button("Approve the plan", () => send("approve", live.plan), true));
  }
  else if (moving || change) {
    hint = "Start a new read-only plan. Review it before the new agent can edit files.";
    actions.push(button("Plan with " + label, plan, true));
  } else if (busy) {
    hint = reviewing ? "A separate session checks the work. Messages to the author wait until it finishes." : "New messages wait for this turn to finish.";
    actions.push(button("Stop", () => send("stop", live.turn)));
  } else if (!live || live.stage === "intake") {
    if (!many(task.draft?.missing).length) actions.push(button("Start plan", plan, true));
  } else if (live.stage === "plan") {
    hint = "The agent does not change files before you approve. Send feedback below to change the plan.";
    if (live.plan) actions.push(button("Approve and start work", () => send("approve", live.plan), true));
    else actions.push(button("Start plan", plan, true));
  } else if (task.verify) {
    hint = "Write the next step here, for example \"commit and push\". A push asks you first. If the files change, this check is removed.";
    actions.push(button("Request changes", () => requestChanges(task), task.verify.state === "failed"),
      button("Run check again", () => send("review"), task.verify.state === "error"), browserCheck());
  } else {
    hint = "The agent can work on the project. A push asks you first. Start a separate check when the work is ready.";
    actions.push(button("Start check", () => send("review"), true), browserCheck());
  }
  if (live?.error && !led && !busy && !closed && !change && live.stage === "code") {
    actions.push(button("New plan", plan));
  }
  const input = !closed && !moving && !change && app;
  box.placeholder = busy ? led ? "Message the orchestrator" : "Add a message to the queue" : "Message " + (led ? "the orchestrator" : label) + " about " + task.id;
  const submit = button(busy ? "Queue message" : "Send", () => {
    if (box.value.trim()) send("chat", "", box.value.trim(), box);
  });
  box.readOnly = Boolean(pending);
  const ready = () => { submit.disabled = !botRuns || pending || !provider || !box.value.trim(); };
  box.oninput = ready;
  ready();
  box.onkeydown = event => {
    if (event.key === "Enter" && !event.shiftKey && !event.isComposing) { event.preventDefault(); submit.click(); }
  };
  return el("section", { class: "conversation", "aria-label": "Task agent" },
    el("div", { class: "row" }, el("strong", null, closed ? "Conversation" : led ? "Orchestrator" : "Task agent"),
      led && !closed && app && providers.length > 1 ? el("small", { class: "muted" }, "Work agent") : null,
      !closed && app ? select : null, status),
    log, app ? el("div", { class: "row" }, actions) : null,
    app && !closed ? el("p", { class: "muted" }, hint) : null,
    input ? el("div", { class: "agent-input" }, box, submit) : null);
}
