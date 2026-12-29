//! The pages of the window and the data that they read (`/ui` and `/v0/ui`). They only read (D-019).

use crate::api::{error_response, lock, AppState};
use crate::asks::Task;
use crate::{activity, changes, hooks, tasks};
use axum::extract::{Path as UrlPath, Query, State};
use axum::http::{header, HeaderMap, HeaderValue, StatusCode};
use axum::response::sse::{Event, KeepAlive, Sse};
use axum::response::{IntoResponse, Redirect, Response};
use axum::routing::get;
use axum::{Json, Router};
use chrono::Utc;
use matricis_core::{store, PROTOCOL_VERSION};
use rusqlite::{Connection, OptionalExtension};
use serde::Deserialize;
use serde_json::{json, Value};
use std::path::Path;
use std::time::{Duration, Instant};

const DAY: Duration = Duration::from_secs(24 * 60 * 60);

pub(crate) fn routes() -> Router<AppState> {
    Router::new()
        .route("/ui", get(ui))
        .route("/ui/changes", get(ui_changes))
        .route(
            "/ui/diagnostics",
            get(|| async { Redirect::permanent("/ui/changes") }),
        )
        .route("/v0/ui/state", get(ui_state))
        .route("/v0/ui/tasks", get(ui_tasks))
        .route("/v0/ui/tasks/{number}", get(ui_task))
        .route("/v0/ui/tasks/{number}/stream", get(ui_stream))
        .route("/v0/ui/asks", get(ui_asks))
        .route("/v0/ui/repos", get(ui_repos))
        .route("/v0/ui/commits", get(ui_commits))
        .route("/v0/ui/commits/{sha}", get(ui_commit))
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
/// The forms for a new request. The web page of the requester uses the same files.
const UI_FORMS: [(&str, &str); 2] = [
    (
        "/*FORMS*/null",
        include_str!("../../../proto/intake/forms.json"),
    ),
    ("/*FORMJS*/", include_str!("../../../proto/intake/form.js")),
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
    for (slot, text) in UI_HEADER.into_iter().chain(UI_FORMS) {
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
    let page = page.replacen("/*CONVERSATION*/", include_str!("../ui/conversation.js"), 1);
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
    /// The only branch to show. Empty for all branches.
    #[serde(default)]
    branch: String,
    /// `0` hides the remote branches.
    #[serde(default)]
    remotes: String,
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
        let filter = changes::Filter {
            skip: query.skip,
            branch: &query.branch,
            remotes: query.remotes != "0",
        };
        changes::commits(conn, &query.repo, &folder, &filter).map(Some)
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
        // Lock order: engine first, then read_db, and never both. A handler that held one and waited for the
        // other stopped every hook on 5 Dec 2026.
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
    read_tasks(state, |folder, look| tasks::list(folder, look).map(Some)).await
}

/// All that waits for the owner in the sessions. The bot asks this each second, and shows it in Telegram.
async fn ui_asks(State(state): State<AppState>) -> Response {
    read_tasks(state, |folder, look| {
        Ok(Some(json!({"asks": tasks::waiting(folder, look)?})))
    })
    .await
}

/// The page opens one bearer-authenticated stream for the selected task.
async fn ui_stream(State(state): State<AppState>, UrlPath(number): UrlPath<i64>) -> Response {
    let folder = lock(&state.0.intake_dir).clone();
    let stream = futures_util::stream::unfold(
        (folder, 0.0, false),
        move |(folder, mut since, mut active)| async move {
            loop {
                if since > 0.0 {
                    tokio::time::sleep(Duration::from_millis(if active { 100 } else { 350 })).await;
                }
                let path = folder.clone();
                let turns =
                    tokio::task::spawn_blocking(move || tasks::conversation(&path, number, since))
                        .await
                        .ok()?
                        .ok()?;
                if turns.is_empty() && since > 0.0 {
                    continue;
                }
                active = turns
                    .iter()
                    .any(|item| matches!(item["state"].as_str(), Some("running" | "queued")));
                since = turns
                    .iter()
                    .filter_map(|item| item["changed"].as_f64())
                    .fold(since.max(0.001), f64::max);
                let event = Event::default().data(json!(turns).to_string());
                return Some((
                    Ok::<_, std::convert::Infallible>(event),
                    (folder, since, active),
                ));
            }
        },
    );
    Sse::new(stream)
        .keep_alive(KeepAlive::default())
        .into_response()
}

async fn ui_task(State(state): State<AppState>, UrlPath(number): UrlPath<i64>) -> Response {
    read_tasks(state, move |folder, look| {
        tasks::detail(folder, number, look)
    })
    .await
}

/// Read the data of the intake bot, and what the sessions of the tasks do now. This needs no lock of the engine, so it
/// cannot delay a hook.
async fn read_tasks(
    state: AppState,
    read: impl FnOnce(&Path, &tasks::Look) -> Result<Option<Value>, String> + Send + 'static,
) -> Response {
    let folder = lock(&state.0.intake_dir).clone();
    let work = move || {
        read(&folder, &|session| {
            let key = format!("claude_code:{session}");
            let mut now = state.0.sessions.get(&key, &state.0.read_db)?;
            let at = Instant::now();
            // Claude Code can stop a session that waits. A message for it must not disappear.
            if let Some(id) = state.0.asks.alone(session, at) {
                let key = lock(&state.0.order_key).clone();
                if let Ok(Task::Open(Some(order))) =
                    tasks::task_of(&folder, &key, session, &id, |_| true)
                {
                    state.0.asks.late(session, order, at);
                }
            }
            now.add(
                state.0.asks.of(session, at),
                state.0.asks.message(session, at),
            );
            Some(now)
        })
    };
    let (status, code, message) = match tokio::task::spawn_blocking(work).await {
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

#[cfg(test)]
mod tests {
    use super::{
        ui_page, HeaderMap, CHANGES_HTML, TASKS_HTML, UI_AUTH, UI_AUTH_SLOT, UI_FORMS, UI_HEADER,
        UI_THEME, UI_THEME_SLOT, UI_TOKEN_SLOT,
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

    #[test]
    fn tasks_page_has_the_forms() {
        let page = ui_page(TASKS_HTML, "/ui", &HeaderMap::new(), "");
        for (slot, text) in UI_FORMS {
            assert_eq!(TASKS_HTML.matches(slot).count(), 1);
            assert!(!page.contains(slot) && page.contains(text));
            assert!(!text.contains("</script"));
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
