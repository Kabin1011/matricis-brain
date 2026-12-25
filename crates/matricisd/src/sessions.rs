//! What each session of Claude Code does now, for the tasks on the page `/ui` (D-044).
//!
//! The state comes from the hook events. The daemon keeps it in memory, and reads it one time from the event log after a
//! start. The last words and the plan of a session stay in memory only. They never go to `matricis.db` or to a log.

use crate::api::lock;
use crate::asks::Kind;
use crate::hooks::DbWrite;
use rusqlite::{params, Connection};
use serde_json::{json, Value};
use std::collections::HashMap;
use std::sync::Mutex;

/// The page shows the end of a long text, because a question is at the end.
const MAX_TEXT: usize = 1500;
/// More sessions than this start a new list. The states come back from the event log.
const MAX_SESSIONS: usize = 500;
/// Some events do not change the state, so the search reads more than one.
const LAST_EVENTS: usize = 20;
const MAX_PLAN: usize = 20_000;
/// The tool that asks the owner a question, and the tool that shows the plan and asks for its approval.
const ASK_TOOL: &str = "AskUserQuestion";
const PLAN_TOOL: &str = "ExitPlanMode";
/// Notifications that wait for the owner. The others change no state.
const ASK_NOTICES: [&str; 4] = [
    "permission_prompt",
    "agent_needs_input",
    "elicitation_dialog",
    "elicitation_url_dialog",
];

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Doing {
    /// Claude works.
    Works,
    /// The turn ended. Claude waits for the owner.
    Waits,
    /// Claude asks a question, or asks for a permission.
    Asks,
    /// The plan waits for the approval of the owner.
    Plan,
    /// Claude stopped at the usage limit.
    Limit,
    /// The turn ended with a different error.
    Failed,
    /// The window is closed.
    Closed,
}

/// The stage of a task in its session (D-045). Claude Code permits no change of a file before the approval of the plan.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Stage {
    Plan,
    Code,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Now {
    pub doing: Doing,
    /// Time of the event, as in the event log.
    pub at: String,
    /// The last words of Claude, or its question.
    pub text: Option<String>,
    /// `None` until a search in the event log.
    pub stage: Option<Stage>,
    pub plan: Option<String>,
    /// What waits for the owner in the app (`asks`).
    pub ask: Option<Value>,
    /// The message of the owner that the session did not take yet (`asks`).
    pub message: Option<Value>,
}

impl Now {
    /// Add what waits for the owner. It is newer than the last event, because its hook asks the daemon all the time.
    pub fn add(&mut self, ask: Option<(Kind, Value)>, message: Option<Value>) {
        self.message = message;
        let Some((kind, view)) = ask else {
            return;
        };
        self.doing = match kind {
            Kind::Question | Kind::Permission => Doing::Asks,
            Kind::Plan => Doing::Plan,
            // The usage limit and an error also end the turn.
            Kind::Report if matches!(self.doing, Doing::Limit | Doing::Failed) => self.doing,
            Kind::Report => Doing::Waits,
        };
        self.ask = Some(view);
    }

    pub fn view(&self) -> Value {
        let state = match self.doing {
            Doing::Works => "works",
            Doing::Waits => "waits",
            Doing::Asks => "asks",
            Doing::Plan => "plan",
            Doing::Limit => "limit",
            Doing::Failed => "failed",
            Doing::Closed => "closed",
        };
        let at = chrono::DateTime::parse_from_rfc3339(&self.at).map(|time| time.timestamp());
        let stage = match self.stage {
            Some(Stage::Code) => "code",
            _ => "plan",
        };
        json!({"state": state, "at": at.ok(), "text": self.text, "stage": stage, "plan": self.plan, "ask": self.ask, "message": self.message})
    }
}

/// Return the state after one event of the log. Return `None` if the event does not change the state.
fn after(kind: &str, tool: Option<&str>, detail: Option<&Value>) -> Option<Doing> {
    let read = |name| detail.and_then(|d| d[name].as_str()).unwrap_or("");
    Some(match (kind, read("hook_event")) {
        ("HOOK_PRE_TOOL", _) if tool == Some(ASK_TOOL) => Doing::Asks,
        ("HOOK_PRE_TOOL", _) if tool == Some(PLAN_TOOL) => Doing::Plan,
        ("HOOK_PROMPT" | "HOOK_PRE_TOOL" | "HOOK_POST_TOOL", _) => Doing::Works,
        // Claude Code also starts a session again after it makes the context shorter, in the middle of its work.
        ("HOOK_SESSION_START", _) if read("reason") == "compact" => Doing::Works,
        ("HOOK_STOP", _) if read("reason") == "subagents" => Doing::Works,
        ("HOOK_SESSION_START" | "HOOK_STOP", _) | ("HOOK_OTHER", "Interrupt") => Doing::Waits,
        ("HOOK_SESSION_END", _) => Doing::Closed,
        ("HOOK_OTHER", "StopFailure") if read("reason") == "rate_limit" => Doing::Limit,
        ("HOOK_OTHER", "StopFailure") => Doing::Failed,
        ("HOOK_OTHER", "Notification") if ASK_NOTICES.contains(&read("reason")) => Doing::Asks,
        _ => return None,
    })
}

/// Return the words that Claude says to the owner in this hook event.
fn words(payload: &Value) -> Option<String> {
    let text = payload["last_assistant_message"]
        .as_str()
        .or_else(|| payload["tool_input"]["questions"][0]["question"].as_str())?
        .trim();
    let skip = text.chars().count().saturating_sub(MAX_TEXT);
    let end: String = text.chars().skip(skip).collect();
    (!end.is_empty()).then(|| if skip > 0 { format!("... {end}") } else { end })
}

/// Return the stage that starts with this hook event.
fn starts(payload: &Value) -> Option<Stage> {
    match (
        payload["hook_event_name"].as_str()?,
        payload["tool_name"].as_str()?,
    ) {
        ("PreToolUse", PLAN_TOOL) => Some(Stage::Plan),
        ("PostToolUse", PLAN_TOOL) => Some(Stage::Code),
        _ => None,
    }
}

#[derive(Default)]
pub struct Sessions(Mutex<HashMap<String, Now>>);

impl Sessions {
    /// Keep the state after the events of one hook call.
    pub fn note(&self, writes: &[DbWrite], payload: &Value) {
        let last = writes.iter().rev().find_map(|write| match write {
            DbWrite::Event {
                at,
                session_id: Some(key),
                kind,
                tool_name,
                detail,
                ..
            } => after(kind, tool_name.as_deref(), detail.as_ref()).map(|doing| (key, doing, at)),
            DbWrite::End { session_id, at } => Some((session_id, Doing::Closed, at)),
            _ => None,
        });
        let Some((key, doing, at)) = last else {
            return;
        };
        let mut sessions = lock(&self.0);
        if sessions.len() >= MAX_SESSIONS {
            sessions.clear();
        }
        let mut now = Now {
            doing,
            at: at.clone(),
            text: words(payload),
            stage: starts(payload),
            plan: payload["tool_input"]["plan"]
                .as_str()
                .map(|plan| plan.chars().take(MAX_PLAN).collect()),
            ask: None,
            message: None,
        };
        if let Some(before) = sessions.remove(key) {
            // The notice about a question or a plan comes after it, and has no text of its own.
            if doing == Doing::Asks && matches!(before.doing, Doing::Asks | Doing::Plan) {
                now.doing = before.doing;
                now.text = now.text.or(before.text);
            }
            now.stage = now.stage.or(before.stage);
            now.plan = now.plan.or(before.plan);
        }
        sessions.insert(key.clone(), now);
    }

    /// Return the state of a session. Return `None` if no hook event came from it.
    pub fn get(&self, key: &str, log: &Mutex<Connection>) -> Option<Now> {
        let known = lock(&self.0).get(key).cloned();
        if known.as_ref().is_some_and(|now| now.stage.is_some()) {
            return known;
        }
        let (old, stage) = {
            let log = lock(log);
            let old = match known {
                Some(now) => now,
                None => from_log(&log, key).ok().flatten()?,
            };
            (old, stage_from_log(&log, key).ok()?)
        };
        // A hook event can come during the search. It is newer.
        let mut sessions = lock(&self.0);
        let now = sessions.entry(key.to_owned()).or_insert(old);
        now.stage.get_or_insert(stage);
        Some(now.clone())
    }
}

/// True if the owner wrote in the window of a session after a time in seconds since 1970. An error also counts as true,
/// because the window then stays open.
pub fn wrote_after(conn: &Connection, key: &str, time: f64) -> bool {
    conn.query_row(
        "SELECT EXISTS(SELECT 1 FROM event WHERE session_id = ?1 AND kind = 'HOOK_PROMPT' AND unixepoch(at) >= ?2)",
        params![key, time.floor()],
        |row| row.get(0),
    )
    .unwrap_or(true)
}

fn stage_from_log(conn: &Connection, key: &str) -> rusqlite::Result<Stage> {
    let approved: bool = conn.query_row(
        "SELECT EXISTS(SELECT 1 FROM event WHERE session_id = ?1 AND kind = 'HOOK_POST_TOOL' AND tool_name = ?2)",
        params![key, PLAN_TOOL],
        |row| row.get(0),
    )?;
    Ok(if approved { Stage::Code } else { Stage::Plan })
}

fn from_log(conn: &Connection, key: &str) -> rusqlite::Result<Option<Now>> {
    let mut stmt = conn.prepare_cached(
        "SELECT kind, tool_name, detail, at FROM event WHERE session_id = ?1 ORDER BY event_id DESC LIMIT ?2",
    )?;
    let mut rows = stmt.query(params![key, LAST_EVENTS as i64])?;
    while let Some(row) = rows.next()? {
        let (kind, tool, detail): (String, Option<String>, Option<String>) =
            (row.get(0)?, row.get(1)?, row.get(2)?);
        let detail = detail.and_then(|text| serde_json::from_str(&text).ok());
        if let Some(doing) = after(&kind, tool.as_deref(), detail.as_ref()) {
            return Ok(Some(Now {
                doing,
                at: row.get(3)?,
                text: None,
                stage: None,
                plan: None,
                ask: None,
                message: None,
            }));
        }
    }
    Ok(None)
}
