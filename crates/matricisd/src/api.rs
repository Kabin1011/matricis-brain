//! HTTP layer of the daemon: state, middleware and endpoints (docs/api-v0.md).

use crate::activity;
use crate::changes;
use crate::config::constant_time_eq;
use crate::hooks::{self, Engine, HookError, ShellStep};
use crate::paths;
use crate::shellwrite::{self, SnapshotStore};
use crate::tasks;
use axum::body::Bytes;
use axum::extract::{DefaultBodyLimit, Path as UrlPath, Query, Request, State};
use axum::http::{header, HeaderMap, HeaderValue, Method, StatusCode};
use axum::middleware::{self, Next};
use axum::response::{IntoResponse, Redirect, Response};
use axum::routing::{get, post};
use axum::{Json, Router};
use chrono::Utc;
use matricis_core::history::History;
use matricis_core::{router, store, PROTOCOL_VERSION};
use rusqlite::{Connection, OptionalExtension};
use serde::Deserialize;
use serde_json::{json, Value};
use std::collections::HashMap;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Mutex, MutexGuard};
use std::time::Duration;
use std::time::Instant;
use tokio::sync::Notify;

const DAY: Duration = Duration::from_secs(24 * 60 * 60);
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

struct Shared {
    token: String,
    config_dir: PathBuf,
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
    /// Default for route injection when the hook request does not say it.
    route_inject: AtomicBool,
    /// Data folder of the intake bot. The daemon only reads it.
    intake_dir: Mutex<PathBuf>,
    /// Change time of the newest Claude Code session file, and the time of the search.
    last_session: Mutex<Option<(Instant, Option<i64>)>>,
    /// Facts of the file versions that the changes page read. Only the changes page uses this lock,
    /// so a slow repository cannot delay a hook. It also permits only one such job at a time.
    history: Mutex<History>,
    port: AtomicU64,
    /// Hook handlers that run now, by id. Only short locks use it, never together with another lock.
    hooks_in_flight: Mutex<HashMap<u64, InFlight>>,
    next_hook_id: AtomicU64,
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

    fn last_session_change(&self) -> Option<i64> {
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
        .route("/v0/route", post(route))
        .route("/v0/index", post(index))
        .route("/v0/status", get(status))
        .route("/v0/shutdown", post(shutdown))
        .route("/ui", get(ui))
        .route("/ui/changes", get(ui_changes))
        .route(
            "/ui/diagnostics",
            get(|| async { Redirect::permanent("/ui/changes") }),
        )
        .route("/v0/ui/state", get(ui_state))
        .route("/v0/ui/tasks", get(ui_tasks))
        .route("/v0/ui/tasks/{number}", get(ui_task))
        .route("/v0/ui/repos", get(ui_repos))
        .route("/v0/ui/commits", get(ui_commits))
        .route("/v0/ui/commits/{sha}", get(ui_commit))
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
        "config_dir": state.0.config_dir,
        "hooks_in_flight": state.hooks_in_flight(),
        "hooks_stuck": stuck,
    }))
}

async fn shutdown(State(state): State<AppState>) -> Json<Value> {
    state.request_shutdown();
    Json(json!({"protocol_version": PROTOCOL_VERSION, "stopping": true}))
}

static TASKS_HTML: &str = include_str!("../ui/tasks.html");
static CHANGES_HTML: &str = include_str!("../ui/changes.html");
/// Token code that the two pages share.
static UI_AUTH: &str = include_str!("../ui/auth.js");
const UI_AUTH_SLOT: &str = "/*AUTH*/";
/// Color tokens that the pages share.
static UI_THEME: &str = include_str!("../ui/theme.css");
const UI_THEME_SLOT: &str = "/*THEME*/";
/// The header with the tabs. All pages share it, so nothing moves when the reader changes the tab.
const UI_HEADER: [(&str, &str); 3] = [
    ("/*HEADERJS*/", include_str!("../ui/header.js")),
    ("/*HEADERCSS*/", include_str!("../ui/header.css")),
    ("<!--TABS-->", include_str!("../ui/header.html")),
];
const UI_TOKEN_SLOT: &str = r#"<meta name="matricis-token" content="">"#;

/// Return true if the request is a top-level page load that the user started: an address typed
/// in the browser, a bookmark, or a link on the dashboard itself. A page of another site gives
/// `Sec-Fetch-Site: cross-site` and does not get the token.
fn user_page_load(headers: &HeaderMap) -> bool {
    let value = |name: &str| headers.get(name).and_then(|v| v.to_str().ok());
    matches!(value("sec-fetch-site"), Some("none") | Some("same-origin"))
        && value("sec-fetch-dest") == Some("document")
}

/// Build the dashboard page. For a page load that the user started, put the token in the page
/// (D-013). The guard already accepts only a local Host header (no DNS rebinding), the page
/// cannot be framed, and another site cannot read the response. A local program can read the
/// token file of the user in any case.
fn ui_page(html: &str, path: &str, headers: &HeaderMap, token: &str) -> String {
    let mut page = html.to_owned();
    for (slot, text) in UI_HEADER {
        page = page.replacen(slot, text, 1);
    }
    let page = page
        .replacen(
            &format!(r#"<a href="{path}">"#),
            &format!(r#"<a href="{path}" aria-current="page">"#),
            1,
        )
        .replacen(UI_THEME_SLOT, UI_THEME, 1)
        .replacen(UI_AUTH_SLOT, UI_AUTH, 1);
    if user_page_load(headers) {
        page.replacen(
            UI_TOKEN_SLOT,
            &format!(r#"<meta name="matricis-token" content="{token}">"#),
            1,
        )
    } else {
        page
    }
}

async fn ui(State(state): State<AppState>, headers: HeaderMap) -> Response {
    ui_response(ui_page(TASKS_HTML, "/ui", &headers, &state.0.token))
}

async fn ui_changes(State(state): State<AppState>, headers: HeaderMap) -> Response {
    ui_response(ui_page(
        CHANGES_HTML,
        "/ui/changes",
        &headers,
        &state.0.token,
    ))
}

#[derive(Deserialize)]
struct ChangesQuery {
    repo: String,
    #[serde(default)]
    skip: usize,
    /// The open folder. Empty for the first level.
    #[serde(default)]
    scope: String,
}

async fn ui_repos(State(state): State<AppState>) -> Response {
    read_changes(state, |_, conn| {
        let repos = changes::repos(conn).map_err(|e| e.to_string())?;
        Ok(Some(json!({"repos": repos})))
    })
    .await
}

async fn ui_commits(State(state): State<AppState>, Query(query): Query<ChangesQuery>) -> Response {
    read_changes(state, move |_, conn| {
        let Some(folder) = changes::root(conn, &query.repo) else {
            return Ok(None);
        };
        changes::commits(conn, &query.repo, &folder, query.skip).map(Some)
    })
    .await
}

async fn ui_commit(
    State(state): State<AppState>,
    UrlPath(sha): UrlPath<String>,
    Query(query): Query<ChangesQuery>,
) -> Response {
    read_changes(state, move |state, conn| {
        let Some(folder) = changes::root(conn, &query.repo) else {
            return Ok(None);
        };
        let mut history = lock(&state.0.history);
        changes::view(conn, &mut history, &query.repo, &folder, &sha, &query.scope)
    })
    .await
}

/// Run a read for the changes page. It has its own database connection and never takes the locks
/// that the hooks need, because git can be slow in a large repository.
async fn read_changes(
    state: AppState,
    read: impl FnOnce(&AppState, &Connection) -> Result<Option<Value>, String> + Send + 'static,
) -> Response {
    let result = tokio::task::spawn_blocking(move || {
        let conn = store::open_read_only(&state.0.db_path).map_err(|e| e.to_string())?;
        read(&state, &conn)
    })
    .await;
    match result {
        Ok(Ok(Some(mut value))) => {
            value["protocol_version"] = json!(PROTOCOL_VERSION);
            // The body has commit messages of private repositories.
            ([(header::CACHE_CONTROL, "no-store")], Json(value)).into_response()
        }
        Ok(Ok(None)) => error_response(
            StatusCode::NOT_FOUND,
            "NOT_FOUND",
            "Matricis does not have this repository or commit.",
            None,
        ),
        Ok(Err(message)) => error_response(
            StatusCode::INTERNAL_SERVER_ERROR,
            "GIT_FAILED",
            &message,
            None,
        ),
        Err(_) => error_response(
            StatusCode::INTERNAL_SERVER_ERROR,
            "INTERNAL",
            "The changes handler failed.",
            None,
        ),
    }
}

/// Return what the first page shows about the sessions: are the hook events complete, how many hook
/// errors, and which live sessions edit the same files.
async fn ui_state(State(state): State<AppState>) -> Response {
    let result = tokio::task::spawn_blocking(move || {
        let last_session = state.last_session_change();
        // Lock order: engine first, then read_db, and never both. See ui_graph.
        let (sessions, overlaps) = {
            let now = Utc::now();
            let engine = lock(&state.0.engine);
            let live = |session: &&hooks::SessionInfo| session.state_at(now) != "EXPIRED";
            let sessions = engine.sessions.values().filter(live).count();
            (sessions, engine.snapshot(now)["overlaps"].take())
        };
        let last_event = {
            let conn = lock(&state.0.read_db);
            last_event(&conn).map_err(|e| e.to_string())?
        };
        Ok::<Value, String>(json!({
            "protocol_version": PROTOCOL_VERSION,
            "recording": activity::recording(last_event, last_session),
            "hook_errors_24h": activity::hook_errors(&state.0.config_dir, DAY).lost,
            "sessions": sessions,
            "overlaps": overlaps,
        }))
    })
    .await;
    match result {
        Ok(Ok(value)) => Json(value).into_response(),
        Ok(Err(error)) => {
            error_response(StatusCode::INTERNAL_SERVER_ERROR, "INTERNAL", &error, None)
        }
        Err(_) => error_response(
            StatusCode::INTERNAL_SERVER_ERROR,
            "INTERNAL",
            "The state handler failed.",
            None,
        ),
    }
}

/// Return the time of the last event of a session, in Unix seconds.
fn last_event(conn: &Connection) -> rusqlite::Result<Option<i64>> {
    let at: Option<String> = conn
        .query_row(
            "SELECT at FROM event WHERE session_id IS NOT NULL ORDER BY event_id DESC LIMIT 1",
            [],
            |row| row.get(0),
        )
        .optional()?;
    Ok(at
        .and_then(|text| chrono::DateTime::parse_from_rfc3339(&text).ok())
        .map(|time| time.timestamp()))
}

async fn ui_tasks(State(state): State<AppState>) -> Response {
    read_tasks(state, |folder| tasks::list(folder).map(Some)).await
}

async fn ui_task(State(state): State<AppState>, UrlPath(number): UrlPath<i64>) -> Response {
    read_tasks(state, move |folder| tasks::detail(folder, number)).await
}

/// Read the data of the intake bot. This needs no lock of the daemon, so it cannot delay a hook.
async fn read_tasks(
    state: AppState,
    read: impl FnOnce(&Path) -> Result<Option<Value>, String> + Send + 'static,
) -> Response {
    let folder = lock(&state.0.intake_dir).clone();
    let (status, code, message) = match tokio::task::spawn_blocking(move || read(&folder)).await {
        Ok(Ok(Some(mut value))) => {
            value["protocol_version"] = json!(PROTOCOL_VERSION);
            // The body has private task text. The browser must not keep it on the disk.
            return ([(header::CACHE_CONTROL, "no-store")], Json(value)).into_response();
        }
        Ok(Ok(None)) => (
            StatusCode::NOT_FOUND,
            "NOT_FOUND",
            "This task does not exist.".to_owned(),
        ),
        Ok(Err(message)) => (StatusCode::SERVICE_UNAVAILABLE, "INTAKE_NOT_READY", message),
        Err(_) => (
            StatusCode::INTERNAL_SERVER_ERROR,
            "INTERNAL",
            "The task handler failed.".to_owned(),
        ),
    };
    error_response(status, code, &message, None)
}

fn ui_response(page: String) -> Response {
    let mut response = Response::new(page.into());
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
        // Lock order: never hold the engine lock and the read_db lock at the same time.
        // ui_metrics once held read_db and waited for the engine, while this handler held the
        // engine and waited for read_db. That deadlock stopped every hook (incident 5 Dec 2026).
        let mut nodes = Vec::new();
        let mut edges = Vec::new();
        let mut seen = std::collections::HashSet::new();
        let mut unit_nodes = std::collections::HashMap::new();
        const INDEX_NODE_CAP: usize = 1500;
        let add_node = |nodes: &mut Vec<Value>, seen: &mut std::collections::HashSet<String>, id: String, kind: &str, label: String, state: Option<&str>| {
            if seen.insert(id.clone()) {
                nodes.push(json!({"id": id, "type": kind, "label": label, "state": state}));
            }
        };
        let conn = lock(&state.0.read_db);
        let mut repo_names = std::collections::HashMap::new();
        let mut repo_stmt = conn.prepare("SELECT repo_id, root_path, unit_count, file_count FROM repo WHERE indexed_at IS NOT NULL ORDER BY file_count DESC, root_path").map_err(|e| e.to_string())?;
        let repo_rows = repo_stmt.query_map([], |row| Ok((row.get::<_, String>(0)?, row.get::<_, String>(1)?, row.get::<_, i64>(2)?, row.get::<_, i64>(3)?))).map_err(|e| e.to_string())?;
        let mut indexed_repos = Vec::new();
        for row in repo_rows {
            let (id, root, units, files) = row.map_err(|e| e.to_string())?;
            let name = Path::new(&root).file_name().map(|v| v.to_string_lossy().into_owned()).unwrap_or_else(|| root.clone());
            repo_names.insert(id.clone(), name.clone());
            indexed_repos.push((id, name, units.max(0) as usize, files.max(0) as usize));
        }
        drop(repo_stmt);
        let mut index_nodes = 0;
        let mut index_nodes_cut = false;
        for (repo_id, name, _unit_count, _file_count) in &indexed_repos {
            if index_nodes >= INDEX_NODE_CAP {
                index_nodes_cut = true;
                break;
            }
            let repo_node = format!("repo:{repo_id}");
            add_node(&mut nodes, &mut seen, repo_node.clone(), "repo", name.clone(), None);
            if let Some(node) = nodes.iter_mut().find(|node| node["id"] == repo_node) {
                node["repo_id"] = json!(repo_id);
            }
            index_nodes += 1;
            let mut unit_stmt = conn.prepare("SELECT unit_id, rel_path FROM unit WHERE repo_id = ?1 ORDER BY rel_path").map_err(|e| e.to_string())?;
            let units = unit_stmt.query_map([repo_id], |row| Ok((row.get::<_, String>(0)?, row.get::<_, String>(1)?))).map_err(|e| e.to_string())?;
            for unit in units {
                if index_nodes >= INDEX_NODE_CAP {
                    index_nodes_cut = true;
                    break;
                }
                let (unit_id, rel_path) = unit.map_err(|e| e.to_string())?;
                add_node(&mut nodes, &mut seen, unit_id.clone(), "unit", rel_path.clone(), None);
                if let Some(node) = nodes.iter_mut().find(|node| node["id"] == unit_id) {
                    node["repo_id"] = json!(repo_id);
                    node["size"] = Value::Null;
                }
                unit_nodes.insert((repo_id.clone(), rel_path), unit_id.clone());
                edges.push(json!({"source": unit_id, "target": repo_node, "kind": "unit_repo"}));
                index_nodes += 1;
            }
        }
        let mut edge_stmt = conn.prepare("SELECT src_unit, dst_unit, kind FROM edge").map_err(|e| e.to_string())?;
        let unit_edges = edge_stmt.query_map([], |row| Ok((row.get::<_, String>(0)?, row.get::<_, String>(1)?, row.get::<_, String>(2)?))).map_err(|e| e.to_string())?;
        for edge in unit_edges {
            let (source, target, kind) = edge.map_err(|e| e.to_string())?;
            if seen.contains(&source) && seen.contains(&target) {
                edges.push(json!({"source": source, "target": target, "kind": kind, "index": true}));
            }
        }
        drop(edge_stmt);
        drop(conn);
        let engine = lock(&state.0.engine);
        for (session, info) in &engine.sessions {
            let session_state = info.state_at(now);
            if session_state == "EXPIRED" { continue; }
            let sid = format!("session:{session}");
            add_node(&mut nodes, &mut seen, sid.clone(), "session", session.clone(), Some(session_state));
            if let Some(node) = nodes.iter_mut().find(|node| node["id"] == sid) {
                node["tool"] = json!(info.tool);
                node["repo_id"] = json!(info.repo_id);
            }
            let rid = format!("repo:{}", info.repo_id);
            add_node(&mut nodes, &mut seen, rid.clone(), "repo", repo_names.get(&info.repo_id).cloned().unwrap_or_else(|| info.repo_id.clone()), None);
            if let Some(node) = nodes.iter_mut().find(|node| node["id"] == rid) {
                node["repo_id"] = json!(info.repo_id);
            }
            edges.push(json!({"source": sid, "target": rid, "kind": "session_repo"}));
            for claim in info.claims.values().filter(|claim| claim.expires_at > now) {
                let file = format!("file:{}:{}", info.repo_id, claim.rel_path);
                add_node(&mut nodes, &mut seen, file.clone(), "file", claim.rel_path.clone(), None);
                if let Some(node) = nodes.iter_mut().find(|node| node["id"] == file) {
                    node["repo_id"] = json!(info.repo_id);
                }
                edges.push(json!({"source": format!("session:{session}"), "target": file.clone(), "kind": "claimed"}));
                if let Some(unit) = unit_nodes
                    .iter()
                    .filter(|((repo, path), _)| repo == &info.repo_id && (path == "." || claim.rel_path.starts_with(&format!("{path}/"))))
                    .max_by_key(|((_, path), _)| path.len())
                    .map(|(_, unit)| unit)
                {
                    edges.push(json!({"source": file, "target": unit, "kind": "claimed_unit"}));
                    continue;
                }
                let folder_path = claim.rel_path.rsplit_once('/').map(|v| v.0).unwrap_or("");
                if !folder_path.is_empty() {
                    let folder = format!("folder:{}:{}", info.repo_id, folder_path);
                    add_node(&mut nodes, &mut seen, folder.clone(), "folder", folder_path.to_owned(), None);
                    if let Some(node) = nodes.iter_mut().find(|node| node["id"] == folder) {
                        node["repo_id"] = json!(info.repo_id);
                    }
                    edges.push(json!({"source": format!("file:{}:{}", info.repo_id, claim.rel_path), "target": folder.clone(), "kind": "folder"}));
                    edges.push(json!({"source": folder, "target": rid, "kind": "repo"}));
                } else {
                    edges.push(json!({"source": file, "target": rid, "kind": "repo"}));
                }
            }
            for overlap in &info.overlaps {
                let marker = format!("overlap:{session}:{}:{}", overlap.level, overlap.other_session);
                add_node(&mut nodes, &mut seen, marker.clone(), "overlap", overlap.level.clone(), Some(&overlap.level));
                if let Some(node) = nodes.iter_mut().find(|node| node["id"] == marker) {
                    node["repo_id"] = json!(info.repo_id);
                }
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
        Ok::<Value, String>(json!({"protocol_version": PROTOCOL_VERSION, "nodes": nodes, "edges": edges, "index": {"node_cap": INDEX_NODE_CAP, "nodes": index_nodes, "cut": index_nodes_cut}}))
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
        // Take the engine snapshot before the read_db lock. See the lock order in ui_graph.
        let snapshot = lock(&state.0.engine).snapshot(Utc::now());
        let conn = lock(&state.0.read_db);
        let hourly = latency_groups(&conn, "%Y-%m-%dT%H").map_err(|e| e.to_string())?;
        let daily = latency_groups(&conn, "%Y-%m-%d").map_err(|e| e.to_string())?;
        let counts = event_counts(&conn).map_err(|e| e.to_string())?;
        let sessions = live_sessions_count(&conn).map_err(|e| e.to_string())?;
        let claims = snapshot["claims"].as_array().map_or(0, Vec::len);
        let eval = read_router_eval(&state.0.db_path);
        let repos = repo_stats(&conn).map_err(|e| e.to_string())?;
        let database_size = std::fs::metadata(&state.0.db_path).map(|m| m.len()).unwrap_or(0);
        let hook_errors = activity::hook_errors(&state.0.config_dir, DAY);
        Ok::<Value, String>(json!({"protocol_version": PROTOCOL_VERSION, "latency": {"hour": hourly, "day": daily}, "route_latency": route_latency(&conn).map_err(|e| e.to_string())?, "events": counts, "totals": {"live_sessions": sessions, "claims": claims}, "database_size": database_size, "repos": repos, "router_evaluation": eval, "hook_errors_24h": hook_errors.lost, "hook_late_24h": hook_errors.late}))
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

fn route_latency(conn: &Connection) -> rusqlite::Result<Value> {
    let mut values = conn.prepare("SELECT json_extract(detail, '$.dur_us') FROM event WHERE kind = 'ROUTE' AND json_extract(detail, '$.dur_us') IS NOT NULL ORDER BY event_id")?.query_map([], |row| row.get::<_, i64>(0))?.collect::<Result<Vec<_>, _>>()?;
    values.sort_unstable();
    if values.is_empty() {
        return Ok(json!({"count": 0, "p50": null, "p95": null}));
    }
    let p = |part: usize| values[((values.len() - 1) * part) / 100];
    Ok(json!({"count": values.len(), "p50": p(50), "p95": p(95)}))
}

fn repo_stats(conn: &Connection) -> rusqlite::Result<Vec<Value>> {
    let mut stmt = conn.prepare("SELECT repo_id, root_path, unit_count, file_count, untracked_file_count, indexed_at, duration_ms FROM repo WHERE indexed_at IS NOT NULL ORDER BY root_path")?;
    let rows = stmt.query_map([], |row| {
        let root: String = row.get(1)?;
        Ok(json!({"repo_id": row.get::<_, String>(0)?, "name": Path::new(&root).file_name().map(|v| v.to_string_lossy().into_owned()).unwrap_or(root), "units": row.get::<_, i64>(2)?, "files": row.get::<_, i64>(3)?, "untracked_files": row.get::<_, i64>(4)?, "indexed_at": row.get::<_, Option<String>>(5)?, "duration_ms": row.get::<_, Option<i64>>(6)?}))
    })?;
    rows.collect()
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

#[cfg(test)]
mod tests {
    use super::{
        ui_page, HeaderMap, CHANGES_HTML, TASKS_HTML, UI_AUTH, UI_AUTH_SLOT, UI_HEADER, UI_THEME,
        UI_THEME_SLOT, UI_TOKEN_SLOT,
    };

    /// The dashboard must open from a bookmark or a new tab. Thus the page keeps the token in
    /// localStorage (D-012) and tells the user how to open it when the token is missing.
    #[test]
    fn dashboard_page_keeps_the_token_between_tabs() {
        assert!(UI_AUTH.contains("localStorage.setItem(TOKEN_KEY"));
        assert!(!UI_AUTH.contains("sessionStorage.setItem"));
        assert!(UI_AUTH.contains("run: matricis ui"));
        for html in [TASKS_HTML, CHANGES_HTML] {
            assert_eq!(html.matches(UI_AUTH_SLOT).count(), 1);
            assert!(ui_page(html, "/ui", &HeaderMap::new(), "").contains(UI_AUTH));
        }
    }

    /// A page must take its base colors from the shared file.
    #[test]
    fn dashboard_pages_share_the_theme() {
        for html in [TASKS_HTML, CHANGES_HTML] {
            assert_eq!(html.matches(UI_THEME_SLOT).count(), 1);
            assert!(!html.contains("--bg:"));
            assert!(ui_page(html, "/ui", &HeaderMap::new(), "").contains(UI_THEME));
        }
    }

    /// The header must not move when the reader changes the tab. Thus no page has its own header.
    #[test]
    fn dashboard_pages_share_the_header() {
        for (html, path) in [(TASKS_HTML, "/ui"), (CHANGES_HTML, "/ui/changes")] {
            let page = ui_page(html, path, &HeaderMap::new(), "");
            for (slot, _) in UI_HEADER {
                assert_eq!(html.matches(slot).count(), 1);
                assert!(!page.contains(slot));
            }
            assert!(!html.contains("<h1>"));
            assert_eq!(page.matches(r#"aria-current="page">"#).count(), 1);
            assert!(page.contains(&format!(r#"<a href="{path}" aria-current="page">"#)));
            assert!(html.contains("matricis-drawn"));
        }
    }

    fn headers(site: &str, dest: &str) -> HeaderMap {
        let mut headers = HeaderMap::new();
        headers.insert("sec-fetch-site", site.parse().unwrap());
        headers.insert("sec-fetch-dest", dest.parse().unwrap());
        headers
    }

    #[test]
    fn page_has_the_token_only_for_a_user_page_load() {
        let token = "ab".repeat(32);
        for html in [TASKS_HTML, CHANGES_HTML] {
            let page = |headers: &HeaderMap| ui_page(html, "/ui", headers, &token);
            assert_eq!(html.matches(UI_TOKEN_SLOT).count(), 1);
            for site in ["none", "same-origin"] {
                assert!(page(&headers(site, "document")).contains(&token));
            }
            assert!(!page(&headers("cross-site", "document")).contains(&token));
            assert!(!page(&headers("same-site", "document")).contains(&token));
            assert!(!page(&headers("none", "iframe")).contains(&token));
            assert!(!page(&HeaderMap::new()).contains(&token));
        }
    }
}
