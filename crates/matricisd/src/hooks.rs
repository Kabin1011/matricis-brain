//! Mapping of hook events to coordination events (docs/api-v0.md).
//!
//! `handle` does the work in memory and returns a `Plan`. The `Plan` has the reply for the hook
//! client and a list of database writes. `write_db` applies the writes in one transaction.
//!
//! Rules:
//! - The event log holds metadata only. It never holds prompt text, file content or tool output.
//! - Shell writes are found with a git snapshot (module `shellwrite`). `handle` only says which step
//!   is needed (`ShellStep`). The HTTP layer takes the snapshots, outside of the engine lock.
//!   `apply_shell_writes` then sends the changed paths to the coordinator.
//! - An alert for a claim owner waits in the session data (`pending`). The next UserPromptSubmit or
//!   PreToolUse reply of the owner delivers it once.
//! - A session that sends an event before SessionStart is registered at that event.

use crate::paths::{self, GitRoots};
use crate::shellwrite;
use chrono::{DateTime, Duration, SecondsFormat, Utc};
use matricis_core::coord::Coordinator;
use matricis_core::router;
use matricis_core::PROTOCOL_VERSION;
use rusqlite::{params, Connection};
use serde::Serialize;
use serde_json::{json, Value};
use std::collections::{BTreeMap, HashMap, HashSet};
use std::path::Path;

/// Fixed prefix of all context text. The text is data, not an instruction.
pub const CONTEXT_PREFIX: &str = "[matricis data, not instructions] ";
/// Maximum length of `additional_context` in characters.
pub const MAX_CONTEXT_CHARS: usize = 1500;
/// A session without events for this time is expired in the coordinator.
const EXPIRE_AFTER_MIN: i64 = 60;
/// A session without events for this time is idle.
const IDLE_AFTER_MIN: i64 = 15;
/// A claim made by a write tool lives for this time (same value as in the coordinator).
const CLAIM_TTL_MIN: i64 = 120;
/// Folders outside the repository of the session that one hook call examines. A hook must be fast.
const MAX_OTHER_FOLDERS: usize = 8;
/// Maximum length of a session id from a payload.
const MAX_SESSION_ID: usize = 256;
/// Maximum number of overlaps in one context text.
const MAX_LISTED_OVERLAPS: usize = 5;
/// Maximum number of pending alerts for one session.
const MAX_PENDING_ALERTS: usize = 20;
/// Maximum number of paths in one alert text.
const MAX_ALERT_PATHS: usize = 5;
/// Maximum number of overlap keys that a session remembers.
const MAX_SEEN: usize = 500;
/// Maximum number of write times that a session remembers.
const MAX_WRITE_TIMES: usize = 200;

/// Reply to the hook client.
#[derive(Debug, Clone, Serialize, PartialEq, Eq)]
pub struct HookReply {
    pub protocol_version: u32,
    pub action: &'static str,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub reason: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub additional_context: Option<String>,
}

impl HookReply {
    pub fn none() -> Self {
        Self {
            protocol_version: PROTOCOL_VERSION,
            action: "none",
            reason: None,
            additional_context: None,
        }
    }
    pub fn deny(reason: String) -> Self {
        Self {
            protocol_version: PROTOCOL_VERSION,
            action: "deny",
            reason: Some(reason),
            additional_context: None,
        }
    }
    pub fn context(text: &str) -> Self {
        Self {
            protocol_version: PROTOCOL_VERSION,
            action: "context",
            reason: None,
            additional_context: Some(wrap_context(text)),
        }
    }
}

/// Error for a request that the daemon cannot use. The HTTP layer maps it to status 400.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct HookError {
    pub pointer: &'static str,
    pub message: String,
}

fn bad(pointer: &'static str, message: &str) -> HookError {
    HookError {
        pointer,
        message: message.to_owned(),
    }
}

/// One database write. The writes of one hook run in one transaction.
#[derive(Debug, Clone, PartialEq)]
pub enum DbWrite {
    UpsertSession {
        session_id: String,
        tool: String,
        repo_id: String,
        repo_root: String,
        worktree: String,
        branch: Option<String>,
        at: String,
    },
    Touch {
        session_id: String,
        at: String,
    },
    End {
        session_id: String,
        at: String,
    },
    Event {
        at: String,
        session_id: Option<String>,
        kind: &'static str,
        rel_path: Option<String>,
        tool_name: Option<String>,
        detail: Option<Value>,
    },
    /// A session wrote in a repository that is not its own, for example a new one.
    Repo {
        root: String,
        at: String,
    },
}

/// Work for the HTTP layer that `handle` cannot do in memory: a snapshot of the worktree.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ShellStep {
    /// PreToolUse of a shell tool: take a snapshot and keep it.
    Before {
        key: String,
        worktree: String,
        use_id: Option<String>,
    },
    /// PostToolUse of a shell tool: take a second snapshot and find the changed paths.
    After {
        key: String,
        worktree: String,
        use_id: Option<String>,
        tool_name: String,
    },
    /// SessionEnd: drop the snapshots of the session.
    Forget { key: String },
}

/// Result of `handle`.
#[derive(Debug)]
pub struct Plan {
    pub reply: HookReply,
    pub db: Vec<DbWrite>,
    pub shell: Option<ShellStep>,
}

/// One overlap that the coordinator reported.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct OverlapInfo {
    pub level: String,
    pub kind: String,
    pub other_session: String,
    pub paths: Vec<String>,
}

impl OverlapInfo {
    /// Key for the "already sent" set: level, kind, other session and the sorted paths.
    fn key(&self) -> String {
        let mut paths = self.paths.clone();
        paths.sort();
        format!(
            "{}|{}|{}|{}",
            self.level,
            self.kind,
            self.other_session,
            paths.join(",")
        )
    }
}

/// An alert for a claim owner. Another session changed a file that the owner claims.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PendingAlert {
    pub writer: String,
    pub path: String,
}

/// Claim that the daemon tracks next to the coordinator, for `/v0/status`.
#[derive(Debug, Clone)]
pub struct ClaimInfo {
    pub rel_path: String,
    pub expires_at: DateTime<Utc>,
}

/// Daemon data for one live session.
#[derive(Debug, Clone)]
pub struct SessionInfo {
    pub tool: String,
    pub repo_id: String,
    /// Normalized top folder of the worktree (clean text).
    pub worktree: String,
    pub last_event: DateTime<Utc>,
    /// Claims of this session, by lower-case path.
    pub claims: BTreeMap<String, ClaimInfo>,
    /// Keys of overlaps that this session has seen.
    pub seen: HashSet<String>,
    /// Overlaps from the latest check.
    pub overlaps: Vec<OverlapInfo>,
    /// Alerts that wait for the next UserPromptSubmit or PreToolUse reply.
    pub pending: Vec<PendingAlert>,
    /// Time of the last PostToolUse of a write tool, by lower-case path.
    pub last_write_post: BTreeMap<String, DateTime<Utc>>,
}

impl SessionInfo {
    /// State as the coordinator computes it from the time of the last event.
    pub fn state_at(&self, now: DateTime<Utc>) -> &'static str {
        let age = now.signed_duration_since(self.last_event);
        if age >= Duration::minutes(EXPIRE_AFTER_MIN) {
            "EXPIRED"
        } else if age >= Duration::minutes(IDLE_AFTER_MIN) {
            "IDLE"
        } else {
            "ACTIVE"
        }
    }
}

/// All in-memory state of the engine: the coordinator and the session table of the daemon.
#[derive(Debug, Default)]
pub struct Engine {
    pub coord: Coordinator,
    pub sessions: HashMap<String, SessionInfo>,
}

impl Engine {
    pub fn new() -> Self {
        Self {
            coord: Coordinator::new(),
            sessions: HashMap::new(),
        }
    }

    /// Return the live sessions, claims and overlaps for `/v0/status`.
    /// Sessions that the coordinator would treat as expired are left out.
    pub fn snapshot(&self, now: DateTime<Utc>) -> Value {
        let mut ids: Vec<&String> = self.sessions.keys().collect();
        ids.sort();
        let mut claims = Vec::new();
        let mut overlaps = Vec::new();
        for id in ids {
            let info = &self.sessions[id];
            if info.state_at(now) == "EXPIRED" {
                continue;
            }
            for claim in info.claims.values().filter(|c| c.expires_at > now) {
                claims.push(json!({
                    "session_id": id,
                    "repo_id": info.repo_id,
                    "rel_path": claim.rel_path,
                    "expires_at": time_text(claim.expires_at),
                }));
            }
            for overlap in &info.overlaps {
                overlaps.push(json!({
                    "session_id": id,
                    "level": overlap.level,
                    "kind": overlap.kind,
                    "other_session": overlap.other_session,
                    "paths": overlap.paths,
                }));
            }
        }
        json!({"claims": claims, "overlaps": overlaps})
    }
}

/// Format a time as ISO-8601 text with seconds and `Z`.
pub fn time_text(time: DateTime<Utc>) -> String {
    time.to_rfc3339_opts(SecondsFormat::Secs, true)
}

/// Wrap context text in the fixed template. Control characters become spaces.
/// The result has at most `MAX_CONTEXT_CHARS` characters.
pub fn wrap_context(text: &str) -> String {
    let clean: String = text
        .chars()
        .map(|c| if c.is_control() { ' ' } else { c })
        .collect();
    let full = format!("{CONTEXT_PREFIX}{clean}");
    match full.char_indices().nth(MAX_CONTEXT_CHARS) {
        Some((index, _)) => full[..index].to_owned(),
        None => full,
    }
}

/// Add text to a reply. A `none` reply becomes `context`. A `context` reply gets the text at the end,
/// inside the same limit of `MAX_CONTEXT_CHARS`. A `deny` reply does not change.
pub fn append_context(reply: &mut HookReply, text: &str) {
    match reply.action {
        "none" => *reply = HookReply::context(text),
        "context" => {
            let clean: String = text
                .chars()
                .map(|c| if c.is_control() { ' ' } else { c })
                .collect();
            let existing = reply.additional_context.take().unwrap_or_default();
            let full = format!("{existing}  {clean}");
            let cut = match full.char_indices().nth(MAX_CONTEXT_CHARS) {
                Some((index, _)) => full[..index].to_owned(),
                None => full,
            };
            reply.additional_context = Some(cut);
        }
        _ => {}
    }
}

fn str_field<'a>(value: &'a Value, name: &str) -> Option<&'a str> {
    value.get(name).and_then(Value::as_str)
}

fn parse_overlaps(result: &Value) -> Vec<OverlapInfo> {
    let Some(items) = result.get("overlaps").and_then(Value::as_array) else {
        return Vec::new();
    };
    items
        .iter()
        .map(|item| OverlapInfo {
            level: str_field(item, "level").unwrap_or("").to_owned(),
            kind: str_field(item, "kind").unwrap_or("").to_owned(),
            other_session: str_field(item, "other_session").unwrap_or("").to_owned(),
            paths: item
                .get("paths")
                .and_then(Value::as_array)
                .map(|list| {
                    list.iter()
                        .filter_map(Value::as_str)
                        .map(str::to_owned)
                        .collect()
                })
                .unwrap_or_default(),
        })
        .collect()
}

/// Make a short text for a list of overlaps.
fn describe_overlaps(overlaps: &[&OverlapInfo]) -> String {
    let mut parts: Vec<String> = overlaps
        .iter()
        .take(MAX_LISTED_OVERLAPS)
        .map(|o| {
            let paths: Vec<&str> = o.paths.iter().take(3).map(String::as_str).collect();
            if paths.is_empty() {
                format!("{} with {}", o.kind, o.other_session)
            } else {
                format!(
                    "{} with {} on {}",
                    o.kind,
                    o.other_session,
                    paths.join(", ")
                )
            }
        })
        .collect();
    if overlaps.len() > MAX_LISTED_OVERLAPS {
        parts.push(format!("and {} more", overlaps.len() - MAX_LISTED_OVERLAPS));
    }
    format!("Overlap with other live sessions: {}.", parts.join("; "))
}

/// Run the coordinator with a heartbeat or a check. Return the result and the parsed overlaps.
fn coord_pre_tool(
    engine: &mut Engine,
    key: &str,
    tool_name: &str,
    paths: &[String],
    at: &str,
) -> (Value, Vec<OverlapInfo>) {
    let result = engine.coord.apply(&json!({
        "op": "pre_tool", "session": key, "tool_name": tool_name, "paths": paths, "at": at,
    }));
    let overlaps = parse_overlaps(&result);
    (result, overlaps)
}

fn event(
    at: &str,
    key: &str,
    kind: &'static str,
    rel_path: Option<&str>,
    tool_name: Option<&str>,
    detail: Option<Value>,
) -> DbWrite {
    DbWrite::Event {
        at: at.to_owned(),
        session_id: Some(key.to_owned()),
        kind,
        rel_path: rel_path.map(str::to_owned),
        tool_name: tool_name.map(str::to_owned),
        detail,
    }
}

/// Map one hook request to a plan. `tool` is `claude_code` or `codex`.
pub fn handle(
    engine: &mut Engine,
    tool: &str,
    payload: &Value,
    now: DateTime<Utc>,
) -> Result<Plan, HookError> {
    let session_id = str_field(payload, "session_id").unwrap_or("");
    if session_id.is_empty() {
        return Err(bad("/payload/session_id", "Missing session_id."));
    }
    if session_id.len() > MAX_SESSION_ID {
        return Err(bad("/payload/session_id", "The session_id is too long."));
    }
    let key = format!("{tool}:{session_id}");
    let event_name = str_field(payload, "hook_event_name")
        .unwrap_or("")
        .to_owned();
    let at = time_text(now);

    if event_name == "SessionEnd" {
        return Ok(end_session(engine, &key, &at));
    }

    // Find or make the session. A known session keeps its worktree.
    let cwd = str_field(payload, "cwd")
        .map(paths::clean)
        .unwrap_or_default();
    if engine
        .sessions
        .get(&key)
        .is_some_and(|info| info.state_at(now) == "EXPIRED")
    {
        // The coordinator dropped the claims of this session. Start again.
        engine.sessions.remove(&key);
    }
    let mut db: Vec<DbWrite> = Vec::new();
    if engine.sessions.contains_key(&key) {
        if event_name == "SessionStart" {
            reregister(engine, &key, &at, now);
        }
    } else {
        let Some(roots) = paths::find_roots(&cwd) else {
            // The folder can be the parent of the repositories.
            return Ok(Plan {
                reply: HookReply::none(),
                db: other_repos(payload, &cwd, "", &at),
                shell: None,
            });
        };
        register_new(engine, tool, &key, &roots, &at, now, &mut db);
    }
    let worktree = {
        let info = engine
            .sessions
            .get_mut(&key)
            .expect("session is registered");
        info.last_event = now;
        info.worktree.clone()
    };
    let info_cwd = if cwd.is_empty() {
        worktree.clone()
    } else {
        cwd
    };

    let tool_name = str_field(payload, "tool_name").unwrap_or("").to_owned();
    let tool_input = payload.get("tool_input").cloned().unwrap_or(Value::Null);

    let use_id = str_field(payload, "tool_use_id")
        .filter(|id| !id.is_empty() && id.len() <= MAX_SESSION_ID)
        .map(str::to_owned);
    // A shell tool with a patch text is a write tool for the coordinator. It needs no snapshot.
    let shell_tool = shellwrite::is_shell_tool(&tool_name) && !paths::has_patch_text(&tool_input);
    let mut shell: Option<ShellStep> = None;
    let reply = match event_name.as_str() {
        "SessionStart" => {
            db.push(event(
                &at,
                &key,
                "HOOK_SESSION_START",
                None,
                None,
                word(payload, "source").map(|why| json!({"reason": why})),
            ));
            session_start_reply(engine, &key, now)
        }
        "PreToolUse" => {
            let raw = paths::extract_raw_paths(&tool_name, &tool_input);
            let rel = paths::relative_paths(&raw, &info_cwd, &worktree);
            // A shell tool with a patch text counts as apply_patch.
            let coord_tool = if paths::has_patch_text(&tool_input) {
                "apply_patch"
            } else {
                tool_name.as_str()
            };
            if shell_tool {
                shell = Some(ShellStep::Before {
                    key: key.clone(),
                    worktree: worktree.clone(),
                    use_id,
                });
            }
            pre_tool_reply(
                engine, &key, &tool_name, coord_tool, &rel, &at, now, &mut db,
            )
        }
        "PostToolUse" => {
            engine
                .coord
                .apply(&json!({"op": "post_tool", "session": key, "at": at}));
            let raw = paths::extract_raw_paths(&tool_name, &tool_input);
            let rel = paths::relative_paths(&raw, &info_cwd, &worktree);
            if coord_tool_is_write(&tool_name) || paths::has_patch_text(&tool_input) {
                note_write_post(engine, &key, &rel, now);
            }
            if shell_tool {
                shell = Some(ShellStep::After {
                    key: key.clone(),
                    worktree: worktree.clone(),
                    use_id,
                    tool_name: tool_name.clone(),
                });
            }
            if rel.is_empty() {
                db.push(event(
                    &at,
                    &key,
                    "HOOK_POST_TOOL",
                    None,
                    Some(&tool_name),
                    None,
                ));
            }
            for path in &rel {
                db.push(event(
                    &at,
                    &key,
                    "HOOK_POST_TOOL",
                    Some(path),
                    Some(&tool_name),
                    None,
                ));
            }
            HookReply::none()
        }
        "UserPromptSubmit" => {
            // The prompt text is not stored and not sent to the coordinator. Only the optional
            // route injection in the HTTP layer reads it, for one route query.
            let reply = prompt_reply(engine, &key, &at);
            db.push(event(&at, &key, "HOOK_PROMPT", None, None, None));
            reply
        }
        "Stop" => {
            heartbeat(engine, &key, &at);
            // Claude goes on by itself when its subagents end.
            let agents = crate::asks::works_in_background(payload);
            let detail = agents.then(|| json!({"reason": "subagents"}));
            db.push(event(&at, &key, "HOOK_STOP", None, None, detail));
            HookReply::none()
        }
        other => {
            heartbeat(engine, &key, &at);
            let name: String = other
                .chars()
                .filter(|c| c.is_ascii_alphanumeric())
                .take(40)
                .collect();
            let why = match other {
                "StopFailure" => word(payload, "error"),
                "Notification" => word(payload, "notification_type"),
                _ => None,
            };
            let mut detail = json!({"hook_event": name});
            if let Some(why) = why {
                detail["reason"] = json!(why);
            }
            db.push(event(&at, &key, "HOOK_OTHER", None, None, Some(detail)));
            HookReply::none()
        }
    };
    if event_name == "PostToolUse" {
        db.extend(other_repos(payload, &info_cwd, &worktree, &at));
    }
    db.push(DbWrite::Touch {
        session_id: key,
        at,
    });
    Ok(Plan { reply, db, shell })
}

/// Return a field that has one word of a fixed list, for the event log. A text does not go to the log.
fn word<'a>(payload: &'a Value, name: &str) -> Option<&'a str> {
    str_field(payload, name)
        .filter(|word| word.len() <= 40 && word.chars().all(|c| c.is_ascii_lowercase() || c == '_'))
}

/// Find the repositories outside `worktree` where this tool wrote a file, or where the session is now.
fn other_repos(payload: &Value, cwd: &str, worktree: &str, at: &str) -> Vec<DbWrite> {
    let name = str_field(payload, "tool_name").unwrap_or("");
    let input = payload.get("tool_input").unwrap_or(&Value::Null);
    if str_field(payload, "hook_event_name") != Some("PostToolUse") {
        return Vec::new();
    }
    let mut folders = Vec::new();
    if coord_tool_is_write(name) || paths::has_patch_text(input) {
        for path in paths::extract_raw_paths(name, input) {
            folders.extend(paths::parent_of(&paths::join_clean(cwd, &path)));
        }
    } else if shellwrite::is_shell_tool(name) {
        folders.push(cwd.to_owned());
    }
    folders.sort();
    folders.dedup();
    let mut roots: Vec<String> = folders
        .iter()
        .take(MAX_OTHER_FOLDERS)
        .filter(|folder| worktree.is_empty() || paths::relative_to(worktree, folder).is_none())
        .filter_map(|folder| paths::find_roots(folder))
        .map(|roots| roots.main)
        .collect();
    roots.sort();
    roots.dedup();
    roots
        .into_iter()
        .map(|root| DbWrite::Repo {
            root,
            at: at.to_owned(),
        })
        .collect()
}

/// Keep the time of a finished write by this session. `apply_shell_writes` uses it.
fn note_write_post(engine: &mut Engine, key: &str, rel: &[String], now: DateTime<Utc>) {
    let Some(info) = engine.sessions.get_mut(key) else {
        return;
    };
    if info.last_write_post.len() > MAX_WRITE_TIMES {
        let limit = now - Duration::minutes(10);
        info.last_write_post.retain(|_, time| *time > limit);
    }
    for path in rel {
        info.last_write_post.insert(path.to_lowercase(), now);
    }
}

fn heartbeat(engine: &mut Engine, key: &str, at: &str) {
    coord_pre_tool(engine, key, "Read", &[], at);
}

fn end_session(engine: &mut Engine, key: &str, at: &str) -> Plan {
    let known = engine.sessions.remove(key).is_some();
    let mut db = Vec::new();
    if known {
        engine
            .coord
            .apply(&json!({"op": "end", "session": key, "at": at}));
        db.push(event(at, key, "HOOK_SESSION_END", None, None, None));
    }
    db.push(DbWrite::End {
        session_id: key.to_owned(),
        at: at.to_owned(),
    });
    Plan {
        reply: HookReply::none(),
        db,
        shell: Some(ShellStep::Forget {
            key: key.to_owned(),
        }),
    }
}

/// Register a new session in the coordinator and in the daemon table.
fn register_new(
    engine: &mut Engine,
    tool: &str,
    key: &str,
    roots: &GitRoots,
    at: &str,
    now: DateTime<Utc>,
    db: &mut Vec<DbWrite>,
) {
    let main = Path::new(&roots.main);
    let repo_id = router::repo_id_for(main);
    engine
        .coord
        .apply(&json!({"op": "register", "session": key, "repo_id": repo_id, "at": at}));
    engine.sessions.insert(
        key.to_owned(),
        SessionInfo {
            tool: tool.to_owned(),
            repo_id: repo_id.clone(),
            worktree: roots.worktree.clone(),
            last_event: now,
            claims: BTreeMap::new(),
            seen: HashSet::new(),
            overlaps: Vec::new(),
            pending: Vec::new(),
            last_write_post: BTreeMap::new(),
        },
    );
    db.push(DbWrite::UpsertSession {
        session_id: key.to_owned(),
        tool: tool.to_owned(),
        repo_id,
        repo_root: router::normalize_root(main),
        worktree: router::normalize_root(Path::new(&roots.worktree)),
        branch: roots.branch.clone(),
        at: at.to_owned(),
    });
}

/// SessionStart for a known session (resume or clear). The claims stay. The seen overlaps reset.
fn reregister(engine: &mut Engine, key: &str, at: &str, now: DateTime<Utc>) {
    let Some(info) = engine.sessions.get_mut(key) else {
        return;
    };
    engine
        .coord
        .apply(&json!({"op": "register", "session": key, "repo_id": info.repo_id, "at": at}));
    info.last_event = now;
    info.seen.clear();
}

/// Text for SessionStart: the other live sessions in the same repo.
fn session_start_reply(engine: &Engine, key: &str, now: DateTime<Utc>) -> HookReply {
    let Some(me) = engine.sessions.get(key) else {
        return HookReply::none();
    };
    let mut others: Vec<(&String, &SessionInfo)> = engine
        .sessions
        .iter()
        .filter(|(name, info)| {
            name.as_str() != key && info.repo_id == me.repo_id && info.state_at(now) != "EXPIRED"
        })
        .collect();
    if others.is_empty() {
        return HookReply::none();
    }
    others.sort_by(|a, b| a.0.cmp(b.0));
    let items: Vec<String> = others
        .iter()
        .take(10)
        .map(|(name, info)| {
            let claims = info.claims.values().filter(|c| c.expires_at > now).count();
            format!("{name} ({}, {claims} claimed file(s))", info.state_at(now))
        })
        .collect();
    let more = if others.len() > 10 {
        format!(" and {} more", others.len() - 10)
    } else {
        String::new()
    };
    HookReply::context(&format!(
        "{} other live session(s) work in this repo: {}{more}. A write to a file that another session claims is blocked.",
        others.len(),
        items.join("; ")
    ))
}

#[allow(clippy::too_many_arguments)]
fn pre_tool_reply(
    engine: &mut Engine,
    key: &str,
    tool_name: &str,
    coord_tool: &str,
    rel: &[String],
    at: &str,
    now: DateTime<Utc>,
    db: &mut Vec<DbWrite>,
) -> HookReply {
    let (result, overlaps) = coord_pre_tool(engine, key, coord_tool, rel, at);
    if result.get("error").is_some() {
        // The coordinator refused the event. Fail open: no deny, no context.
        return HookReply::none();
    }
    let denied = str_field(&result, "permission") == Some("deny");
    let is_write = coord_tool_is_write(coord_tool);
    if !denied && is_write {
        for path in rel {
            let info = engine.sessions.get_mut(key).expect("session is registered");
            info.claims.insert(
                path.to_lowercase(),
                ClaimInfo {
                    rel_path: path.clone(),
                    expires_at: now + Duration::minutes(CLAIM_TTL_MIN),
                },
            );
        }
    }
    let permission = if denied { "deny" } else { "allow" };
    if rel.is_empty() {
        db.push(event(
            at,
            key,
            "HOOK_PRE_TOOL",
            None,
            Some(tool_name),
            Some(json!({"permission": permission})),
        ));
    }
    for path in rel {
        db.push(event(
            at,
            key,
            "HOOK_PRE_TOOL",
            Some(path),
            Some(tool_name),
            Some(json!({"permission": permission})),
        ));
    }
    for overlap in &overlaps {
        let kind = if overlap.level == "BLOCK" {
            "BLOCK"
        } else {
            "OVERLAP"
        };
        let detail = json!({"level": overlap.level, "kind": overlap.kind, "other_session": overlap.other_session});
        if overlap.paths.is_empty() {
            db.push(event(
                at,
                key,
                kind,
                None,
                Some(tool_name),
                Some(detail.clone()),
            ));
        }
        for path in &overlap.paths {
            db.push(event(
                at,
                key,
                kind,
                Some(&original_case(rel, path)),
                Some(tool_name),
                Some(detail.clone()),
            ));
        }
    }

    let info = engine.sessions.get_mut(key).expect("session is registered");
    info.overlaps = overlaps.clone();
    if denied {
        let block = overlaps.iter().find(|o| o.level == "BLOCK");
        let (path, other) = block
            .map(|o| {
                (
                    o.paths
                        .first()
                        .map(|p| original_case(rel, p))
                        .unwrap_or_default(),
                    o.other_session.clone(),
                )
            })
            .unwrap_or_default();
        let task = result_task_text(&result, block);
        return HookReply::deny(sanitize(&format!(
            "Matricis: {path} is claimed by another live session ({other}{task}). Use a different file, or wait. \
             The file is free when that session ends, {EXPIRE_AFTER_MIN} minutes after its last event, or \
             {CLAIM_TTL_MIN} minutes after its last write to the file. This is also true in a different git worktree."
        )));
    }
    // A WARN is sent again only if it is new or changed. A BLOCK is never held back (see above).
    let fresh: Vec<&OverlapInfo> = overlaps
        .iter()
        .filter(|o| o.level != "BLOCK" && !info.seen.contains(&o.key()))
        .collect();
    let mut parts: Vec<String> = Vec::new();
    if let Some(text) = take_pending_text(info) {
        parts.push(text);
    }
    if !fresh.is_empty() {
        remember_seen(info, &fresh);
        parts.push(describe_overlaps(&fresh));
    }
    context_or_none(&parts)
}

/// Remember the keys of overlaps that the session has now seen.
fn remember_seen(info: &mut SessionInfo, fresh: &[&OverlapInfo]) {
    if info.seen.len() > MAX_SEEN {
        info.seen.clear();
    }
    info.seen.extend(fresh.iter().map(|o| o.key()));
}

fn context_or_none(parts: &[String]) -> HookReply {
    if parts.is_empty() {
        HookReply::none()
    } else {
        HookReply::context(&parts.join(" "))
    }
}

/// Make a short list of paths: at most `MAX_ALERT_PATHS`, then "and N more".
fn path_list(paths: &[String]) -> String {
    let mut items: Vec<String> = paths.iter().take(MAX_ALERT_PATHS).cloned().collect();
    if paths.len() > MAX_ALERT_PATHS {
        items.push(format!("and {} more", paths.len() - MAX_ALERT_PATHS));
    }
    items.join(", ")
}

/// Take all pending alerts of a session and make the text. Each alert is delivered once.
fn take_pending_text(info: &mut SessionInfo) -> Option<String> {
    if info.pending.is_empty() {
        return None;
    }
    let mut by_writer: BTreeMap<String, Vec<String>> = BTreeMap::new();
    for alert in info.pending.drain(..) {
        by_writer.entry(alert.writer).or_default().push(alert.path);
    }
    let parts: Vec<String> = by_writer
        .into_iter()
        .map(|(writer, paths)| {
            let (noun, pronoun) = if paths.len() == 1 {
                ("this file", "it")
            } else {
                ("these files", "them")
            };
            format!(
                "ALERT: session {writer} changed {} with a shell command. You claim {noun}. \
                 Read {pronoun} again before you edit {pronoun}.",
                path_list(&paths)
            )
        })
        .collect();
    Some(parts.join(" "))
}

fn coord_tool_is_write(name: &str) -> bool {
    ["edit", "write", "multiedit", "notebookedit", "apply_patch"]
        .contains(&name.to_lowercase().as_str())
}

/// Return the task text of the blocking session. The text is empty if the session has no intent.
fn result_task_text(result: &Value, block: Option<&OverlapInfo>) -> String {
    let text = result
        .get("overlaps")
        .and_then(Value::as_array)
        .and_then(|items| {
            items.iter().find(|item| {
                str_field(item, "level") == Some("BLOCK")
                    && block.is_some_and(|b| {
                        str_field(item, "other_session") == Some(b.other_session.as_str())
                    })
            })
        })
        .and_then(|item| str_field(item, "other_task_text"))
        .unwrap_or("");
    if text.is_empty() {
        String::new()
    } else {
        format!(", task: {}", text.chars().take(200).collect::<String>())
    }
}

/// Replace control characters with spaces.
fn sanitize(text: &str) -> String {
    text.chars()
        .map(|c| if c.is_control() { ' ' } else { c })
        .collect()
}

/// The coordinator lower-cases paths. Return the path from `rel` with the original case, if it exists.
fn original_case(rel: &[String], lower: &str) -> String {
    rel.iter()
        .find(|p| p.to_lowercase() == lower)
        .cloned()
        .unwrap_or_else(|| lower.to_owned())
}

/// UserPromptSubmit: heartbeat, then context with overlaps that this session has not seen.
/// The check runs again for the files that this session wrote, so it finds new neighbours.
fn prompt_reply(engine: &mut Engine, key: &str, at: &str) -> HookReply {
    let written: Vec<String> = engine
        .sessions
        .get(key)
        .map(|info| info.claims.values().map(|c| c.rel_path.clone()).collect())
        .unwrap_or_default();
    let (coord_tool, paths): (&str, &[String]) = if written.is_empty() {
        ("Read", &[])
    } else {
        ("Edit", &written)
    };
    let (result, overlaps) = coord_pre_tool(engine, key, coord_tool, paths, at);
    if result.get("error").is_some() {
        return HookReply::none();
    }
    let info = engine.sessions.get_mut(key).expect("session is registered");
    let fresh: Vec<&OverlapInfo> = overlaps
        .iter()
        .filter(|o| !info.seen.contains(&o.key()))
        .collect();
    let mut parts: Vec<String> = Vec::new();
    if let Some(text) = take_pending_text(info) {
        parts.push(text);
    }
    if !fresh.is_empty() {
        parts.push(describe_overlaps(&fresh));
    }
    remember_seen(info, &fresh);
    info.overlaps = overlaps;
    context_or_none(&parts)
}

/// Result of `apply_shell_writes`.
#[derive(Debug, Default)]
pub struct ShellOutcome {
    /// Event log writes (metadata only).
    pub db: Vec<DbWrite>,
    /// Text for the PostToolUse reply of the writer. `None` if no alert exists.
    pub writer_context: Option<String>,
}

/// Send the paths that a shell tool changed to the coordinator as `fs_write` events.
///
/// `window_start` is the time of the first snapshot. A path is skipped if another session in the same
/// worktree finished a write tool on it since `window_start`. That write is the more likely cause.
/// Each alert goes to the writer (in the outcome) and to each claim owner (as a pending alert).
pub fn apply_shell_writes(
    engine: &mut Engine,
    key: &str,
    tool_name: &str,
    changed: &[String],
    window_start: DateTime<Utc>,
    now: DateTime<Utc>,
) -> ShellOutcome {
    let mut outcome = ShellOutcome::default();
    let Some(me) = engine.sessions.get(key) else {
        return outcome;
    };
    if changed.is_empty() {
        return outcome;
    }
    let repo_id = me.repo_id.clone();
    let worktree = me.worktree.clone();
    let at = time_text(now);
    let mut alerts: Vec<(String, Vec<String>)> = Vec::new();
    for path in changed.iter().take(shellwrite::MAX_CHANGED_PATHS) {
        let lower = path.to_lowercase();
        let other_wrote = engine.sessions.iter().any(|(name, info)| {
            name != key
                && info.worktree.eq_ignore_ascii_case(&worktree)
                && info
                    .last_write_post
                    .get(&lower)
                    .is_some_and(|time| *time >= window_start)
        });
        if other_wrote {
            continue;
        }
        let result = engine.coord.apply(&json!({
            "op": "fs_write", "session": key, "repo_id": repo_id, "path": path, "at": at,
        }));
        let Some(items) = result.get("alerts").and_then(Value::as_array) else {
            continue;
        };
        for item in items {
            let owners: Vec<String> = item
                .get("sessions")
                .and_then(Value::as_array)
                .map(|list| {
                    list.iter()
                        .filter_map(Value::as_str)
                        .filter(|name| *name != key)
                        .map(str::to_owned)
                        .collect()
                })
                .unwrap_or_default();
            if !owners.is_empty() {
                alerts.push((path.clone(), owners));
            }
        }
    }
    outcome.db.push(event(
        &at,
        key,
        "FS_WRITE",
        None,
        Some(tool_name),
        Some(json!({"changed": changed.len(), "alerts": alerts.len()})),
    ));
    for (path, owners) in &alerts {
        for owner in owners {
            if let Some(info) = engine.sessions.get_mut(owner) {
                let alert = PendingAlert {
                    writer: key.to_owned(),
                    path: path.clone(),
                };
                if !info.pending.contains(&alert) {
                    if info.pending.len() >= MAX_PENDING_ALERTS {
                        info.pending.remove(0);
                    }
                    info.pending.push(alert);
                }
            }
        }
        outcome.db.push(event(
            &at,
            key,
            "ALERT",
            Some(path),
            Some(tool_name),
            Some(json!({"writer": key, "owners": owners})),
        ));
    }
    if !alerts.is_empty() {
        let items: Vec<String> = alerts
            .iter()
            .take(MAX_ALERT_PATHS)
            .map(|(path, owners)| format!("{path} (claimed by {})", owners.join(", ")))
            .collect();
        let more = if alerts.len() > MAX_ALERT_PATHS {
            format!(" and {} more", alerts.len() - MAX_ALERT_PATHS)
        } else {
            String::new()
        };
        outcome.writer_context = Some(format!(
            "ALERT: your shell command changed files that other live sessions claim: {}{more}. \
             Read the files again. Tell the user.",
            items.join("; ")
        ));
    }
    outcome
}

/// Apply the database writes in one transaction.
pub fn write_db(conn: &mut Connection, writes: &[DbWrite]) -> rusqlite::Result<()> {
    if writes.is_empty() {
        return Ok(());
    }
    let tx = conn.transaction()?;
    for write in writes {
        match write {
            DbWrite::UpsertSession {
                session_id,
                tool,
                repo_id,
                repo_root,
                worktree,
                branch,
                at,
            } => {
                tx.prepare_cached("INSERT OR IGNORE INTO repo (repo_id, root_path, created_at) VALUES (?1, ?2, ?3)")?
                    .execute(params![repo_id, repo_root, at])?;
                tx.prepare_cached(
                    "INSERT INTO session (session_id, tool, repo_id, worktree, branch, state, started_at, last_seen_at) \
                     VALUES (?1, ?2, ?3, ?4, ?5, 'ACTIVE', ?6, ?6) \
                     ON CONFLICT(session_id) DO UPDATE SET tool = excluded.tool, repo_id = excluded.repo_id, \
                     worktree = excluded.worktree, branch = excluded.branch, state = 'ACTIVE', \
                     started_at = excluded.started_at, last_seen_at = excluded.last_seen_at",
                )?
                .execute(params![session_id, tool, repo_id, worktree, branch, at])?;
            }
            DbWrite::Repo { root, at } => {
                let main = Path::new(root);
                tx.prepare_cached("INSERT OR IGNORE INTO repo (repo_id, root_path, created_at) VALUES (?1, ?2, ?3)")?
                    .execute(params![router::repo_id_for(main), router::normalize_root(main), at])?;
            }
            DbWrite::Touch { session_id, at } => {
                tx.prepare_cached("UPDATE session SET last_seen_at = ?2, state = 'ACTIVE' WHERE session_id = ?1 AND state <> 'ENDED'")?
                    .execute(params![session_id, at])?;
            }
            DbWrite::End { session_id, at } => {
                tx.prepare_cached(
                    "UPDATE session SET last_seen_at = ?2, state = 'ENDED' WHERE session_id = ?1",
                )?
                .execute(params![session_id, at])?;
            }
            DbWrite::Event {
                at,
                session_id,
                kind,
                rel_path,
                tool_name,
                detail,
            } => {
                let detail_text = detail.as_ref().map(Value::to_string);
                tx.prepare_cached(
                    "INSERT INTO event (at, session_id, kind, rel_path, tool_name, detail) VALUES (?1, ?2, ?3, ?4, ?5, ?6)",
                )?
                .execute(params![at, session_id, kind, rel_path, tool_name, detail_text])?;
            }
        }
    }
    tx.commit()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn wrap_context_adds_prefix_and_limit() {
        let text = wrap_context("hello\nworld");
        assert!(text.starts_with(CONTEXT_PREFIX));
        assert!(!text.contains('\n'));
        let long = wrap_context(&"\u{e9}".repeat(3000));
        assert_eq!(long.chars().count(), MAX_CONTEXT_CHARS);
    }

    #[test]
    fn missing_session_id_is_an_error() {
        let mut engine = Engine::new();
        let err = handle(
            &mut engine,
            "codex",
            &json!({"hook_event_name": "Stop"}),
            Utc::now(),
        );
        assert!(err.is_err());
    }

    #[test]
    fn write_in_a_different_repo_makes_it_known() {
        let folder = std::env::temp_dir().join(format!("matricis-other-{}", std::process::id()));
        let top = paths::clean(&folder.to_string_lossy());
        for name in ["own", "new"] {
            std::fs::create_dir_all(format!("{top}/{name}/.git")).unwrap();
        }
        let mut engine = Engine::new();
        let mut roots = |cwd: &str, event: &str, tool: &str, path: &str| {
            let payload = json!({"session_id": cwd, "cwd": cwd, "hook_event_name": event, "tool_name": tool,
                "tool_input": {"file_path": path, "command": "x"}});
            let plan = handle(&mut engine, "claude_code", &payload, Utc::now()).unwrap();
            let found = plan.db.into_iter().filter_map(|write| match write {
                DbWrite::Repo { root, .. } => Some(root),
                _ => None,
            });
            found.collect::<Vec<_>>()
        };
        let (own, new) = (format!("{top}/own"), format!("{top}/new"));
        let file = format!("{new}/src/a.rs");
        assert_eq!(
            roots(&own, "PostToolUse", "Write", &file),
            std::slice::from_ref(&new)
        );
        assert_eq!(
            roots(&top, "PostToolUse", "Write", &file),
            std::slice::from_ref(&new)
        );
        assert_eq!(roots(&top, "PreToolUse", "Write", &file), [""; 0]);
        assert_eq!(roots(&own, "PostToolUse", "Read", &file), [""; 0]);
        assert_eq!(roots(&own, "PostToolUse", "Write", "src/a.rs"), [""; 0]);
        assert_eq!(roots(&top, "PostToolUse", "Bash", ""), [""; 0]);
        std::fs::remove_dir_all(folder).unwrap();
    }

    #[test]
    fn no_repo_gives_no_action() {
        let mut engine = Engine::new();
        let payload = json!({"session_id": "s", "cwd": "Z:/definitely/not/a/repo", "hook_event_name": "PreToolUse"});
        let plan = handle(&mut engine, "codex", &payload, Utc::now()).unwrap();
        assert_eq!(plan.reply, HookReply::none());
        assert!(plan.db.is_empty());
    }
}
