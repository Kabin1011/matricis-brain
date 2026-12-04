//! HTTP layer of the daemon: state, middleware and endpoints (docs/api-v0.md).

use crate::config::constant_time_eq;
use crate::hooks::{self, Engine, HookError, ShellStep};
use crate::paths;
use crate::shellwrite::{self, SnapshotStore};
use axum::body::Bytes;
use axum::extract::{DefaultBodyLimit, Request, State};
use axum::http::{header, HeaderValue, Method, StatusCode};
use axum::middleware::{self, Next};
use axum::response::{IntoResponse, Response};
use axum::routing::{get, post};
use axum::{Json, Router};
use chrono::Utc;
use matricis_core::{router, store, PROTOCOL_VERSION};
use rusqlite::Connection;
use serde::Deserialize;
use serde_json::{json, Value};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex, MutexGuard};
use std::time::Duration;
use std::time::Instant;
use tokio::sync::Notify;

/// Maximum size of a request body in bytes.
pub const MAX_BODY_BYTES: usize = 4 * 1024 * 1024;
/// Default number of route results.
pub const DEFAULT_K: i64 = 5;
/// Maximum length of a route query in characters.
pub const MAX_QUERY_CHARS: usize = 4000;

struct Shared {
    token: String,
    engine: Mutex<Engine>,
    /// Connection for hook writes. Only short transactions use it.
    db: Mutex<Connection>,
    /// Read-only connection for route and status. It never waits for a writer (WAL).
    read_db: Mutex<Connection>,
    /// Path of the database file. A long job opens its own connection from it.
    db_path: PathBuf,
    /// Snapshots from PreToolUse of shell tools.
    snapshots: Mutex<SnapshotStore>,
    /// Time limit for one git call of the shell-write detection, in milliseconds.
    git_timeout_ms: AtomicU64,
    port: AtomicU64,
    /// Signal for a graceful daemon stop.
    shutdown: Notify,
}

/// State of the daemon. Cloning is cheap.
#[derive(Clone)]
pub struct AppState(Arc<Shared>);

fn lock<T>(mutex: &Mutex<T>) -> MutexGuard<'_, T> {
    // A panic in one request must not stop all later requests.
    mutex.lock().unwrap_or_else(|e| e.into_inner())
}

impl AppState {
    pub fn new(token: String, db_path: PathBuf, conn: Connection, read_conn: Connection) -> Self {
        Self(Arc::new(Shared {
            token,
            engine: Mutex::new(Engine::new()),
            db: Mutex::new(conn),
            read_db: Mutex::new(read_conn),
            db_path,
            snapshots: Mutex::new(SnapshotStore::new()),
            git_timeout_ms: AtomicU64::new(shellwrite::GIT_TIMEOUT.as_millis() as u64),
            port: AtomicU64::new(crate::config::DEFAULT_PORT as u64),
            shutdown: Notify::new(),
        }))
    }

    /// Wait for a graceful stop request.
    pub async fn wait_for_shutdown(self) {
        self.0.shutdown.notified().await;
    }

    fn request_shutdown(&self) {
        self.0.shutdown.notify_one();
    }

    /// Set the time limit of one git call in the shell-write detection.
    pub fn set_git_timeout(&self, timeout: Duration) {
        self.0
            .git_timeout_ms
            .store(timeout.as_millis() as u64, Ordering::Relaxed);
    }

    /// Set the listening port used by the browser route guard.
    pub fn set_port(&self, port: u16) {
        self.0.port.store(port as u64, Ordering::Relaxed);
    }

    fn git_timeout(&self) -> Duration {
        Duration::from_millis(self.0.git_timeout_ms.load(Ordering::Relaxed))
    }

    /// Run a function with the database connection. Tests use this to read the event log.
    pub fn with_db<R>(&self, f: impl FnOnce(&Connection) -> R) -> R {
        f(&lock(&self.0.db))
    }

    fn hook_blocking(
        &self,
        tool: &str,
        payload: &Value,
        started: Instant,
    ) -> Result<hooks::HookReply, HookError> {
        let mut plan = {
            let mut engine = lock(&self.0.engine);
            hooks::handle(&mut engine, tool, payload, Utc::now())?
        };
        // The git calls run outside of the engine lock. Other hooks do not wait for them.
        if let Some(step) = plan.shell.take() {
            self.shell_step(step, &mut plan);
        }
        let duration = started.elapsed().as_micros() as u64;
        for write in &mut plan.db {
            if let hooks::DbWrite::Event { detail, .. } = write {
                let mut value = detail.take().unwrap_or_else(|| json!({}));
                if let Some(object) = value.as_object_mut() {
                    object.insert("dur_us".to_owned(), json!(duration));
                }
                *detail = Some(value);
            }
        }
        if let Err(error) = hooks::write_db(&mut lock(&self.0.db), &plan.db) {
            // The coordinator in memory is the truth. A log error must not change the reply.
            eprintln!("matricisd: database write failed: {error}");
        }
        Ok(plan.reply)
    }

    /// Do the snapshot work of one hook (shell-write detection). Every failure skips detection.
    fn shell_step(&self, step: ShellStep, plan: &mut hooks::Plan) {
        match step {
            ShellStep::Forget { key } => lock(&self.0.snapshots).forget(&key),
            ShellStep::Before {
                key,
                worktree,
                use_id,
            } => {
                let taken_at = Utc::now();
                let snapshot = shellwrite::take_snapshot(Path::new(&worktree), self.git_timeout());
                lock(&self.0.snapshots).put(&key, use_id.as_deref(), taken_at, snapshot);
            }
            ShellStep::After {
                key,
                worktree,
                use_id,
                tool_name,
            } => {
                let stored = lock(&self.0.snapshots).take(&key, use_id.as_deref());
                let Some((taken_at, Some(before))) = stored else {
                    return;
                };
                let Some(after) =
                    shellwrite::take_snapshot(Path::new(&worktree), self.git_timeout())
                else {
                    return;
                };
                let changed = shellwrite::diff(&before, &after);
                if changed.is_empty() {
                    return;
                }
                let outcome = {
                    let mut engine = lock(&self.0.engine);
                    hooks::apply_shell_writes(
                        &mut engine,
                        &key,
                        &tool_name,
                        &changed,
                        taken_at,
                        Utc::now(),
                    )
                };
                plan.db.extend(outcome.db);
                if let Some(text) = outcome.writer_context {
                    plan.reply = hooks::HookReply::context(&text);
                }
            }
        }
    }
}

/// Build the router with all endpoints and the guard middleware.
pub fn app(state: AppState) -> Router {
    Router::new()
        .route("/v0/health", get(health))
        .route("/v0/hook", post(hook))
        .route("/v0/route", post(route))
        .route("/v0/index", post(index))
        .route("/v0/status", get(status))
        .route("/v0/shutdown", post(shutdown))
        .route("/ui", get(ui))
        .route("/v0/ui/graph", get(ui_graph))
        .route("/v0/ui/metrics", get(ui_metrics))
        .layer(DefaultBodyLimit::max(MAX_BODY_BYTES))
        .layer(middleware::from_fn_with_state(state.clone(), guard))
        .with_state(state)
}

fn error_response(
    status: StatusCode,
    code: &str,
    message: &str,
    pointer: Option<&str>,
) -> Response {
    let message: String = message.chars().take(300).collect();
    let mut body = json!({"protocol_version": PROTOCOL_VERSION, "error": code, "message": message});
    if let Some(pointer) = pointer {
        body["pointer"] = json!(pointer);
    }
    (status, Json(body)).into_response()
}

fn invalid(pointer: &str, message: &str) -> Response {
    error_response(
        StatusCode::BAD_REQUEST,
        "SCHEMA_INVALID",
        message,
        Some(pointer),
    )
}

/// Check request origin, host and bearer access.
async fn guard(State(state): State<AppState>, request: Request, next: Next) -> Response {
    let path = request.uri().path();
    let browser_route = path == "/ui" || path.starts_with("/v0/ui/");
    if browser_route
        && !local_browser_headers(&request, state.0.port.load(Ordering::Relaxed) as u16)
    {
        return error_response(
            StatusCode::FORBIDDEN,
            "FORBIDDEN_BROWSER",
            "The browser host or origin is not local.",
            None,
        );
    }
    if !browser_route && request.headers().contains_key(header::ORIGIN) {
        return error_response(
            StatusCode::FORBIDDEN,
            "FORBIDDEN_ORIGIN",
            "Requests with an Origin header are not allowed.",
            None,
        );
    }
    let is_health = request.method() == Method::GET && request.uri().path() == "/v0/health";
    let is_ui = path == "/ui";
    if !is_health && !is_ui && !bearer_ok(&request, &state.0.token) {
        return error_response(
            StatusCode::UNAUTHORIZED,
            "UNAUTHORIZED",
            "A valid bearer token is required.",
            None,
        );
    }
    next.run(request).await
}

fn local_browser_headers(request: &Request, port: u16) -> bool {
    let host_ok = request
        .headers()
        .get(header::HOST)
        .and_then(|v| v.to_str().ok())
        .is_some_and(|host| {
            host == format!("127.0.0.1:{port}") || host == format!("localhost:{port}")
        });
    let origin_ok = request
        .headers()
        .get(header::ORIGIN)
        .and_then(|v| v.to_str().ok())
        .is_none_or(|origin| {
            origin == format!("http://127.0.0.1:{port}")
                || origin == format!("http://localhost:{port}")
        });
    host_ok && origin_ok
}

fn bearer_ok(request: &Request, token: &str) -> bool {
    let Some(value) = request
        .headers()
        .get(header::AUTHORIZATION)
        .and_then(|v| v.to_str().ok())
    else {
        return false;
    };
    let Some((scheme, given)) = value.split_once(' ') else {
        return false;
    };
    scheme.eq_ignore_ascii_case("bearer")
        && constant_time_eq(given.trim().as_bytes(), token.as_bytes())
}

async fn health() -> Json<Value> {
    Json(json!({"protocol_version": PROTOCOL_VERSION, "status": "ok"}))
}

async fn shutdown(State(state): State<AppState>) -> Json<Value> {
    state.request_shutdown();
    Json(json!({"protocol_version": PROTOCOL_VERSION, "stopping": true}))
}

static UI_HTML: &str = include_str!("../ui/index.html");

async fn ui() -> Response {
    let mut response = Response::new(UI_HTML.into());
    response.headers_mut().insert(
        header::CONTENT_TYPE,
        HeaderValue::from_static("text/html; charset=utf-8"),
    );
    response.headers_mut().insert(header::CONTENT_SECURITY_POLICY, HeaderValue::from_static("default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; connect-src 'self'; img-src 'self' data:"));
    response
        .headers_mut()
        .insert("x-frame-options", HeaderValue::from_static("DENY"));
    // The page is embedded in the binary. After an update, the browser must not show an old copy.
    response
        .headers_mut()
        .insert(header::CACHE_CONTROL, HeaderValue::from_static("no-store"));
    response
}

async fn ui_graph(State(state): State<AppState>) -> Response {
    let result = tokio::task::spawn_blocking(move || {
        let now = Utc::now();
        let engine = lock(&state.0.engine);
        let mut nodes = Vec::new();
        let mut edges = Vec::new();
        let mut seen = std::collections::HashSet::new();
        let add_node = |nodes: &mut Vec<Value>, seen: &mut std::collections::HashSet<String>, id: String, kind: &str, label: String, state: Option<&str>| {
            if seen.insert(id.clone()) {
                nodes.push(json!({"id": id, "type": kind, "label": label, "state": state}));
            }
        };
        for (session, info) in &engine.sessions {
            let session_state = info.state_at(now);
            if session_state == "EXPIRED" { continue; }
            let sid = format!("session:{session}");
            add_node(&mut nodes, &mut seen, sid.clone(), "session", session.clone(), Some(session_state));
            if let Some(node) = nodes.iter_mut().find(|node| node["id"] == sid) {
                node["tool"] = json!(info.tool);
            }
            let rid = format!("repo:{}", info.repo_id);
            add_node(&mut nodes, &mut seen, rid.clone(), "repo", info.repo_id.clone(), None);
            edges.push(json!({"source": sid, "target": rid, "kind": "session_repo"}));
            for claim in info.claims.values().filter(|claim| claim.expires_at > now) {
                let file = format!("file:{}:{}", info.repo_id, claim.rel_path);
                add_node(&mut nodes, &mut seen, file.clone(), "file", claim.rel_path.clone(), None);
                edges.push(json!({"source": format!("session:{session}"), "target": file.clone(), "kind": "claimed"}));
                let folder_path = claim.rel_path.rsplit_once('/').map(|v| v.0).unwrap_or("");
                if !folder_path.is_empty() {
                    let folder = format!("folder:{}:{}", info.repo_id, folder_path);
                    add_node(&mut nodes, &mut seen, folder.clone(), "folder", folder_path.to_owned(), None);
                    edges.push(json!({"source": format!("file:{}:{}", info.repo_id, claim.rel_path), "target": folder.clone(), "kind": "folder"}));
                    edges.push(json!({"source": folder, "target": rid, "kind": "repo"}));
                } else {
                    edges.push(json!({"source": file, "target": rid, "kind": "repo"}));
                }
            }
            for overlap in &info.overlaps {
                let marker = format!("overlap:{session}:{}:{}", overlap.level, overlap.other_session);
                add_node(&mut nodes, &mut seen, marker.clone(), "overlap", overlap.level.clone(), Some(&overlap.level));
                edges.push(json!({"source": format!("session:{session}"), "target": marker, "kind": overlap.level}));
                edges.push(json!({"source": format!("session:{session}"), "target": format!("session:{}", overlap.other_session), "kind": overlap.level}));
            }
        }
        let conn = lock(&state.0.read_db);
        let mut stmt = conn.prepare("SELECT kind, session_id, rel_path, detail FROM event WHERE event_id > (SELECT COALESCE(MAX(event_id), 0) - 500 FROM event) AND kind IN ('ALERT','BLOCK','OVERLAP')").map_err(|e| e.to_string())?;
        let events = stmt.query_map([], |row| Ok((row.get::<_, String>(0)?, row.get::<_, Option<String>>(1)?, row.get::<_, Option<String>>(2)?, row.get::<_, Option<String>>(3)?))).map_err(|e| e.to_string())?;
        for row in events {
            let (kind, session, path, _) = row.map_err(|e| e.to_string())?;
            let Some(session) = session else { continue; };
            let id = format!("alert:{session}:{kind}:{}", path.as_deref().unwrap_or(""));
            add_node(&mut nodes, &mut seen, id.clone(), "alert", kind.clone(), Some(&kind));
            edges.push(json!({"source": format!("session:{session}"), "target": id, "kind": kind}));
        }
        Ok::<Value, String>(json!({"protocol_version": PROTOCOL_VERSION, "nodes": nodes, "edges": edges}))
    }).await;
    match result {
        Ok(Ok(value)) => Json(value).into_response(),
        Ok(Err(error)) => {
            error_response(StatusCode::INTERNAL_SERVER_ERROR, "INTERNAL", &error, None)
        }
        Err(_) => error_response(
            StatusCode::INTERNAL_SERVER_ERROR,
            "INTERNAL",
            "The graph handler failed.",
            None,
        ),
    }
}

async fn ui_metrics(State(state): State<AppState>) -> Response {
    let result = tokio::task::spawn_blocking(move || {
        let conn = lock(&state.0.read_db);
        let hourly = latency_groups(&conn, "%Y-%m-%dT%H").map_err(|e| e.to_string())?;
        let daily = latency_groups(&conn, "%Y-%m-%d").map_err(|e| e.to_string())?;
        let counts = event_counts(&conn).map_err(|e| e.to_string())?;
        let snapshot = lock(&state.0.engine).snapshot(Utc::now());
        let sessions = live_sessions_count(&conn).map_err(|e| e.to_string())?;
        let claims = snapshot["claims"].as_array().map_or(0, Vec::len);
        let eval = read_router_eval(&state.0.db_path);
        Ok::<Value, String>(json!({"protocol_version": PROTOCOL_VERSION, "latency": {"hour": hourly, "day": daily}, "events": counts, "totals": {"live_sessions": sessions, "claims": claims}, "router_evaluation": eval}))
    }).await;
    match result {
        Ok(Ok(value)) => Json(value).into_response(),
        Ok(Err(error)) => {
            error_response(StatusCode::INTERNAL_SERVER_ERROR, "INTERNAL", &error, None)
        }
        Err(_) => error_response(
            StatusCode::INTERNAL_SERVER_ERROR,
            "INTERNAL",
            "The metrics handler failed.",
            None,
        ),
    }
}

fn latency_groups(conn: &Connection, format: &str) -> rusqlite::Result<Vec<Value>> {
    let age = if format.contains('H') {
        "-24 hours"
    } else {
        "-14 days"
    };
    let mut stmt = conn.prepare("SELECT strftime(?1, at), json_extract(detail, '$.dur_us') FROM event WHERE json_extract(detail, '$.dur_us') IS NOT NULL AND at >= datetime('now', ?2) ORDER BY 1, 2")?;
    let rows = stmt.query_map(rusqlite::params![format, age], |row| {
        Ok((row.get::<_, String>(0)?, row.get::<_, i64>(1)?))
    })?;
    let mut grouped: std::collections::BTreeMap<String, Vec<i64>> =
        std::collections::BTreeMap::new();
    for row in rows {
        let (bucket, value) = row?;
        grouped.entry(bucket).or_default().push(value);
    }
    Ok(grouped
        .into_iter()
        .map(|(at, values)| {
            let p = |part: usize| values[((values.len() - 1) * part) / 100].max(0);
            json!({"at": at, "p50": p(50), "p95": p(95), "count": values.len()})
        })
        .collect())
}

fn event_counts(conn: &Connection) -> rusqlite::Result<Vec<Value>> {
    let mut stmt = conn.prepare("SELECT strftime('%Y-%m-%d', at), kind, COUNT(*) FROM event WHERE at >= datetime('now', '-14 days') GROUP BY 1, 2 ORDER BY 1, 2")?;
    let rows = stmt.query_map([], |row| Ok(json!({"at": row.get::<_, String>(0)?, "kind": row.get::<_, String>(1)?, "count": row.get::<_, i64>(2)?})))?;
    rows.collect()
}

fn live_sessions_count(conn: &Connection) -> rusqlite::Result<usize> {
    conn.query_row(
        "SELECT COUNT(*) FROM session WHERE state IN ('ACTIVE','IDLE')",
        [],
        |row| row.get::<_, i64>(0),
    )
    .map(|n| n as usize)
}

fn read_router_eval(path: &Path) -> Value {
    std::fs::read_to_string(path.parent().unwrap_or(path).join("bench/router-eval.json"))
        .ok()
        .and_then(|text| serde_json::from_str(&text).ok())
        .unwrap_or_else(|| json!([]))
}

#[derive(Deserialize)]
struct HookRequest {
    tool: String,
    payload: Value,
}

async fn hook(State(state): State<AppState>, body: Bytes) -> Response {
    let started = Instant::now();
    let request: HookRequest = match serde_json::from_slice(&body) {
        Ok(request) => request,
        Err(error) => return invalid("", &format!("Body is not a valid hook request: {error}")),
    };
    if request.tool != "claude_code" && request.tool != "codex" {
        return invalid("/tool", "The tool must be claude_code or codex.");
    }
    if !request.payload.is_object() {
        return invalid("/payload", "The payload must be a JSON object.");
    }
    let result = tokio::task::spawn_blocking(move || {
        state.hook_blocking(&request.tool, &request.payload, started)
    })
    .await;
    match result {
        Ok(Ok(reply)) => Json(reply).into_response(),
        Ok(Err(error)) => invalid(error.pointer, &error.message),
        Err(_) => error_response(
            StatusCode::INTERNAL_SERVER_ERROR,
            "INTERNAL",
            "The hook handler failed.",
            None,
        ),
    }
}

#[derive(Deserialize)]
struct RouteRequest {
    query: String,
    repo_id: Option<String>,
    k: Option<i64>,
}

async fn route(State(state): State<AppState>, body: Bytes) -> Response {
    let request: RouteRequest = match serde_json::from_slice(&body) {
        Ok(request) => request,
        Err(error) => return invalid("", &format!("Body is not a valid route request: {error}")),
    };
    if request.query.chars().count() > MAX_QUERY_CHARS {
        return error_response(
            StatusCode::BAD_REQUEST,
            "TEXT_TOO_LONG",
            "The query is too long.",
            Some("/query"),
        );
    }
    let k = request.k.unwrap_or(DEFAULT_K);
    if !(router::MIN_K as i64..=router::MAX_K as i64).contains(&k) {
        return invalid("/k", "The value k must be from 1 to 10.");
    }
    let result = tokio::task::spawn_blocking(move || {
        let conn = lock(&state.0.read_db);
        router::route(
            &conn,
            &request.query,
            k as usize,
            request.repo_id.as_deref(),
        )
    })
    .await;
    match result {
        Ok(Ok(items)) => {
            Json(json!({"protocol_version": PROTOCOL_VERSION, "results": items})).into_response()
        }
        Ok(Err(message)) => error_response(
            StatusCode::INTERNAL_SERVER_ERROR,
            "INDEX_NOT_READY",
            &message,
            None,
        ),
        Err(_) => error_response(
            StatusCode::INTERNAL_SERVER_ERROR,
            "INTERNAL",
            "The router failed.",
            None,
        ),
    }
}

#[derive(Deserialize)]
struct IndexRequest {
    repo_root: String,
}

async fn index(State(state): State<AppState>, body: Bytes) -> Response {
    let request: IndexRequest = match serde_json::from_slice(&body) {
        Ok(request) => request,
        Err(error) => return invalid("", &format!("Body is not a valid index request: {error}")),
    };
    // A linked worktree is indexed as its main repo. This keeps the repo_id equal to the hook repo_id.
    let Some(roots) = paths::find_roots(&request.repo_root) else {
        return error_response(
            StatusCode::BAD_REQUEST,
            "NO_REPO",
            "No git repo found at repo_root.",
            Some("/repo_root"),
        );
    };
    // The index build has its own connection. It does not hold the hook write lock.
    let result = tokio::task::spawn_blocking(move || {
        let conn = store::open_secondary(&state.0.db_path).map_err(|e| e.to_string())?;
        router::index_repo_stats(&conn, Path::new(&roots.main))
    })
    .await;
    match result {
        Ok(Ok(stats)) => {
            Json(json!({"protocol_version": PROTOCOL_VERSION, "repo_id": stats.repo_id, "units": stats.units})).into_response()
        }
        Ok(Err(message)) => error_response(StatusCode::INTERNAL_SERVER_ERROR, "INDEX_NOT_READY", &message, None),
        Err(_) => error_response(StatusCode::INTERNAL_SERVER_ERROR, "INTERNAL", "The indexer failed.", None),
    }
}

async fn status(State(state): State<AppState>) -> Response {
    let result = tokio::task::spawn_blocking(move || {
        let now = Utc::now();
        // Claims and overlaps come from the daemon tracker. The coordinator has no getter for them.
        let mut body = lock(&state.0.engine).snapshot(now);
        let sessions = {
            let conn = lock(&state.0.read_db);
            live_sessions(&conn, now)
        };
        body["protocol_version"] = json!(PROTOCOL_VERSION);
        body["sessions"] = sessions.map_err(|e| e.to_string())?;
        Ok::<Value, String>(body)
    })
    .await;
    match result {
        Ok(Ok(body)) => Json(body).into_response(),
        Ok(Err(message)) => error_response(
            StatusCode::INTERNAL_SERVER_ERROR,
            "INTERNAL",
            &message,
            None,
        ),
        Err(_) => error_response(
            StatusCode::INTERNAL_SERVER_ERROR,
            "INTERNAL",
            "The status handler failed.",
            None,
        ),
    }
}

/// Read the live sessions from the session table. The state follows the age of `last_seen_at`.
fn live_sessions(conn: &Connection, now: chrono::DateTime<Utc>) -> rusqlite::Result<Value> {
    let mut stmt = conn.prepare(
        "SELECT session_id, tool, repo_id, worktree, branch, state, started_at, last_seen_at \
         FROM session WHERE state IN ('ACTIVE','IDLE') ORDER BY session_id",
    )?;
    let rows = stmt.query_map([], |row| {
        let last_seen: String = row.get(7)?;
        let age_min = chrono::DateTime::parse_from_rfc3339(&last_seen)
            .map(|t| {
                now.signed_duration_since(t.with_timezone(&Utc))
                    .num_minutes()
            })
            .unwrap_or(0);
        let state = if age_min >= 60 {
            "EXPIRED"
        } else if age_min >= 15 {
            "IDLE"
        } else {
            "ACTIVE"
        };
        Ok(json!({
            "session_id": row.get::<_, String>(0)?,
            "tool": row.get::<_, String>(1)?,
            "repo_id": row.get::<_, String>(2)?,
            "worktree": row.get::<_, String>(3)?,
            "branch": row.get::<_, Option<String>>(4)?,
            "state": state,
            "started_at": row.get::<_, String>(6)?,
            "last_seen_at": last_seen,
        }))
    })?;
    let all: Vec<Value> = rows.collect::<Result<_, _>>()?;
    Ok(Value::Array(
        all.into_iter()
            .filter(|s| s["state"] != "EXPIRED")
            .collect(),
    ))
}
