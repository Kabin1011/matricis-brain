//! Tests for index discovery and dashboard index data.
mod common;

use axum::body::Body;
use axum::http::{Request, StatusCode};
use axum::Router;
use common::{git, make_repo, TempDir};
use http_body_util::BodyExt;
use serde_json::{json, Value};
use tower::ServiceExt;

struct Harness {
    state: matricisd::api::AppState,
    app: Router,
    token: String,
    /// The last field: Windows deletes the folder only after the state closes the database.
    _home: TempDir,
}

impl Harness {
    fn new() -> Self {
        let home = TempDir::new("m6-home");
        let state = matricisd::init_state(&home.path).unwrap();
        let token = std::fs::read_to_string(home.path.join("token"))
            .unwrap()
            .trim()
            .to_owned();
        let app = matricisd::api::app(state.clone());
        Self {
            _home: home,
            state,
            app,
            token,
        }
    }

    async fn send(&self, method: &str, path: &str, body: Option<Value>) -> (StatusCode, Value) {
        let mut request = Request::builder()
            .method(method)
            .uri(path)
            .header("host", "127.0.0.1:47700")
            .header("authorization", format!("Bearer {}", self.token));
        if body.is_some() {
            request = request.header("content-type", "application/json");
        }
        let response = self
            .app
            .clone()
            .oneshot(
                request
                    .body(Body::from(
                        body.map_or_else(Vec::new, |v| v.to_string().into_bytes()),
                    ))
                    .unwrap(),
            )
            .await
            .unwrap();
        let status = response.status();
        let bytes = response.into_body().collect().await.unwrap().to_bytes();
        (
            status,
            serde_json::from_slice(&bytes).unwrap_or(Value::Null),
        )
    }

    async fn index(&self, repo: &TempDir) -> Value {
        let (status, body) = self
            .send("POST", "/v0/index", Some(json!({"repo_root": repo.text()})))
            .await;
        assert_eq!(status, StatusCode::OK, "{body}");
        body
    }

    async fn get(&self, path: &str) -> Value {
        let (status, body) = self.send("GET", path, None).await;
        assert_eq!(status, StatusCode::OK, "{body}");
        body
    }
}

#[test]
fn parent_folder_indexes_main_repo_once_and_skips_linked_worktree() {
    let parent = TempDir::new("m6-parent");
    let main = parent.path.join("main");
    make_repo(&main);
    let linked = parent.path.join("linked");
    git(
        &main,
        &[
            "worktree",
            "add",
            "-q",
            "-b",
            "feature",
            &linked.to_string_lossy(),
        ],
    );
    let (targets, skipped) = matricisd::paths::index_targets(&parent.text()).unwrap();
    assert_eq!(targets.len(), 1);
    assert!(targets[0]
        .main
        .eq_ignore_ascii_case(&matricis_core::router::normalize_root(&main)));
    assert_eq!(skipped.len(), 1);
    assert!(skipped[0].1.contains("linked worktree"));

    let empty = TempDir::new("m6-empty");
    assert!(matricisd::paths::index_targets(&empty.text()).is_err());
}

#[tokio::test]
async fn metrics_report_index_counts_and_route_latency_without_query_text() {
    let h = Harness::new();
    std::fs::write(
        h._home.path.join("hook-errors.log"),
        format!(
            "{0} event=PreToolUse kind=http status=401\n{0} event=PreToolUse kind=late status=-\n",
            chrono::Utc::now().timestamp()
        ),
    )
    .unwrap();
    let repo = TempDir::new("m6-metrics-repo");
    make_repo(&repo.path);
    h.index(&repo).await;
    let before = h.get("/v0/ui/metrics").await;
    assert_eq!(before["hook_errors_24h"], 1);
    assert_eq!(before["hook_late_24h"], 1);
    let row = &before["repos"][0];
    assert!(row["units"].is_number());
    assert!(row["files"].is_number());
    assert!(row["untracked_files"].is_number());

    let query = "gamma_helper_private_query";
    let (status, _) = h
        .send("POST", "/v0/route", Some(json!({"query": query})))
        .await;
    assert_eq!(status, StatusCode::OK);
    let metrics = h.get("/v0/ui/metrics").await;
    assert!(metrics["route_latency"]["count"].as_u64().unwrap() >= 1);
    let event_detail = h.state.with_db(|conn| {
        conn.query_row(
            "SELECT detail FROM event WHERE kind = 'ROUTE' ORDER BY event_id DESC LIMIT 1",
            [],
            |row| row.get::<_, String>(0),
        )
        .unwrap()
    });
    assert!(!event_detail.contains(query));
}

#[tokio::test]
async fn graph_contains_indexed_repositories_and_units_without_sessions() {
    let h = Harness::new();
    let first = TempDir::new("m6-graph-a");
    let second = TempDir::new("m6-graph-b");
    make_repo(&first.path);
    make_repo(&second.path);
    h.index(&first).await;
    h.index(&second).await;
    let graph = h.get("/v0/ui/graph").await;
    let nodes = graph["nodes"].as_array().unwrap();
    assert!(nodes.iter().any(|node| node["type"] == "repo"));
    assert!(nodes.iter().any(|node| node["type"] == "unit"));
    assert!(graph["edges"]
        .as_array()
        .unwrap()
        .iter()
        .any(|edge| edge["kind"] == "unit_repo"));
    assert_eq!(graph["index"]["cut"], false);
    assert!(nodes.iter().all(|node| node["type"] != "session"));
}
