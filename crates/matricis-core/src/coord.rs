//! Coordination engine. This is a port of spec/reference/coord_model.py.

use chrono::{DateTime, Duration, Utc};
use serde_json::{json, Value};
use std::collections::{BTreeMap, BTreeSet, HashMap, HashSet};

const WRITE_TOOLS: &[&str] = &["edit", "write", "multiedit", "notebookedit", "apply_patch"];
const STOP_WORDS: &[&str] = &[
    "a", "an", "and", "are", "as", "at", "be", "by", "for", "from", "in", "is", "it", "of", "on",
    "or", "that", "the", "to", "with",
];

#[derive(Debug, Clone)]
struct Session {
    repo_id: String,
    state: String,
    last_at: DateTime<Utc>,
}
#[derive(Debug, Clone)]
struct Claim {
    session: String,
    expires_at: DateTime<Utc>,
}
#[derive(Debug, Clone)]
struct Intent {
    session: String,
    task_text: String,
    paths: BTreeSet<String>,
    symbols: BTreeSet<String>,
}
#[derive(Debug, Clone)]
struct Overlap {
    level: String,
    kind: String,
    other_session: String,
    other_task_text: String,
    paths: Vec<String>,
}

#[derive(Debug, Default)]
pub struct Coordinator {
    sessions: HashMap<String, Session>,
    claims: HashMap<(String, String), Claim>,
    intents: Vec<Intent>,
    edges: HashMap<String, HashSet<(String, String)>>,
    next_intent: u32,
}

fn error(message: impl Into<String>) -> Value {
    json!({"error": message.into()})
}
fn string_field<'a>(event: &'a Value, name: &str) -> Result<&'a str, String> {
    event
        .get(name)
        .and_then(Value::as_str)
        .ok_or_else(|| format!("Missing field: {name}"))
}
fn array_field<'a>(event: &'a Value, name: &str) -> Result<&'a Vec<Value>, String> {
    event
        .get(name)
        .and_then(Value::as_array)
        .ok_or_else(|| format!("Missing field: {name}"))
}

fn normalize_path(path: &str) -> String {
    let mut result = Vec::new();
    let replaced = path.replace('\\', "/");
    for part in replaced.split('/') {
        if part.is_empty() || part == "." {
            continue;
        }
        if part == ".." {
            result.pop();
        } else {
            result.push(part);
        }
    }
    result.join("/").to_lowercase()
}

fn parse_time(value: &str) -> Result<DateTime<Utc>, String> {
    let text = if let Some(stripped) = value.strip_suffix('Z') {
        format!("{stripped}+00:00")
    } else {
        value.to_owned()
    };
    if let Ok(parsed) = DateTime::parse_from_rfc3339(&text) {
        return Ok(parsed.with_timezone(&Utc));
    }
    chrono::NaiveDateTime::parse_from_str(&text, "%Y-%m-%dT%H:%M:%S%.f")
        .map(|parsed| DateTime::<Utc>::from_naive_utc_and_offset(parsed, Utc))
        .map_err(|_| format!("Invalid time: {value}"))
}

fn unit(path: &str) -> String {
    let normalized = normalize_path(path);
    let folders: Vec<&str> = normalized.split('/').collect();
    if folders.len() <= 1 {
        return String::new();
    }
    folders[..folders.len() - 1]
        .iter()
        .take(2)
        .copied()
        .collect::<Vec<_>>()
        .join("/")
}
fn words(text: &str) -> BTreeSet<String> {
    text.to_lowercase()
        .split(|c: char| !c.is_ascii_alphanumeric())
        .filter(|word| !word.is_empty() && !STOP_WORDS.contains(word))
        .map(str::to_owned)
        .collect()
}
fn path_set(values: &[Value]) -> Result<BTreeSet<String>, String> {
    values
        .iter()
        .map(|value| {
            value
                .as_str()
                .map(normalize_path)
                .ok_or_else(|| "Invalid path".to_owned())
        })
        .collect()
}
fn string_set(values: &[Value]) -> Result<BTreeSet<String>, String> {
    values
        .iter()
        .map(|value| {
            value
                .as_str()
                .map(|item| item.to_lowercase())
                .ok_or_else(|| "Invalid string".to_owned())
        })
        .collect()
}

impl Coordinator {
    pub fn new() -> Self {
        Self {
            next_intent: 1,
            ..Self::default()
        }
    }
    fn state(&mut self, session: &str, now: DateTime<Utc>) -> Option<String> {
        let item = self.sessions.get_mut(session)?;
        if item.state == "ENDED" || item.state == "EXPIRED" {
            return Some(item.state.clone());
        }
        let age = now.signed_duration_since(item.last_at).num_seconds() as f64 / 60.0;
        if age >= 60.0 {
            item.state = "EXPIRED".to_owned();
            self.claims.retain(|_, claim| claim.session != session);
        } else if age >= 15.0 {
            item.state = "IDLE".to_owned();
        }
        Some(item.state.clone())
    }
    fn evaluate(&mut self, now: DateTime<Utc>) {
        let sessions: Vec<String> = self.sessions.keys().cloned().collect();
        for session in sessions {
            self.state(&session, now);
        }
        self.claims.retain(|_, claim| claim.expires_at > now);
    }
    fn live(&mut self, session: &str, now: DateTime<Utc>) -> bool {
        matches!(self.state(session, now).as_deref(), Some("ACTIVE" | "IDLE"))
    }
    fn intent(&self, session: &str) -> Option<&Intent> {
        self.intents
            .iter()
            .rev()
            .find(|intent| intent.session == session)
    }

    fn overlaps(
        &mut self,
        session: &str,
        repo_id: &str,
        paths: &BTreeSet<String>,
        symbols: &BTreeSet<String>,
        task_text: &str,
        now: DateTime<Utc>,
    ) -> BTreeMap<(String, String, String), Overlap> {
        let current_units: BTreeSet<String> = paths.iter().map(|path| unit(path)).collect();
        let names: Vec<String> = self
            .sessions
            .iter()
            .filter(|(name, item)| name.as_str() != session && item.repo_id == repo_id)
            .map(|(name, _)| name.clone())
            .collect();
        let mut result = BTreeMap::new();
        for other in names {
            if !self.live(&other, now) {
                continue;
            }
            let intent = self.intent(&other).cloned();
            let other_paths = intent
                .as_ref()
                .map(|item| item.paths.clone())
                .unwrap_or_default();
            let claimed: BTreeSet<String> = self
                .claims
                .iter()
                .filter(|((repo, _), claim)| repo == repo_id && claim.session == other)
                .map(|((_, path), _)| path.clone())
                .collect();
            let task = intent
                .as_ref()
                .map(|item| item.task_text.clone())
                .unwrap_or_default();
            let common: BTreeSet<String> = paths.intersection(&other_paths).cloned().collect();
            let other_symbols = intent
                .as_ref()
                .map(|item| item.symbols.clone())
                .unwrap_or_default();
            if !common.is_empty() && !symbols.is_disjoint(&other_symbols) {
                result.insert(
                    ("WARN".to_owned(), "SYMBOL".to_owned(), other.clone()),
                    Overlap {
                        level: "WARN".to_owned(),
                        kind: "SYMBOL".to_owned(),
                        other_session: other.clone(),
                        other_task_text: task.clone(),
                        paths: common.into_iter().collect(),
                    },
                );
            }
            let mut neighbour_paths = BTreeSet::new();
            for other_path in other_paths.union(&claimed) {
                if paths.contains(other_path) || unit(other_path).is_empty() {
                    continue;
                }
                let other_unit = unit(other_path);
                let linked = current_units.iter().any(|current| {
                    let pair = if other_unit <= *current {
                        (other_unit.clone(), current.clone())
                    } else {
                        (current.clone(), other_unit.clone())
                    };
                    self.edges
                        .get(repo_id)
                        .is_some_and(|edges| edges.contains(&pair))
                });
                if current_units.contains(&other_unit) || linked {
                    neighbour_paths.insert(other_path.clone());
                }
            }
            if !neighbour_paths.is_empty() {
                result.insert(
                    ("WARN".to_owned(), "NEIGHBOUR".to_owned(), other.clone()),
                    Overlap {
                        level: "WARN".to_owned(),
                        kind: "NEIGHBOUR".to_owned(),
                        other_session: other.clone(),
                        other_task_text: task.clone(),
                        paths: neighbour_paths.into_iter().collect(),
                    },
                );
            }
            let left = words(task_text);
            let right = words(&task);
            let union: BTreeSet<_> = left.union(&right).cloned().collect();
            if !left.is_empty()
                && !right.is_empty()
                && (left.intersection(&right).count() as f64 / union.len() as f64) >= 0.4
            {
                result.insert(
                    ("WARN".to_owned(), "INTENT_TEXT".to_owned(), other.clone()),
                    Overlap {
                        level: "WARN".to_owned(),
                        kind: "INTENT_TEXT".to_owned(),
                        other_session: other,
                        other_task_text: task,
                        paths: paths.intersection(&other_paths).cloned().collect(),
                    },
                );
            }
        }
        result
    }
    fn overlap_values(overlaps: BTreeMap<(String, String, String), Overlap>) -> Vec<Value> {
        let mut values: Vec<Overlap> = overlaps.into_values().collect();
        values.sort_by(|a, b| {
            (a.level != "BLOCK", &a.kind, &a.other_session).cmp(&(
                b.level != "BLOCK",
                &b.kind,
                &b.other_session,
            ))
        });
        values.into_iter().map(|item| json!({"level": item.level, "kind": item.kind, "other_session": item.other_session, "other_task_text": item.other_task_text, "paths": item.paths})).collect()
    }
    pub fn apply(&mut self, event: &Value) -> Value {
        self.apply_inner(event).unwrap_or_else(error)
    }

    fn apply_inner(&mut self, event: &Value) -> Result<Value, String> {
        let op = string_field(event, "op")?.to_owned();
        let now = parse_time(string_field(event, "at")?)?;
        self.evaluate(now);
        let session = event
            .get("session")
            .and_then(Value::as_str)
            .map(str::to_owned);
        if let Some(name) = session.as_deref() {
            if self.sessions.contains_key(name)
                && !matches!(op.as_str(), "tick" | "fs_write" | "edges")
                && self.live(name, now)
            {
                if let Some(item) = self.sessions.get_mut(name) {
                    item.last_at = now;
                    item.state = "ACTIVE".to_owned();
                }
            }
        }
        match op.as_str() {
            "register" => {
                let name = session.ok_or_else(|| "Missing field: session".to_owned())?;
                self.sessions.insert(
                    name,
                    Session {
                        repo_id: string_field(event, "repo_id")?.to_owned(),
                        state: "ACTIVE".to_owned(),
                        last_at: now,
                    },
                );
                Ok(json!({}))
            }
            "declare_intent" => {
                let name = session.ok_or_else(|| "Missing field: session".to_owned())?;
                let repo = self
                    .sessions
                    .get(&name)
                    .ok_or_else(|| "Unknown session".to_owned())?
                    .repo_id
                    .clone();
                let paths = path_set(array_field(event, "paths")?)?;
                let symbols = string_set(array_field(event, "symbols")?)?;
                let task = string_field(event, "task_text")?.to_owned();
                let id = format!("I{:03}", self.next_intent);
                self.next_intent += 1;
                self.intents.push(Intent {
                    session: name.clone(),
                    task_text: task.clone(),
                    paths: paths.clone(),
                    symbols: symbols.clone(),
                });
                Ok(
                    json!({"intent_id": id, "overlaps": Self::overlap_values(self.overlaps(&name, &repo, &paths, &symbols, &task, now))}),
                )
            }
            "pre_tool" => {
                let name = session.ok_or_else(|| "Missing field: session".to_owned())?;
                let repo = self
                    .sessions
                    .get(&name)
                    .ok_or_else(|| "Unknown session".to_owned())?
                    .repo_id
                    .clone();
                let paths = path_set(array_field(event, "paths")?)?;
                let tool = string_field(event, "tool_name")?.to_lowercase();
                let is_write = WRITE_TOOLS.contains(&tool.as_str());
                let mut overlaps = if is_write {
                    let task = self
                        .intent(&name)
                        .map(|i| i.task_text.clone())
                        .unwrap_or_default();
                    self.overlaps(&name, &repo, &paths, &BTreeSet::new(), &task, now)
                } else {
                    BTreeMap::new()
                };
                for path in &paths {
                    if let Some(claim) = self.claims.get(&(repo.clone(), path.clone())).cloned() {
                        if claim.session != name && self.live(&claim.session, now) && is_write {
                            let task = self
                                .intent(&claim.session)
                                .map(|i| i.task_text.clone())
                                .unwrap_or_default();
                            // One BLOCK for each owner session. It lists all blocked paths, sorted.
                            let block = overlaps
                                .entry((
                                    "BLOCK".to_owned(),
                                    "PATH".to_owned(),
                                    claim.session.clone(),
                                ))
                                .or_insert_with(|| Overlap {
                                    level: "BLOCK".to_owned(),
                                    kind: "PATH".to_owned(),
                                    other_session: claim.session.clone(),
                                    other_task_text: task,
                                    paths: Vec::new(),
                                });
                            if !block.paths.contains(path) {
                                block.paths.push(path.clone());
                                block.paths.sort();
                            }
                        }
                    }
                }
                let blocked = overlaps.values().any(|item| item.level == "BLOCK");
                if is_write && !blocked {
                    for path in &paths {
                        self.claims.insert(
                            (repo.clone(), path.clone()),
                            Claim {
                                session: name.clone(),
                                expires_at: now + Duration::minutes(120),
                            },
                        );
                    }
                }
                Ok(
                    json!({"permission": if blocked {"deny"} else {"allow"}, "overlaps": Self::overlap_values(overlaps)}),
                )
            }
            "post_tool" => Ok(json!({})),
            "fs_write" => {
                let repo = string_field(event, "repo_id")?;
                let path = normalize_path(string_field(event, "path")?);
                let writer = session;
                let names: Vec<String> = self.sessions.keys().cloned().collect();
                let mut owners = BTreeSet::new();
                for other in names {
                    if self
                        .sessions
                        .get(&other)
                        .is_some_and(|item| item.repo_id == repo)
                        && self.live(&other, now)
                        && (self
                            .claims
                            .get(&(repo.to_owned(), path.clone()))
                            .is_some_and(|claim| claim.session == other)
                            || self.intents.iter().any(|intent| {
                                intent.session == other && intent.paths.contains(&path)
                            }))
                    {
                        owners.insert(other);
                    }
                }
                if let Some(name) = writer.as_deref() {
                    owners.remove(name);
                }
                if owners.is_empty() {
                    Ok(json!({"alerts": []}))
                } else {
                    let mut notified = owners.clone();
                    if let Some(name) = writer {
                        notified.insert(name);
                    }
                    Ok(
                        json!({"alerts": [{"sessions": notified.into_iter().collect::<Vec<_>>(), "path": path}]}),
                    )
                }
            }
            "claim" => {
                let name = session.ok_or_else(|| "Missing field: session".to_owned())?;
                let repo = self
                    .sessions
                    .get(&name)
                    .ok_or_else(|| "Unknown session".to_owned())?
                    .repo_id
                    .clone();
                let ttl = event
                    .get("ttl_min")
                    .and_then(Value::as_i64)
                    .unwrap_or(120)
                    .min(480);
                let mut granted = Vec::new();
                let mut blocked = Vec::new();
                for raw in array_field(event, "paths")? {
                    let path =
                        normalize_path(raw.as_str().ok_or_else(|| "Invalid path".to_owned())?);
                    if let Some(claim) = self.claims.get(&(repo.clone(), path.clone())).cloned() {
                        if claim.session != name && self.live(&claim.session, now) {
                            blocked.push(json!({"path": path, "owner": claim.session}));
                            continue;
                        }
                    }
                    self.claims.insert(
                        (repo.clone(), path.clone()),
                        Claim {
                            session: name.clone(),
                            expires_at: now + Duration::minutes(ttl),
                        },
                    );
                    granted.push(path);
                }
                granted.sort();
                blocked.sort_by_key(|item| {
                    (
                        item.get("path")
                            .and_then(Value::as_str)
                            .unwrap_or("")
                            .to_owned(),
                        item.get("owner")
                            .and_then(Value::as_str)
                            .unwrap_or("")
                            .to_owned(),
                    )
                });
                Ok(json!({"granted": granted, "blocked": blocked}))
            }
            "release" => {
                let name = session.ok_or_else(|| "Missing field: session".to_owned())?;
                let repo = self
                    .sessions
                    .get(&name)
                    .ok_or_else(|| "Unknown session".to_owned())?
                    .repo_id
                    .clone();
                let paths = event
                    .get("paths")
                    .ok_or_else(|| "Missing field: paths".to_owned())?;
                let keys: Vec<(String, String)> = if paths.as_str() == Some("all") {
                    self.claims
                        .keys()
                        .filter(|(claim_repo, _)| claim_repo == &repo)
                        .cloned()
                        .collect()
                } else {
                    path_set(paths.as_array().ok_or_else(|| "Invalid paths".to_owned())?)
                        .map(|items| items.into_iter().map(|path| (repo.clone(), path)).collect())?
                };
                let mut released = Vec::new();
                for key in keys {
                    if self
                        .claims
                        .get(&key)
                        .is_some_and(|claim| claim.session == name)
                    {
                        self.claims.remove(&key);
                        released.push(key.1);
                    }
                }
                released.sort();
                Ok(json!({"released": released}))
            }
            "end" => {
                let name = session.ok_or_else(|| "Missing field: session".to_owned())?;
                if let Some(item) = self.sessions.get_mut(&name) {
                    item.state = "ENDED".to_owned();
                }
                self.claims.retain(|_, claim| claim.session != name);
                Ok(json!({}))
            }
            "tick" => {
                let expired: Vec<_> = self
                    .sessions
                    .iter()
                    .filter(|(_, item)| item.state == "EXPIRED")
                    .map(|(name, _)| name.clone())
                    .collect::<BTreeSet<_>>()
                    .into_iter()
                    .collect();
                let idle: Vec<_> = self
                    .sessions
                    .iter()
                    .filter(|(_, item)| item.state == "IDLE")
                    .map(|(name, _)| name.clone())
                    .collect::<BTreeSet<_>>()
                    .into_iter()
                    .collect();
                Ok(json!({"expired": expired, "idle": idle}))
            }
            "edges" => {
                let repo = string_field(event, "repo_id")?.to_owned();
                let mut edges = HashSet::new();
                for edge in array_field(event, "edges")? {
                    let pair = edge.as_array().ok_or_else(|| "Invalid edge".to_owned())?;
                    if pair.len() != 2 {
                        return Err("Invalid edge".to_owned());
                    }
                    let left = pair[0]
                        .as_str()
                        .ok_or_else(|| "Invalid edge".to_owned())?
                        .to_owned();
                    let right = pair[1]
                        .as_str()
                        .ok_or_else(|| "Invalid edge".to_owned())?
                        .to_owned();
                    edges.insert(if left <= right {
                        (left, right)
                    } else {
                        (right, left)
                    });
                }
                self.edges.insert(repo, edges);
                Ok(json!({}))
            }
            _ => Err(format!("Unknown operation: {op}")),
        }
    }
}
