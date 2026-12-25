//! What each session of Claude Code does now, for the tasks on the page `/ui` (D-044).
//!
//! The state comes from the hook events. The daemon keeps it in memory, and reads it one time from the event log after a
//! start. The last words of a session stay in memory only. They never go to `matricis.db` or to a log.

use crate::api::lock;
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
/// Tools that ask the owner.
const ASK_TOOLS: [&str; 2] = ["AskUserQuestion", "ExitPlanMode"];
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
    /// Claude stopped at the usage limit.
    Limit,
    /// The turn ended with a different error.
    Failed,
    /// The window is closed.
    Closed,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Now {
    pub doing: Doing,
    /// Time of the event, as in the event log.
    pub at: String,
    /// The last words of Claude, or its question.
    pub text: Option<String>,
}

impl Now {
    pub fn view(&self) -> Value {
        let state = match self.doing {
            Doing::Works => "works",
            Doing::Waits => "waits",
            Doing::Asks => "asks",
            Doing::Limit => "limit",
            Doing::Failed => "failed",
            Doing::Closed => "closed",
        };
        let at = chrono::DateTime::parse_from_rfc3339(&self.at).map(|time| time.timestamp());
        json!({"state": state, "at": at.ok(), "text": self.text})
    }
}

/// Return the state after one event of the log. Return `None` if the event does not change the state.
fn after(kind: &str, tool: Option<&str>, detail: Option<&Value>) -> Option<Doing> {
    let read = |name| detail.and_then(|d| d[name].as_str()).unwrap_or("");
    Some(match (kind, read("hook_event")) {
        ("HOOK_PRE_TOOL", _) if tool.is_some_and(|name| ASK_TOOLS.contains(&name)) => Doing::Asks,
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
        // The notice about a question comes after the question and has no text of its own.
        let before = sessions
            .remove(key)
            .filter(|now| now.doing == Doing::Asks && doing == Doing::Asks);
        let text = words(payload).or_else(|| before.and_then(|now| now.text));
        let at = at.clone();
        sessions.insert(key.clone(), Now { doing, at, text });
    }

    /// Return the state of a session. Return `None` if no hook event came from it.
    pub fn get(&self, key: &str, log: &Mutex<Connection>) -> Option<Now> {
        if let Some(now) = lock(&self.0).get(key) {
            return Some(now.clone());
        }
        let now = from_log(&lock(log), key).ok().flatten()?;
        // A hook event can come during the search. It is newer.
        Some(lock(&self.0).entry(key.to_owned()).or_insert(now).clone())
    }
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
            let (at, text) = (row.get(3)?, None);
            return Ok(Some(Now { doing, at, text }));
        }
    }
    Ok(None)
}
