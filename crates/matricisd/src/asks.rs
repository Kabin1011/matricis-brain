//! What a Claude Code session waits for, so that the owner can answer in the app or in Telegram (D-048, D-051).
//!
//! `matricis-hook claude_code ask` runs beside each dialog of the session (a question, a plan, a permission), and also while
//! the session is idle after its report. It asks the daemon again and again, until the owner answers. The dialog also stays
//! in the window of Claude Code and on the phone. The first answer counts.
//!
//! The daemon has no route that takes an answer: an agent on this computer can read the token (D-022). The bot writes the
//! answer to `intake.db` and signs it. An agent can write to this file too, but it does not have the key: the app makes the
//! key at each start and gives it to the bot and to the daemon through their standard input.
//!
//! The words of the owner after a report cannot go through the hook that waits, because Claude Code marks its text as a
//! system message and not as words of the owner. So this hook only wakes the session, and the session asks for the message
//! with its tool `AskUserQuestion`. The text of all these items stays in memory.
//!
//! When the owner closes the task, a session that waits gets no answer any more. Its hook then closes the window (D-053). Only
//! the sessions that Matricis opened have this hook, and it runs only while the session waits. So no other window closes, and
//! no session closes in the middle of its work.
//!
//! Claude Code can stop a session that waits for the next message, for example when the computer has little memory. The report
//! then stays here, and the owner can answer it. The bot starts the session again for the message (`handoff.wake`, D-058).

use crate::api::lock;
use hmac::{Hmac, KeyInit, Mac};
use serde_json::{json, Map, Value};
use sha2::Sha256;
use std::collections::{HashMap, VecDeque};
use std::sync::Mutex;
use std::time::{Duration, Instant};

/// The hook asks two times each second. After this time without a sign, it does not run. An item other than a report is then over.
const HOOK_GONE: Duration = Duration::from_secs(6);
/// The bot writes the session of a new task some seconds after the start of Claude Code.
const NOT_KNOWN: Duration = Duration::from_secs(60);
/// The session did not ask for the message of the owner in this time after the wake.
const NOT_TAKEN: Duration = Duration::from_secs(120);
/// The hook of an idle session wakes it this number of times for one message.
const MOST_WAKES: u32 = 2;
const MAX_ID: usize = 100;
const MAX_TEXT: usize = 20_000;
const MAX_OVER: usize = 100;
/// The session asks this to get the message. `matricis-hook` has the same words.
pub const MESSAGE_QUESTION: &str = "Which message waits for me in Matricis?";

/// What the owner decided.
#[derive(Debug, Clone, PartialEq)]
pub enum Order {
    /// The number of each question, and the words of the owner.
    Answers(Value),
    Yes,
    /// No, with the words of the owner.
    No(String),
    /// A message to a session that is idle. The bot writes in the text who says it.
    Say(String),
}

impl Order {
    /// Read an order of the bot. Return `None` if the bot did not sign it with this key.
    pub fn read(key: &[u8], entry: &Value) -> Option<Self> {
        let (id, text) = (entry["id"].as_str()?, entry["order"].as_str()?);
        if key.is_empty() {
            return None; // The app did not start this daemon, so nobody can sign.
        }
        let mut mac = Hmac::<Sha256>::new_from_slice(key).ok()?;
        mac.update(format!("{id}\n{text}").as_bytes());
        mac.verify_slice(&bytes(entry["mac"].as_str()?)?).ok()?;
        let order: Value = serde_json::from_str(text).ok()?;
        let words = order["text"].as_str().unwrap_or("").trim().to_owned();
        Some(match order["do"].as_str()? {
            "reply" => Self::Answers(order["answers"].clone()),
            "allow" => Self::Yes,
            "deny" => Self::No(words),
            "say" if !words.is_empty() => Self::Say(words),
            _ => return None,
        })
    }
}

fn bytes(hex: &str) -> Option<Vec<u8>> {
    let digits = hex.as_bytes();
    digits
        .chunks(2)
        .map(|pair| {
            let pair = std::str::from_utf8(pair).ok()?;
            (pair.len() == 2).then(|| u8::from_str_radix(pair, 16).ok())?
        })
        .collect()
}

/// The task of a session, from the database of the bot.
#[derive(Debug, Clone, PartialEq)]
pub enum Task {
    /// No task has this session.
    Unknown,
    /// The task is open. The owner can have an order for the item.
    Open(Option<Order>),
    /// The owner closed the task, and wrote nothing in the window after that.
    Closed,
}

/// What the hook does next.
#[derive(Debug, PartialEq)]
pub enum Next {
    Wait,
    /// The text of each question, and its answer.
    Answer(Value),
    Allow,
    Deny(String),
    /// Wake the session, because the owner wrote a message.
    Wake,
    /// Close the window, because the task is closed.
    Close,
    /// The hook ends without output.
    End,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Kind {
    Question,
    Plan,
    Permission,
    /// The session ended its turn.
    Report,
}

/// The parts of a hook payload that this module uses.
struct Call<'a> {
    kind: Kind,
    session: &'a str,
    id: &'a str,
}

fn call(payload: &Value) -> Option<Call<'_>> {
    let id = payload["matricis_id"].as_str()?;
    let kind = match payload["hook_event_name"].as_str()? {
        "PermissionRequest" => match payload["tool_name"].as_str()? {
            "AskUserQuestion" => Kind::Question,
            "ExitPlanMode" => Kind::Plan,
            _ => Kind::Permission,
        },
        // Work in the background wakes the session, and then a new report comes.
        "Stop" if works_in_background(payload) => return None,
        "Stop" | "StopFailure" | "SessionStart" => Kind::Report,
        _ => return None,
    };
    let questions = payload["tool_input"]["questions"].as_array();
    let good = (1..=MAX_ID).contains(&id.len())
        && (kind != Kind::Question || questions.is_some_and(|all| !all.is_empty()));
    good.then_some(Call {
        kind,
        session: payload["session_id"].as_str()?,
        id,
    })
}

/// Return the session of a payload that this module can use.
pub fn session_of(payload: &Value) -> Option<(&str, &str)> {
    call(payload).map(|call| (call.session, call.id))
}

/// True if subagents of the session work after the end of the turn.
pub fn works_in_background(payload: &Value) -> bool {
    payload["background_tasks"]
        .as_array()
        .is_some_and(|tasks| tasks.iter().any(|task| task["type"] == "subagent"))
}

struct Ask {
    kind: Kind,
    id: String,
    session: String,
    agent: Value,
    tool: Value,
    input: Value,
    text: String,
    since: Instant,
    seen: Instant,
    /// The session ended after this report.
    ended: bool,
}

impl Ask {
    fn has_hook(&self, now: Instant) -> bool {
        !self.ended && now.duration_since(self.seen) < HOOK_GONE
    }

    fn is_open(&self, now: Instant) -> bool {
        self.kind == Kind::Report || self.has_hook(now)
    }
}

/// Words of the owner for a session that was idle.
struct Message {
    text: String,
    wakes: u32,
    at: Instant,
}

#[derive(Default)]
struct State {
    /// In the order in which they came.
    asks: Vec<Ask>,
    /// The ids of items that ended in the session. Their hooks can still run.
    over: VecDeque<String>,
    messages: HashMap<String, Message>,
}

impl State {
    fn end(&mut self, ends: impl Fn(&Ask) -> bool) {
        let over = self.asks.iter().filter(|ask| ends(ask));
        self.over.extend(over.map(|ask| ask.id.clone()));
        self.asks.retain(|ask| !ends(ask));
        let more = self.over.len().saturating_sub(MAX_OVER);
        self.over.drain(..more);
    }

    /// Keep words of the owner. A message that the session did not take yet stays, with the new words below it.
    fn say(&mut self, session: &str, text: String, wakes: u32, at: Instant) {
        let text = match self.messages.remove(session) {
            Some(before) => before.text + "\n\n" + &text,
            None => text,
        };
        let message = Message { text, wakes, at };
        self.messages.insert(session.to_owned(), message);
    }
}

#[derive(Default)]
pub struct Asks(Mutex<State>);

/// True for the same call of a tool. Claude Code can add fields to the input.
fn same_input(old: &Value, new: &Value) -> bool {
    ["questions", "plan", "command", "file_path"]
        .iter()
        .find(|name| !old[**name].is_null())
        .map_or_else(|| old == new, |name| old[*name] == new[*name])
}

/// Put the words of the owner below the text of each question, as Claude Code needs them.
fn answers(questions: &Value, given: &Value) -> Option<Value> {
    let mut found = Map::new();
    for (index, one) in questions.as_array()?.iter().enumerate() {
        let text = given[index.to_string()].as_str()?.trim();
        let text = if text.is_empty() { "You decide." } else { text };
        found.insert(one["question"].as_str()?.to_owned(), json!(text));
    }
    Some(Value::Object(found))
}

fn wants_message(questions: &Value) -> bool {
    questions[0]["question"]
        .as_str()
        .is_some_and(|text| text.trim() == MESSAGE_QUESTION)
}

/// Return the text that the owner decides about.
fn text_of(kind: Kind, payload: &Value) -> String {
    let input = &payload["tool_input"];
    let word = |name: &str| input[name].as_str().map(str::to_owned);
    match kind {
        Kind::Question => String::new(),
        Kind::Plan => word("plan").unwrap_or_default(),
        Kind::Report => payload["last_assistant_message"]
            .as_str()
            .unwrap_or("")
            .to_owned(),
        Kind::Permission => word("command").unwrap_or_else(|| {
            let path = word("file_path").map(|path| path + "\n\n");
            match (path, word("content").or_else(|| word("new_string"))) {
                (Some(path), Some(text)) => path + &text,
                _ => serde_json::to_string_pretty(input).unwrap_or_default(),
            }
        }),
    }
}

impl Asks {
    /// Decide what the hook of one item does next.
    pub fn next(&self, payload: &Value, task: Task, now: Instant) -> Next {
        let Some(call) = call(payload) else {
            return Next::End;
        };
        let input = &payload["tool_input"];
        let mut state = lock(&self.0);
        if let Some(at) = state.over.iter().position(|id| id == call.id) {
            state.over.remove(at);
            return Next::End;
        }
        // The dialog of a subagent does not stop the other work of the session.
        if task == Task::Closed && payload["agent_id"].is_null() {
            state.asks.retain(|ask| ask.session != call.session);
            state.messages.remove(call.session);
            return Next::Close;
        }
        state.asks.retain(|ask| ask.is_open(now));
        let message = state.messages.get_mut(call.session);
        match (call.kind, message) {
            (Kind::Question, Some(message)) if wants_message(&input["questions"]) => {
                let text = json!(message.text);
                let given = input["questions"].as_array().into_iter().flatten();
                let given = given.filter_map(|one| Some((one["question"].as_str()?, &text)));
                let answer = json!(given.collect::<HashMap<_, _>>());
                state.messages.remove(call.session);
                return Next::Answer(answer);
            }
            // The owner opened the session again, so it can take the message now.
            (Kind::Report, Some(message))
                if message.wakes < MOST_WAKES || payload["hook_event_name"] == "SessionStart" =>
            {
                (message.wakes, message.at) = (message.wakes + 1, now);
                return Next::Wake;
            }
            _ => {}
        }
        let at = state.asks.iter().position(|ask| ask.id == call.id);
        let at = at.unwrap_or_else(|| {
            if call.kind == Kind::Report {
                state.end(|ask| ask.kind == Kind::Report && ask.session == call.session);
            }
            state.asks.push(Ask {
                kind: call.kind,
                id: call.id.to_owned(),
                session: call.session.to_owned(),
                agent: payload["agent_id"].clone(),
                tool: payload["tool_name"].clone(),
                input: input.clone(),
                text: text_of(call.kind, payload),
                since: now,
                seen: now,
                ended: false,
            });
            state.asks.len() - 1
        });
        let ask = &mut state.asks[at];
        ask.seen = now;
        let waited = now.duration_since(ask.since);
        let order = match task {
            Task::Open(order) => order,
            _ if waited > NOT_KNOWN => {
                state.asks.retain(|ask| ask.id != call.id);
                return Next::End;
            }
            _ => return Next::Wait,
        };
        let next = match (call.kind, order) {
            (Kind::Question, Some(Order::Answers(given))) => {
                match answers(&input["questions"], &given) {
                    Some(answers) => Next::Answer(answers),
                    None => return Next::Wait,
                }
            }
            (Kind::Plan | Kind::Permission, Some(Order::Yes)) => Next::Allow,
            (Kind::Plan | Kind::Permission, Some(Order::No(words))) => Next::Deny(words),
            (Kind::Report, Some(Order::Say(text))) => {
                state.say(call.session, text, 1, now);
                Next::Wake
            }
            _ => return Next::Wait,
        };
        state.asks.retain(|ask| ask.id != call.id);
        next
    }

    /// End the items that the owner answered in Claude Code. `payload` is each hook event of the event log.
    pub fn event(&self, payload: &Value) {
        let (Some(session), Some(event)) = (
            payload["session_id"].as_str(),
            payload["hook_event_name"].as_str(),
        ) else {
            return;
        };
        let (agent, tool) = (&payload["agent_id"], &payload["tool_name"]);
        let main = agent.is_null();
        let input = &payload["tool_input"];
        let ends = |ask: &Ask| {
            let report = ask.kind == Kind::Report;
            match event {
                "SessionEnd" => !report,
                "UserPromptSubmit" => ask.agent.is_null(),
                "PreToolUse" => report && main,
                "PostToolUse" | "PostToolUseFailure" if report => main,
                "PostToolUse" | "PostToolUseFailure" => {
                    ask.agent == *agent && ask.tool == *tool && same_input(&ask.input, input)
                }
                // The hook of the report can be here before this event of the same turn.
                "Stop" | "Interrupt" => !report && main && ask.agent.is_null(),
                "SubagentStop" => ask.agent == *agent && !main,
                _ => false,
            }
        };
        let mut state = lock(&self.0);
        if event == "SessionEnd" {
            // The report stays, but its hook must end if it still runs.
            let State { asks, over, .. } = &mut *state;
            for ask in asks.iter_mut().filter(|ask| ask.session == session) {
                if ask.kind == Kind::Report && !ask.ended {
                    ask.ended = true;
                    over.push_back(ask.id.clone());
                }
            }
        }
        state.end(|ask| ask.session == session && ends(ask));
    }

    /// Return what a session waits for, for the page and for the bot. The oldest item is first.
    pub fn of(&self, session: &str, now: Instant) -> Option<(Kind, Value)> {
        let state = lock(&self.0);
        let mut open = state
            .asks
            .iter()
            .filter(|ask| ask.session == session && ask.is_open(now));
        let ask = open.next()?;
        let kind = match ask.kind {
            Kind::Question => "question",
            Kind::Plan => "plan",
            Kind::Permission => "permission",
            Kind::Report => "report",
        };
        let text: String = ask.text.chars().take(MAX_TEXT).collect();
        let view = json!({"id": ask.id, "kind": kind, "questions": ask.input["questions"], "tool": ask.tool,
            "about": ask.input["description"], "text": text, "cut": ask.text.chars().count().saturating_sub(MAX_TEXT),
            "more": open.count()});
        Some((ask.kind, view))
    }

    /// Return the id of the last report of a session, if no hook waits for an order about it.
    pub fn alone(&self, session: &str, now: Instant) -> Option<String> {
        let state = lock(&self.0);
        let mut reports = state.asks.iter().filter(|ask| ask.kind == Kind::Report);
        let ask = reports.find(|ask| ask.session == session && !ask.has_hook(now))?;
        Some(ask.id.clone())
    }

    /// Return the id of the report that a new report replaces. After a new start of the session, the owner can still see the
    /// old report and answer it, and this order must not disappear.
    pub fn replaced(&self, payload: &Value) -> Option<String> {
        let call = call(payload).filter(|call| call.kind == Kind::Report)?;
        let state = lock(&self.0);
        let mut reports = state.asks.iter().filter(|ask| ask.kind == Kind::Report);
        let old = reports.find(|ask| ask.session == call.session)?;
        (old.id != call.id && !state.over.iter().any(|id| id == call.id)).then(|| old.id.clone())
    }

    /// Keep an order for a session that does not run. The session gets it at its next start.
    pub fn late(&self, session: &str, order: Order, now: Instant) {
        if let Order::Say(text) = order {
            let mut state = lock(&self.0);
            state.end(|ask| ask.kind == Kind::Report && ask.session == session);
            state.say(session, text, 0, now);
        }
    }

    /// Return the message of the owner that the session did not take yet. `lost` is true after a long time.
    pub fn message(&self, session: &str, now: Instant) -> Option<Value> {
        let state = lock(&self.0);
        let message = state.messages.get(session)?;
        Some(json!({"text": message.text, "lost": now.duration_since(message.at) > NOT_TAKEN}))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn ask(id: &str, tool: &str, input: Value) -> Value {
        json!({"session_id": "s", "hook_event_name": "PermissionRequest", "tool_name": tool, "matricis_id": id, "tool_input": input})
    }

    fn stop(id: &str) -> Value {
        json!({"session_id": "s", "hook_event_name": "Stop", "matricis_id": id, "last_assistant_message": "All done."})
    }

    fn question(text: &str) -> Value {
        ask(
            "q",
            "AskUserQuestion",
            json!({"questions": [{"question": text, "options": [{"label": "A"}]}, {"question": "Second?"}]}),
        )
    }

    const SECOND: Duration = Duration::from_secs(1);

    #[test]
    fn a_question_waits_until_the_owner_answers() {
        let (asks, start) = (Asks::default(), Instant::now());
        let first = question("First?");
        assert_eq!(asks.next(&first, Task::Open(None), start), Next::Wait);
        let (kind, view) = asks.of("s", start).unwrap();
        assert_eq!((kind, &view["kind"]), (Kind::Question, &json!("question")));
        assert_eq!(view["questions"][0]["question"], "First?");
        assert!(asks.of("other", start).is_none());
        assert!(asks.of("s", start + HOOK_GONE).is_none(), "the hook ended");

        let give = |given: Value| asks.next(&first, Task::Open(Some(Order::Answers(given))), start);
        assert_eq!(give(json!({"0": "A"})), Next::Wait, "one is not there");
        assert_eq!(
            asks.next(&first, Task::Open(Some(Order::Yes)), start),
            Next::Wait,
            "this is not an answer"
        );
        assert_eq!(
            give(json!({"0": " A, B ", "1": ""})),
            Next::Answer(json!({"First?": "A, B", "Second?": "You decide."}))
        );
        assert!(asks.of("s", start).is_none());
        assert_eq!(
            asks.next(&json!({"tool_name": "Bash"}), Task::Open(None), start),
            Next::End
        );
    }

    #[test]
    fn a_session_without_a_task_gets_no_long_wait() {
        let (asks, start) = (Asks::default(), Instant::now());
        let mut now = start;
        while asks.next(&question("First?"), Task::Unknown, now) == Next::Wait {
            now += SECOND;
        }
        assert_eq!(now, start + NOT_KNOWN + SECOND);
    }

    #[test]
    fn the_owner_approves_or_refuses_a_plan_and_a_command() {
        let (asks, now) = (Asks::default(), Instant::now());
        let plan = ask("p", "ExitPlanMode", json!({"plan": "1. Change a."}));
        let push = ask(
            "b",
            "Bash",
            json!({"command": "git push", "description": "Push"}),
        );
        for item in [&plan, &push] {
            assert_eq!(asks.next(item, Task::Open(None), now), Next::Wait);
        }
        let (kind, view) = asks.of("s", now).unwrap();
        assert_eq!(
            (kind, &view["text"], &view["more"]),
            (Kind::Plan, &json!("1. Change a."), &json!(1))
        );
        let no = Order::No("Change b.".into());
        assert_eq!(
            asks.next(&plan, Task::Open(Some(no)), now),
            Next::Deny("Change b.".into())
        );
        let (kind, view) = asks.of("s", now).unwrap();
        assert_eq!(
            (kind, &view["text"], &view["about"]),
            (Kind::Permission, &json!("git push"), &json!("Push"))
        );
        assert_eq!(
            asks.next(&push, Task::Open(Some(Order::Yes)), now),
            Next::Allow
        );
    }

    #[test]
    fn an_answer_in_claude_code_ends_the_item() {
        let (asks, now) = (Asks::default(), Instant::now());
        let push = ask("b", "Bash", json!({"command": "git push"}));
        let event = |name: &str, command: &str, agent: Value| {
            asks.event(&json!({"session_id": "s", "hook_event_name": name, "agent_id": agent, "tool_name": "Bash",
                "tool_input": {"command": command, "timeout": 5}}));
        };
        asks.next(&push, Task::Open(None), now);
        event("PostToolUse", "ls", Value::Null);
        event("PostToolUse", "git push", json!("a1"));
        event("PreToolUse", "git push", Value::Null);
        assert!(asks.of("s", now).is_some(), "these are different calls");
        event("PostToolUse", "git push", Value::Null);
        assert!(asks.of("s", now).is_none());
        assert_eq!(asks.next(&push, Task::Open(None), now), Next::End);

        // The next report replaces the one before it. A new turn ends it.
        asks.next(&stop("r1"), Task::Open(None), now);
        asks.next(&stop("r2"), Task::Open(None), now);
        assert_eq!(asks.next(&stop("r1"), Task::Open(None), now), Next::End);
        event("Stop", "", Value::Null);
        event("PreToolUse", "ls", json!("a1"));
        assert_eq!(asks.of("s", now).unwrap().1["text"], "All done.");
        event("UserPromptSubmit", "", Value::Null);
        assert_eq!(asks.next(&stop("r2"), Task::Open(None), now), Next::End);
        let mut busy = stop("r3");
        busy["background_tasks"] = json!([{"type": "subagent"}]);
        assert_eq!(asks.next(&busy, Task::Open(None), now), Next::End);
    }

    #[test]
    fn the_window_closes_when_the_task_is_closed_and_the_session_waits() {
        let (asks, now) = (Asks::default(), Instant::now());
        let mut busy = stop("r0");
        busy["background_tasks"] = json!([{"type": "subagent"}]);
        assert_eq!(asks.next(&busy, Task::Closed, now), Next::End, "it works");
        asks.next(&stop("r1"), Task::Open(None), now);
        assert_eq!(asks.next(&stop("r1"), Task::Closed, now), Next::Close);
        assert!(asks.of("s", now).is_none());
        assert_eq!(
            asks.next(&question("Which?"), Task::Closed, now),
            Next::Close
        );
        let mut agent = question("Which?");
        agent["agent_id"] = json!("a1");
        assert_eq!(asks.next(&agent, Task::Closed, now), Next::Wait);
        // The owner answered in the window, so the item is over and the session works.
        asks.next(&stop("r2"), Task::Open(None), now);
        asks.event(&json!({"session_id": "s", "hook_event_name": "UserPromptSubmit"}));
        assert_eq!(asks.next(&stop("r2"), Task::Closed, now), Next::End);
    }

    #[test]
    fn a_report_stays_after_the_end_of_its_session_and_takes_a_message() {
        let (asks, now) = (Asks::default(), Instant::now());
        asks.next(&stop("r1"), Task::Open(None), now);
        assert!(asks.alone("s", now).is_none(), "its hook takes the order");
        // The hook can also end without an event, for example with its session.
        assert_eq!(asks.alone("s", now + HOOK_GONE).as_deref(), Some("r1"));
        asks.event(&json!({"session_id": "s", "hook_event_name": "SessionEnd"}));
        assert_eq!(asks.alone("s", now).as_deref(), Some("r1"));
        assert_eq!(asks.of("s", now + 9 * HOOK_GONE).unwrap().1["id"], "r1");
        let old = asks.next(&stop("r1"), Task::Open(None), now);
        assert_eq!(old, Next::End, "the hook of a session that ended");
        asks.late("s", Order::Say("Push it".into()), now);
        assert_eq!(asks.message("s", now).unwrap()["lost"], false);
        let later = now + NOT_TAKEN + SECOND;
        assert_eq!(asks.message("s", later).unwrap()["lost"], true);
        assert!(asks.of("s", now).is_none() && asks.alone("s", now).is_none());
        let mut again = stop("r2");
        again["hook_event_name"] = json!("SessionStart");
        assert_eq!(asks.next(&again, Task::Open(None), now), Next::Wake);
        assert_eq!(asks.message("s", now).unwrap()["lost"], false);
        let more = Some(Order::Say("Then stop".into()));
        for _ in 0..MOST_WAKES {
            asks.next(&stop("r3"), Task::Open(None), now);
        }
        assert_eq!(asks.next(&stop("r4"), Task::Open(more), now), Next::Wake);
        assert_eq!(
            asks.message("s", now).unwrap()["text"],
            "Push it\n\nThen stop"
        );
    }

    #[test]
    fn a_message_wakes_the_session_and_answers_its_question_only() {
        let (asks, now) = (Asks::default(), Instant::now());
        let say = Some(Order::Say("Push it".into()));
        assert_eq!(asks.next(&stop("r1"), Task::Open(None), now), Next::Wait);
        assert_eq!(asks.next(&stop("r1"), Task::Open(say), now), Next::Wake);
        assert_eq!(
            asks.message("s", now).unwrap(),
            json!({"text": "Push it", "lost": false})
        );
        // A different question does not get the message.
        assert_eq!(
            asks.next(&question("Which?"), Task::Open(None), now),
            Next::Wait
        );
        // The session ended its turn without the question, so the hook wakes it one more time.
        assert_eq!(asks.next(&stop("r2"), Task::Open(None), now), Next::Wake);
        assert_eq!(asks.next(&stop("r3"), Task::Open(None), now), Next::Wait);
        let later = now + NOT_TAKEN + SECOND;
        let mut again = stop("r4");
        again["hook_event_name"] = json!("SessionStart");
        assert_eq!(asks.next(&again, Task::Open(None), now), Next::Wake);
        assert_eq!(asks.message("s", later).unwrap()["lost"], true);
        let get = ask(
            "q2",
            "AskUserQuestion",
            json!({"questions": [{"question": MESSAGE_QUESTION}]}),
        );
        assert_eq!(
            asks.next(&get, Task::Open(None), later),
            Next::Answer(json!({MESSAGE_QUESTION: "Push it"}))
        );
        assert!(asks.message("s", later).is_none());
    }

    #[test]
    fn only_a_signed_order_counts() {
        // The bot has the same example (`test_sessions.py`).
        let entry = json!({"id": "a", "order": "{\"do\": \"allow\"}",
            "mac": "a2cb8b9cdaf1e95aa3213192f1424e179b0a2acfad70670c6a6b7f03ceaa51f0"});
        assert_eq!(Order::read(b"key", &entry), Some(Order::Yes));
        assert_eq!(Order::read(b"other", &entry), None);
        assert_eq!(Order::read(b"", &entry), None);
        let mut other = entry.clone();
        other["id"] = json!("b");
        assert_eq!(Order::read(b"key", &other), None);
        other = entry.clone();
        other["mac"] = json!("");
        assert_eq!(Order::read(b"key", &other), None);
    }
}
