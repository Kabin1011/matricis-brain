//! Mapping of hook events to coordination events (docs/api-v0.md).
//!
//! `handle` does the work in memory and returns a `Plan`. The `Plan` has the reply for the hook
//! client and a list of database writes. `write_db` applies the writes in one transaction.
//!
//! Rules:
//! - The event log holds metadata only. It never holds prompt text, file content or tool output.
//! - Shell write detection is out of scope for M2. A file watcher comes later.
//! - A session that sends an event before SessionStart is registered at that event.

use crate::paths::{self, GitRoots};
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
/// Maximum length of a session id from a payload.
const MAX_SESSION_ID: usize = 256;
/// Maximum number of overlaps in one context text.
const MAX_LISTED_OVERLAPS: usize = 5;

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
}

/// Result of `handle`.
#[derive(Debug)]
pub struct Plan {
    pub reply: HookReply,
    pub db: Vec<DbWrite>,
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
    fn key(&self) -> String {
        format!(
            "{}|{}|{}|{}",
            self.level,
            self.kind,
            self.other_session,
            self.paths.join(",")
        )
    }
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
            return Ok(Plan {
                reply: HookReply::none(),
                db,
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

    let reply = match event_name.as_str() {
        "SessionStart" => {
            db.push(event(&at, &key, "HOOK_SESSION_START", None, None, None));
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
            // The prompt text is not read, not stored and not sent to the coordinator.
            let reply = prompt_reply(engine, &key, &at);
            db.push(event(&at, &key, "HOOK_PROMPT", None, None, None));
            reply
        }
        "Stop" => {
            heartbeat(engine, &key, &at);
            db.push(event(&at, &key, "HOOK_STOP", None, None, None));
            HookReply::none()
        }
        other => {
            heartbeat(engine, &key, &at);
            let name: String = other
                .chars()
                .filter(|c| c.is_ascii_alphanumeric())
                .take(40)
                .collect();
            db.push(event(
                &at,
                &key,
                "HOOK_OTHER",
                None,
                None,
                Some(json!({"hook_event": name})),
            ));
            HookReply::none()
        }
    };
    db.push(DbWrite::Touch {
        session_id: key,
        at,
    });
    Ok(Plan { reply, db })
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
            "Matricis: {path} is claimed by another live session ({other}, task: {task}). \
             Use a different file, wait, or ask the owner to release it."
        )));
    }
    let warn: Vec<&OverlapInfo> = overlaps.iter().filter(|o| o.level != "BLOCK").collect();
    if warn.is_empty() {
        return HookReply::none();
    }
    for overlap in &warn {
        info.seen.insert(overlap.key());
    }
    HookReply::context(&describe_overlaps(&warn))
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
        "none declared".to_owned()
    } else {
        text.chars().take(200).collect()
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
    let reply = if fresh.is_empty() {
        HookReply::none()
    } else {
        HookReply::context(&describe_overlaps(&fresh))
    };
    let keys: Vec<String> = fresh.iter().map(|o| o.key()).collect();
    info.seen.extend(keys);
    info.overlaps = overlaps;
    reply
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
    fn no_repo_gives_no_action() {
        let mut engine = Engine::new();
        let payload = json!({"session_id": "s", "cwd": "Z:/definitely/not/a/repo", "hook_event_name": "PreToolUse"});
        let plan = handle(&mut engine, "codex", &payload, Utc::now()).unwrap();
        assert_eq!(plan.reply, HookReply::none());
        assert!(plan.db.is_empty());
    }
}
