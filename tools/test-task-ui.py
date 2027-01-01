"""Exercise the task page with test data. Use Edge or Chrome in a temporary profile. No agent runs.

The variable MATRICIS_TEST_BROWSER can name a different Chromium browser."""
import os
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
UI = ROOT / "crates/matricisd/ui"
MOCK = """
const sent = [];
window.ipc = {postMessage: line => sent.push(JSON.parse(line))};
const sample = {id: "T-0003", number: 14, title: "The clock does not show the date", repo: "Clock",
  changed: 1800000000, type: "investigate", size: "small", column: "waiting", state: "draft",
  draft: {what: "Show the date on the clock.", done_when: ["The date is visible."]}};
const data = {available: true, tasks: [sample], bot: {state: "running", repos: ["Clock"], replies: []}};
async function get(path) {
  if (path.endsWith("/state")) return {recording: {}, overlaps: [], sessions: 0};
  return path.endsWith("/tasks") ? data : sample;
}
"""
RUN = """
async function exercise() {
  const find = label => [...document.querySelectorAll("button")].find(b => b.textContent === label && b.getClientRects().length);
  const expect = (ok, why) => { if (!ok) throw Error(why); };
  const click = label => {
    const b = find(label);
    expect(b && !b.disabled, label);
    b.click();
  };
  const show = async change => {
    Object.assign(sample, change);
    await poll();
    expect(message.hidden, message.textContent);
    expect(panel.scrollWidth <= panel.clientWidth, "Horizontal scroll");
  };
  const action = (label, name) => {
    click(label);
    const order = sent.at(-1);
    expect(order.do === name && order.task === sample.id, "Wrong order from " + label);
    window.orderStopped(order.id);
  };
  await show({});
  click("New request");
  dialog.querySelector('[name="kind"][value=""]').click();
  click("Create draft");
  expect(dialog.open && !sent.length, "Empty request");
  requestText.value = "The date is missing.";
  click("Create draft");
  expect(sent[0]?.do === "add" && sent[0].repo === "Clock", "One repository " + JSON.stringify(sent));
  window.orderStopped(sent[0].id);
  action("Start plan", "open");
  await show({state: "working", session: {state: "plan", stage: "plan", ask: {id: "p", kind: "plan", text: "Show the date."}}});
  expect(!find("Done") && !find("Start check"), "Plan");
  action("Approve", "allow");
  const idle = {state: "waits", stage: "code", at: sample.changed};
  await show({session: idle, can_check: true, note: "No work record. You can start an independent check."});
  expect(!panel.innerText.includes("Ask for update") && !find("Push"), "Missing report");
  action("Check", "check");
  click("Start check");
  expect(sent.at(-1).number === 14 && find("Start check").disabled && find("Check").disabled, "Duplicate check");
  window.orderStopped(sent.at(-1).id);
  await show({verify: {state: "runs", manual: true}, can_check: false, column: "working"});
  expect(!find("Done") && !find("Push") && panel.querySelector("[aria-current]").innerText.startsWith("Check"), "Running");
  for (const state of ["failed", "error", "passed"]) {
    await show({verify: {state, session: "v1", manual: true, items: [{result: "cannot tell", text: "Date"}]}, can_check: true, column: "waiting"});
    expect(find("Request changes") && !find("Request changes").disabled, "Change " + state);
    expect(!find("Push") && !find("Done").classList.contains("next"), state);
    action("Run check again", "check");
  }
  click("Request changes");
  changeText.value = "  ";
  click("Send changes");
  expect(revision.open, "Empty change");
  changeText.value = "Use UTC";
  click("Send changes");
  const change = sent.at(-1);
  expect(change.do === "revise" && change.number === 14 && change.ask === "v1" && change.note === "Use UTC", "Change order");
  expect(find("Request changes").disabled, "Duplicate change");
  window.orderStopped(change.id);
  click("Request changes");
  expect(changeText.value === "Use UTC", "Keep the note");
  click("Cancel");
  await show({verify: null, draft: {...sample.draft, previous_check: sample.verify, change_request: "Use UTC"}});
  expect(panel.querySelector("[aria-current]").innerText.startsWith("Work") && !find("Request changes"), "Return to Work");
  expect(panel.textContent.includes("Use UTC") && panel.textContent.includes("Previous check"), "Review changes");
  action("Start check", "check");
  const report = {...idle, ask: {id: "r", kind: "report", text: "I fixed the clock."}};
  await show({session: report, verify: {state: "passed", commits: 1}, can_check: false});
  expect(find("Request changes"), "Change before push");
  action("Push", "say");
  await show({session: {...idle, state: "asks", ask: {id: "a", kind: "permission", text: "git push"}}, verify: {state: "runs"}});
  expect(find("Allow").disabled && !find("Done"), "Push during a check");
  await show({session: report, verify: {state: "passed", commits: 0, waits: [{what: "Set the date"}]}});
  action("Ask for update", "say");
  await show({verify: {state: "passed", commits: 0, waits: []}});
  expect(find("Done").classList.contains("next") && !find("Push"), "Ready to close");
  action("Done", "done");
  await show({state: "done", column: "closed", session: null, draft: {...sample.draft, session: "s"}});
  expect(!find("Done") && panel.querySelectorAll(".steps .done").length === 5, "Closed");
  action("Open again", "open");
  data.bot.providers = ["claude", "codex"];
  await show({state: "draft", column: "waiting", draft: {what: "Clock", missing: []}, verify: null, can_check: false});
  const select = panel.querySelector("[aria-label='Task agent'] select");
  select.value = "codex";
  select.dispatchEvent(new Event("change"));
  const view = conversationFor(sample);
  view.box.value = "What is the scope?";
  view.box.dispatchEvent(new Event("input"));
  action("Send", "agent_chat");
  expect(sent.at(-1).provider === "codex", "Provider");
  action("Start", "agent_plan");
  // The orchestrator selects the steps. The owner approves, writes, stops and closes.
  const led = {stage: "plan", provider: "codex", busy: true, busy_kind: "lead", turn: 30, lead: {steps: 0}, waits: ""};
  const noStages = why => { for (const label of ["Start check", "Run check again", "Request changes", "Check in a browser", "Start plan", "New plan"]) expect(!find(label), why + ": " + label); };
  await show({live: led, state: "working", column: "working"});
  expect(select.isConnected === false && panel.querySelector("[aria-label='Work agent']").disabled, "The work agent is fixed");
  action("Stop", "agent_stop");
  view.box.value = "commit and deploy";
  view.box.dispatchEvent(new Event("input"));
  action("Queue message", "agent_chat");
  expect(sent.at(-1).note === "commit and deploy", "A message during the work");
  await show({live: {...led, busy: false, plan: 30, waits: "Approve the plan."}, column: "waiting"});
  noStages("Plan");
  expect(panel.textContent.includes("Approve the plan."), "What the task waits for");
  action("Approve the plan", "agent_approve");
  expect(sent.at(-1).ask === "30", "Plan of the orchestrator");
  for (const state of ["passed", "failed", "error"]) {
    await show({live: {...led, stage: "code", busy: false}, verify: {state, manual: true, session: "31", summary: "Date."}});
    noStages(state);
    expect(find("Done") && find("Send") && panel.textContent.includes("Date."), "Result " + state);
  }
  await show({live: {...led, stage: "code", busy: false, error: "Stopped."}, verify: null});
  noStages("Error");
  showTurns(view, [{id: 31, message: "Look at the zone.", provider: "claude", kind: "review", answer: "PASS", state: "done"}]);
  expect(view.log.textContent.includes("Independent check"), "Who speaks");
  data.bot.providers = ["codex"];
  await show({live: null, state: "draft"});
  action("Start plan", "agent_plan");
  const live = {stage: "plan", provider: "codex", busy: true, busy_kind: "plan", turn: 21};
  await show({live, state: "working", column: "working"});
  showTurns(view, [{id: 21, message: "Plan", provider: "codex", answer: "<img>Partial", state: "running"}]);
  expect(view.log.innerText.includes("<img>Partial") && !view.log.querySelector("img"), "Stream as text");
  action("Queue message", "agent_chat");
  action("Stop", "agent_stop");
  expect(!find("Done"), "No close during work");
  await show({session: {state: "asks", stage: "code", ask: {id: "g", kind: "permission", tool: "Bash", text: "git push origin main"}}, column: "waiting"});
  expect(panel.textContent.includes("git push origin main"), "Permission in a conversation");
  action("Allow", "allow");
  await show({session: null, column: "working"});
  await show({live: {...live, busy: false, plan: 21}, column: "waiting"});
  action("Approve and start work", "agent_approve");
  expect(sent.at(-1).ask === "21", "Plan ID");
  await show({live: {...live, stage: "code", busy: false}, can_check: true});
  expect(!find("Check in a browser"), "Codex has no browser");
  action("Start check", "agent_review");
  expect(!sent.at(-1).ask, "A normal check uses no browser");
  await show({live: {...live, provider: "claude", stage: "code", busy: false}});
  view.provider = "claude";
  redraw();
  action("Check in a browser", "agent_review");
  expect(sent.at(-1).ask === "browser", "Browser on request");
  view.provider = "codex";
  await show({live: {...live, stage: "code", busy: false}});
  await show({verify: {state: "failed", manual: true, session: "23", summary: "Date missing."}});
  click("Request changes");
  changeText.value = "Add a date";
  action("Send changes", "agent_change");
  expect(sent.at(-1).ask === "23" && sent.at(-1).provider === "codex", "Return to author");
  await show({state: "done", column: "closed"});
  expect(!find("Send") && panel.textContent.includes("Partial"), "Read history");
  action("Reopen", "agent_reopen");
}
exercise().then(() => document.title = "PASS").catch(e => document.title = "FAIL " + e);
"""


def page():
    html = (UI / "tasks.html").read_text(encoding="utf-8")
    for slot, file in [("/*THEME*/", "theme.css"), ("/*CONVERSATION*/", "conversation.js"), ("/*HEADERJS*/", "header.js"),
                       ("/*HEADERCSS*/", "header.css"), ("<!--TABS-->", "header.html"),
                       ("/*FORMS*/null", "../../../proto/intake/forms.json"), ("/*FORMJS*/", "../../../proto/intake/form.js")]:
        html = html.replace(slot, (UI / file).read_text(encoding="utf-8"))
    return html.replace("/*AUTH*/", MOCK)


if __name__ == "__main__":
    browsers = [Path(os.environ.get("MATRICIS_TEST_BROWSER", "none")),
                Path(os.environ.get("ProgramFiles(x86)", "")) / "Microsoft/Edge/Application/msedge.exe",
                Path(os.environ.get("ProgramFiles", "")) / "Google/Chrome/Application/chrome.exe"]
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        root = Path(folder)
        file = root / "tasks.html"
        file.write_text(page().replace("poll().finally", RUN + "\n// poll().finally"), encoding="utf-8")
        for width in (960, 390):
            for browser in browsers:
                if not browser.is_file():
                    continue
                result = subprocess.run([browser, "--headless", "--no-first-run", *(["--no-sandbox"] if os.name != "nt" else []), "--disable-background-networking",
                                         f"--user-data-dir={root / browser.stem}", f"--window-size={width},860",
                                         "--virtual-time-budget=1000", "--dump-dom", file.as_uri()],
                                        capture_output=True, timeout=30, check=True)
                if result.stdout.strip():
                    break
            else:
                raise SystemExit("No browser returned the page.")
            title = result.stdout.decode("utf-8").partition("<title>")[2].partition("</title>")[0]
            print(browser.stem, width, title)
            if title != "PASS":
                raise SystemExit(1)
