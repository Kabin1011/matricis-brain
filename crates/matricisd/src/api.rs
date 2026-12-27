//! HTTP layer of the daemon: state, middleware and endpoints (docs/api-v0.md).

use crate::activity;
use crate::asks::{Asks, Next as AskNext};
use crate::config::constant_time_eq;
use crate::hooks::{self, Engine, HookError, ShellStep};
use crate::pages;
use crate::paths;
use crate::sessions::Sessions;
use crate::shellwrite::{self, SnapshotStore};
use crate::tasks;
use axum::body::Bytes;
use axum::extract::{DefaultBodyLimit, Request, State};
use axum::http::{header, Method, StatusCode};
use axum::middleware::{self, Next};
use axum::response::{IntoResponse, Response};
use axum::routing::{get, post};
use axum::{Json, Router};
use chrono::Utc;
use matricis_core::history::History;
use matricis_core::{router, store, PROTOCOL_VERSION};
use rusqlite::Connection;
use serde::Deserialize;
use serde_json::{json, Value};
use std::collections::HashMap;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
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
/// Number of route results that UserPromptSubmit injection adds.
pub const ROUTE_INJECT_K: usize = 3;
/// Maximum characters of the description of one injected route result.
const ROUTE_INJECT_TEXT_CHARS: usize = 120;
/// A hook handler that runs longer than this time counts as stuck.
pub const HOOK_STUCK_AFTER: Duration = Duration::from_secs(10);
/// Maximum number of hook handlers that run at the same time. Above it, a hook gets the reply
/// "none" at once and no work is done. This stops a stuck handler from using all blocking threads.
pub const MAX_HOOKS_IN_FLIGHT: usize = 64;

/// One hook handler that runs now. Metadata only: no prompt, path or tool input.
struct InFlight {
    started: Instant,
    event: String,
    stage: &'static str,
}

/// Records a running hook handler. Drop removes the record.
pub struct HookTrack {
    state: AppState,
    id: u64,
}

impl HookTrack {
    /// Set the step that the handler does now: engine, shell, db or inject.
    fn stage(&self, stage: &'static str) {
        if let Some(entry) = lock(&self.state.0.hooks_in_flight).get_mut(&self.id) {
            entry.stage = stage;
        }
    }
}

impl Drop for HookTrack {
    fn drop(&mut self) {
        lock(&self.state.0.hooks_in_flight).remove(&self.id);
    }
}

pub(crate) struct Shared {
    pub(crate) token: String,
    pub(crate) config_dir: PathBuf,
    pub(crate) engine: Mutex<Engine>,
    /// Connection for hook writes. Only short transactions use it.
    db: Mutex<Connection>,
    /// Read-only connection for route and status. It never waits for a writer (WAL).
    pub(crate) read_db: Mutex<Connection>,
    /// Path of the database file. A long job opens its own connection from it.
    pub(crate) db_path: PathBuf,
    /// Snapshots from PreToolUse of shell tools.
    snapshots: Mutex<SnapshotStore>,
    /// Time limit for one git call of the shell-write detection, in milliseconds.
    git_timeout_ms: AtomicU64,
    /// Default for route injection when the hook request does not say it.
    route_inject: AtomicBool,
    /// Data folder of the intake bot. The daemon only reads it.
    pub(crate) intake_dir: Mutex<PathBuf>,
    /// Change time of the newest Claude Code session file, and the time of the search.
    last_session: Mutex<Option<(Instant, Option<i64>)>>,
    /// Facts of the file versions that the changes page read. Only the changes page uses this lock,
    /// so a slow repository cannot delay a hook. It also permits only one such job at a time.
    pub(crate) history: Mutex<History>,
    port: AtomicU64,
    /// Hook handlers that run now, by id. Only short locks use it, never together with another lock.
    hooks_in_flight: Mutex<HashMap<u64, InFlight>>,
    next_hook_id: AtomicU64,
    /// What each session does now. Only short locks use it.
    pub(crate) sessions: Sessions,
    /// Questions, plans, permissions and reports that wait for the owner. Only short locks use it.
    pub(crate) asks: Asks,
    /// The app gives this key to the bot and to the daemon. Without it, no order of the owner counts (D-051).
    pub(crate) order_key: Mutex<Vec<u8>>,
    /// Signal for a graceful daemon stop.
    shutdown: Notify,
}

/// State of the daemon. Cloning is cheap.
#[derive(Clone)]
pub struct AppState(pub(crate) Arc<Shared>);

pub(crate) fn lock<T>(mutex: &Mutex<T>) -> MutexGuard<'_, T> {
    // A panic in one request must not stop all later requests.
    mutex.lock().unwrap_or_else(|e| e.into_inner())
}

impl AppState {
    pub fn new(
        token: String,
        config_dir: PathBuf,
        db_path: PathBuf,
        conn: Connection,
        read_conn: Connection,
    ) -> Self {
        Self(Arc::new(Shared {
            token,
            config_dir,
            engine: Mutex::new(Engine::new()),
            db: Mutex::new(conn),
            read_db: Mutex::new(read_conn),
            db_path,
            snapshots: Mutex::new(SnapshotStore::new()),
            git_timeout_ms: AtomicU64::new(shellwrite::GIT_TIMEOUT.as_millis() as u64),
            route_inject: AtomicBool::new(false),
            intake_dir: Mutex::new(PathBuf::new()),
            last_session: Mutex::new(None),
            history: Mutex::new(History::default()),
            port: AtomicU64::new(crate::config::DEFAULT_PORT as u64),
            hooks_in_flight: Mutex::new(HashMap::new()),
            next_hook_id: AtomicU64::new(1),
            sessions: Sessions::default(),
            asks: Asks::default(),
            order_key: Mutex::new(Vec::new()),
            shutdown: Notify::new(),
        }))
    }

    /// Record the start of a hook handler.
    pub fn track_hook(&self, event: &str) -> HookTrack {
        let id = self.0.next_hook_id.fetch_add(1, Ordering::Relaxed);
        let entry = InFlight {
            started: Instant::now(),
            event: event.chars().take(40).collect(),
            stage: "queued",
        };
        lock(&self.0.hooks_in_flight).insert(id, entry);
        HookTrack {
            state: self.clone(),
            id,
        }
    }

    /// Number of hook handlers that run now.
    pub fn hooks_in_flight(&self) -> usize {
        lock(&self.0.hooks_in_flight).len()
    }

    /// Hook handlers that run longer than `HOOK_STUCK_AFTER`, oldest first (at most 10).
    pub fn stuck_hooks(&self) -> Vec<Value> {
        self.hooks_older_than(HOOK_STUCK_AFTER)
    }

    /// Hook handlers that run longer than `limit`, oldest first (at most 10).
    pub fn hooks_older_than(&self, limit: Duration) -> Vec<Value> {
        let now = Instant::now();
        let mut stuck: Vec<(u64, Value)> = lock(&self.0.hooks_in_flight)
            .values()
            .filter_map(|entry| {
                let age = now.saturating_duration_since(entry.started);
                (age >= limit).then(|| {
                    (
                        age.as_secs(),
                        json!({"event": entry.event, "stage": entry.stage, "age_s": age.as_secs()}),
                    )
                })
            })
            .collect();
        stuck.sort_by_key(|item| std::cmp::Reverse(item.0));
        stuck.into_iter().take(10).map(|(_, value)| value).collect()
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

    /// Set the default for route injection in UserPromptSubmit (config `route_inject`).
    pub fn set_route_inject(&self, on: bool) {
        self.0.route_inject.store(on, Ordering::Relaxed);
    }

    /// Add the top route results for the prompt to a UserPromptSubmit reply.
    /// The prompt is read only for the route. It is never stored. Each failure skips the injection.
    fn inject_route(&self, tool: &str, payload: &Value, reply: &mut hooks::HookReply) {
        if payload.get("hook_event_name").and_then(Value::as_str) != Some("UserPromptSubmit")
            || reply.action == "deny"
        {
            return;
        }
        let Some(prompt) = payload.get("prompt").and_then(Value::as_str) else {
            return;
        };
        let query: String = prompt.chars().take(MAX_QUERY_CHARS).collect();
        if query.trim().is_empty() {
            return;
        }
        let Some(cwd) = payload.get("cwd").and_then(Value::as_str) else {
            return;
        };
        let Some(roots) = paths::find_roots(&paths::clean(cwd)) else {
            return;
        };
        let repo_id = router::repo_id_for(Path::new(&roots.main));
        let started = Instant::now();
        let items = {
            let conn = lock(&self.0.read_db);
            router::route(&conn, &query, ROUTE_INJECT_K, Some(&repo_id))
        };
        let Ok(items) = items else {
            return;
        };
        let text = route_inject_text(&items);
        let session = payload
            .get("session_id")
            .and_then(Value::as_str)
            .map(|id| format!("{tool}:{id}"));
        let detail = json!({
            "results": items.iter().filter(|item| item.score > 0.0).count(),
            "dur_us": started.elapsed().as_micros() as u64,
        });
        let _ = hooks::write_db(
            &mut lock(&self.0.db),
            &[hooks::DbWrite::Event {
                at: Utc::now().to_rfc3339(),
                session_id: session,
                kind: "ROUTE_INJECT",
                rel_path: None,
                tool_name: None,
                detail: Some(detail),
            }],
        );
        if let Some(text) = text {
            hooks::append_context(reply, &text);
        }
    }

    /// Set the data folder of the intake bot.
    pub fn set_intake_dir(&self, folder: PathBuf) {
        *lock(&self.0.intake_dir) = folder;
    }

    pub(crate) fn last_session_change(&self) -> Option<i64> {
        let mut cache = lock(&self.0.last_session);
        if let Some((at, value)) = *cache {
            if at.elapsed() < activity::CACHE {
                return value;
            }
        }
        let value =
            activity::claude_projects().and_then(|folder| activity::last_session_change(&folder));
        *cache = Some((Instant::now(), value));
        value
    }

    /// Set the listening port used by the browser route guard.
    pub fn set_port(&self, port: u16) {
        self.0.port.store(port as u64, Ordering::Relaxed);
    }

    /// Set the key that signs the orders of the owner.
    pub fn set_order_key(&self, key: &str) {
        *lock(&self.0.order_key) = key.trim().as_bytes().to_vec();
    }

    pub fn token_fingerprint(&self) -> String {
        crate::config::token_fingerprint(&self.0.token)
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
        track: &HookTrack,
    ) -> Result<hooks::HookReply, HookError> {
        track.stage("engine");
        let mut plan = {
            let mut engine = lock(&self.0.engine);
            hooks::handle(&mut engine, tool, payload, Utc::now())?
        };
        self.0.sessions.note(&plan.db, payload);
        self.0.asks.event(payload);
        // The git calls run outside of the engine lock. Other hooks do not wait for them.
        if let Some(step) = plan.shell.take() {
            track.stage("shell");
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
        track.stage("db");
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
        .route("/v0/ask", post(ask))
        .route("/v0/route", post(route))
        .route("/v0/index", post(index))
        .route("/v0/status", get(status))
        .route("/v0/shutdown", post(shutdown))
        .merge(pages::routes())
        .layer(DefaultBodyLimit::max(MAX_BODY_BYTES))
        .layer(middleware::from_fn_with_state(state.clone(), guard))
        .with_state(state)
}

pub(crate) fn error_response(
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
    let is_ui = matches!(path, "/ui" | "/ui/changes" | "/ui/diagnostics");
    let browser_route = is_ui || path.starts_with("/v0/ui/");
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

async fn health(State(state): State<AppState>) -> Json<Value> {
    let stuck = state.stuck_hooks();
    let status = if stuck.is_empty() { "ok" } else { "stuck" };
    Json(json!({
        "protocol_version": PROTOCOL_VERSION,
        "status": status,
        "version": matricis_core::VERSION,
        "token_fingerprint": crate::config::token_fingerprint(&state.0.token),
        "order_key": crate::config::token_fingerprint(&String::from_utf8_lossy(&lock(&state.0.order_key))),
        "config_dir": state.0.config_dir,
        "hooks_in_flight": state.hooks_in_flight(),
        "hooks_stuck": stuck,
    }))
}

async fn shutdown(State(state): State<AppState>) -> Json<Value> {
    state.request_shutdown();
    Json(json!({"protocol_version": PROTOCOL_VERSION, "stopping": true}))
}

#[derive(Deserialize)]
struct HookRequest {
    tool: String,
    payload: Value,
    /// Route injection for this request. `None` uses the config default.
    #[serde(default)]
    route_inject: Option<bool>,
}

/// Text of an injected route. `None` if no result has a positive score.
pub fn route_inject_text(items: &[router::RouteItem]) -> Option<String> {
    let parts: Vec<String> = items
        .iter()
        .filter(|item| item.score > 0.0)
        .map(|item| {
            let about = item
                .behaviour
                .as_deref()
                .filter(|text| !text.trim().is_empty())
                .unwrap_or(&item.summary);
            let about: String = about.chars().take(ROUTE_INJECT_TEXT_CHARS).collect();
            format!(
                "{} (score {:.2}): {}",
                item.rel_path,
                item.score,
                about.trim()
            )
        })
        .collect();
    if parts.is_empty() {
        return None;
    }
    Some(format!(
        "Matricis route for this prompt (folders, best first): {}. Suggested start for the search. Verify before you edit.",
        parts.join("; ")
    ))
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
    let inject = request
        .route_inject
        .unwrap_or_else(|| state.0.route_inject.load(Ordering::Relaxed));
    if state.hooks_in_flight() >= MAX_HOOKS_IN_FLIGHT {
        // Fail open. Do not start more blocking work while earlier handlers do not end.
        return Json(hooks::HookReply::none()).into_response();
    }
    let event = request
        .payload
        .get("hook_event_name")
        .and_then(Value::as_str)
        .unwrap_or("")
        .to_owned();
    let track = state.track_hook(&event);
    let result = tokio::task::spawn_blocking(move || {
        let mut reply = state.hook_blocking(&request.tool, &request.payload, started, &track)?;
        if inject {
            track.stage("inject");
            state.inject_route(&request.tool, &request.payload, &mut reply);
        }
        Ok::<_, HookError>(reply)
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

/// Tell the hook of an item that waits for the owner what it does next. Each error ends the hook, and the owner answers in
/// Claude Code. This route takes no answer (D-022): the answer comes from the database of the bot, with a signature.
async fn ask(State(state): State<AppState>, body: Bytes) -> Response {
    let Ok(request) = serde_json::from_slice::<HookRequest>(&body) else {
        return invalid("", "Body is not a valid hook request.");
    };
    let work = move || {
        let found = crate::asks::session_of(&request.payload);
        let Some((session, id)) = found.filter(|_| request.tool == "claude_code") else {
            return AskNext::End;
        };
        let (folder, key) = (
            lock(&state.0.intake_dir).clone(),
            lock(&state.0.order_key).clone(),
        );
        // The bot writes to the database at this moment, for example. The next request comes soon.
        let log_key = format!("claude_code:{session}");
        let wrote = |after| state.with_db(|log| crate::sessions::wrote_after(log, &log_key, after));
        let Ok(task) = tasks::task_of(&folder, &key, session, id, wrote) else {
            return AskNext::Wait;
        };
        let (asks, now) = (&state.0.asks, Instant::now());
        if let Some(old) = asks.replaced(&request.payload) {
            match tasks::task_of(&folder, &key, session, &old, |_| true) {
                Ok(crate::asks::Task::Open(Some(order))) => asks.late(session, order, now),
                Ok(_) => {}
                Err(_) => return AskNext::Wait,
            }
        }
        asks.next(&request.payload, task, now)
    };
    let reply = match tokio::task::spawn_blocking(work).await {
        Ok(AskNext::Wait) => json!({"action": "wait"}),
        Ok(AskNext::Answer(answers)) => json!({"action": "answer", "answers": answers}),
        Ok(AskNext::Allow) => json!({"action": "allow"}),
        Ok(AskNext::Deny(words)) => json!({"action": "deny", "words": words}),
        Ok(AskNext::Wake) => json!({"action": "wake"}),
        Ok(AskNext::Close) => json!({"action": "close"}),
        Ok(AskNext::End) | Err(_) => json!({"action": "none"}),
    };
    Json(reply).into_response()
}

#[derive(Deserialize)]
struct RouteRequest {
    query: String,
    repo_id: Option<String>,
    /// Folder of the caller. Used to find the repo when `repo_id` is absent.
    cwd: Option<String>,
    k: Option<i64>,
}

async fn route(State(state): State<AppState>, body: Bytes) -> Response {
    let started = Instant::now();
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
    let log_state = state.clone();
    let result = tokio::task::spawn_blocking(move || {
        // A git worktree maps to the repo id of its main repo.
        let repo_id = request
            .repo_id
            .clone()
            .filter(|id| !id.is_empty())
            .or_else(|| {
                request
                    .cwd
                    .as_deref()
                    .and_then(|cwd| paths::find_roots(&paths::clean(cwd)))
                    .map(|roots| router::repo_id_for(Path::new(&roots.main)))
            });
        let conn = lock(&state.0.read_db);
        router::route(&conn, &request.query, k as usize, repo_id.as_deref())
    })
    .await;
    match result {
        Ok(Ok(items)) => {
            let detail =
                json!({"dur_us": started.elapsed().as_micros() as u64, "results": items.len()});
            let _ = hooks::write_db(
                &mut lock(&log_state.0.db),
                &[hooks::DbWrite::Event {
                    at: Utc::now().to_rfc3339(),
                    session_id: None,
                    kind: "ROUTE",
                    rel_path: None,
                    tool_name: None,
                    detail: Some(detail),
                }],
            );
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
    let targets = match paths::index_targets(&request.repo_root) {
        Ok(targets) => targets,
        Err(message) => {
            return error_response(
                StatusCode::BAD_REQUEST,
                "NO_REPO",
                &message,
                Some("/repo_root"),
            )
        }
    };
    // The index build has its own connection. It does not hold the hook write lock.
    let result = tokio::task::spawn_blocking(move || {
        let conn = store::open_secondary(&state.0.db_path).map_err(|e| e.to_string())?;
        let (targets, skipped) = targets;
        let mut indexed = Vec::new();
        for target in targets {
            let stats = router::index_repo_stats(&conn, Path::new(&target.main))?;
            indexed.push(json!({"path": target.path, "repo_id": stats.repo_id, "units": stats.units, "files": stats.files, "untracked_files": stats.untracked_files, "indexed_at": stats.indexed_at, "duration_ms": stats.duration_ms}));
        }
        Ok::<Value, String>(json!({"indexed": indexed, "skipped": skipped.into_iter().map(|(path, reason)| json!({"path": path, "reason": reason})).collect::<Vec<_>>() }))
    })
    .await;
    match result {
        Ok(Ok(mut value)) => {
            if let Some((repo_id, units)) = value["indexed"].as_array().and_then(|items| {
                (items.len() == 1).then(|| (items[0]["repo_id"].clone(), items[0]["units"].clone()))
            }) {
                value["repo_id"] = repo_id;
                value["units"] = units;
            }
            value["protocol_version"] = json!(PROTOCOL_VERSION);
            Json(value).into_response()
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
            "The indexer failed.",
            None,
        ),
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
