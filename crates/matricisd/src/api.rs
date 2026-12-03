//! HTTP layer of the daemon: state, middleware and endpoints (docs/api-v0.md).

use crate::config::constant_time_eq;
use crate::hooks::{self, Engine, HookError, ShellStep};
use crate::paths;
use crate::shellwrite::{self, SnapshotStore};
use axum::body::Bytes;
use axum::extract::{DefaultBodyLimit, Request, State};
use axum::http::{header, Method, StatusCode};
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

    fn git_timeout(&self) -> Duration {
        Duration::from_millis(self.0.git_timeout_ms.load(Ordering::Relaxed))
    }

    /// Run a function with the database connection. Tests use this to read the event log.
    pub fn with_db<R>(&self, f: impl FnOnce(&Connection) -> R) -> R {
        f(&lock(&self.0.db))
    }

    fn hook_blocking(&self, tool: &str, payload: &Value) -> Result<hooks::HookReply, HookError> {
        let mut plan = {
            let mut engine = lock(&self.0.engine);
            hooks::handle(&mut engine, tool, payload, Utc::now())?
        };
        // The git calls run outside of the engine lock. Other hooks do not wait for them.
        if let Some(step) = plan.shell.take() {
            self.shell_step(step, &mut plan);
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

/// Rule 1 and 2 of the API: no Origin header, and a valid bearer token (except for health).
async fn guard(State(state): State<AppState>, request: Request, next: Next) -> Response {
    if request.headers().contains_key(header::ORIGIN) {
        return error_response(
            StatusCode::FORBIDDEN,
            "FORBIDDEN_ORIGIN",
            "Requests with an Origin header are not allowed.",
            None,
        );
    }
    let is_health = request.method() == Method::GET && request.uri().path() == "/v0/health";
    if !is_health && !bearer_ok(&request, &state.0.token) {
        return error_response(
            StatusCode::UNAUTHORIZED,
            "UNAUTHORIZED",
            "A valid bearer token is required.",
            None,
        );
    }
    next.run(request).await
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

#[derive(Deserialize)]
struct HookRequest {
    tool: String,
    payload: Value,
}

async fn hook(State(state): State<AppState>, body: Bytes) -> Response {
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
    let result =
        tokio::task::spawn_blocking(move || state.hook_blocking(&request.tool, &request.payload))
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
