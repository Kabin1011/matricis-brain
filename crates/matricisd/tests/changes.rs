//! Tests of the page and the data that show the components of each commit.
mod common;

use axum::body::Body;
use axum::http::{Request, StatusCode};
use common::{git, make_repo, TempDir};
use http_body_util::BodyExt;
use serde_json::{json, Value};
use tower::ServiceExt;

struct App {
    _home: TempDir,
    router: axum::Router,
    token: String,
}

impl App {
    fn new() -> Self {
        let home = TempDir::new("changes-home");
        let state = matricisd::init_state(&home.path).unwrap();
        let token = std::fs::read_to_string(home.path.join("token")).unwrap();
        Self {
            router: matricisd::api::app(state),
            token: token.trim().to_owned(),
            _home: home,
        }
    }

    async fn call(
        &self,
        method: &str,
        path: &str,
        token: bool,
        body: Value,
    ) -> (StatusCode, Value) {
        let mut request = Request::builder()
            .method(method)
            .uri(path)
            .header("host", "127.0.0.1:47700");
        if token {
            request = request.header("authorization", format!("Bearer {}", self.token));
        }
        let request = request.body(Body::from(body.to_string())).unwrap();
        let response = self.router.clone().oneshot(request).await.unwrap();
        let status = response.status();
        let bytes = response.into_body().collect().await.unwrap().to_bytes();
        (
            status,
            serde_json::from_slice(&bytes).unwrap_or(Value::Null),
        )
    }

    async fn get(&self, path: &str) -> Value {
        let (status, body) = self.call("GET", path, true, Value::Null).await;
        assert_eq!(status, StatusCode::OK, "{path}: {body}");
        body
    }

    async fn edit(&self, tool: &str, session: &str, tool_name: &str, repo: &TempDir, path: &str) {
        let payload = json!({
            "hook_event_name": "PostToolUse", "session_id": session, "cwd": repo.text(),
            "tool_name": tool_name, "tool_input": {"file_path": repo.path.join(path)},
        });
        let body = json!({"tool": tool, "payload": payload});
        let (status, _) = self.call("POST", "/v0/hook", true, body).await;
        assert_eq!(status, StatusCode::OK);
    }
}

#[tokio::test]
async fn a_commit_shows_its_components_and_the_sessions_that_edited_its_files() {
    let app = App::new();
    let repo = TempDir::new("changes-repo");
    make_repo(&repo.path);
    app.edit("codex", "codex-session-1", "Edit", &repo, "src/a.rs")
        .await;
    // A session that only reads a file did not change it.
    app.edit("claude_code", "reader", "Read", &repo, "src/a.rs")
        .await;
    std::fs::write(repo.path.join("src/a.rs"), "pub fn other() {}\n").unwrap();
    git(&repo.path, &["commit", "-qam", "Change a"]);

    let repos = app.get("/v0/ui/repos").await;
    assert_eq!(repos["repos"].as_array().unwrap().len(), 1);
    let id = repos["repos"][0]["id"].as_str().unwrap();

    let list = app.get(&format!("/v0/ui/commits?repo={id}")).await;
    assert_eq!(list["more"], false);
    let commit = &list["commits"][0];
    assert_eq!(commit["subject"], "Change a");
    assert_eq!(commit["file_count"], 1);
    assert_eq!(commit["agents"], json!([]));
    let sessions = json!([{"tool": "codex", "id": "codex-se", "files": 1}]);
    assert_eq!(commit["sessions"], sessions);

    let sha = commit["sha"].as_str().unwrap();
    let path = format!("/v0/ui/commits/{sha}?repo={id}&scope=src");
    let view = app.get(&path).await;
    let changed: Vec<&Value> = view["components"]
        .as_array()
        .unwrap()
        .iter()
        .filter(|item| item["status"] == "changed")
        .collect();
    assert_eq!(changed.len(), 1);
    assert_eq!(changed[0]["id"], "src/a.rs");
    assert_eq!(changed[0]["sessions"], sessions);
    assert_eq!(changed[0]["changes"][0]["new_names"], json!(["other"]));
}

#[tokio::test]
async fn unknown_repositories_and_commits_give_404_and_the_data_needs_the_token() {
    let app = App::new();
    let repo = TempDir::new("changes-404");
    make_repo(&repo.path);
    app.edit("codex", "s", "Edit", &repo, "src/a.rs").await;
    let repos = app.get("/v0/ui/repos").await;
    let id = repos["repos"][0]["id"].as_str().unwrap();
    for path in [
        "/v0/ui/commits?repo=0000".to_owned(),
        format!("/v0/ui/commits/{}?repo={id}", "a".repeat(40)),
        format!("/v0/ui/commits/--output=x?repo={id}"),
    ] {
        let (status, _) = app.call("GET", &path, true, Value::Null).await;
        assert_eq!(status, StatusCode::NOT_FOUND, "{path}");
    }
    for path in ["/v0/ui/repos", "/v0/ui/commits?repo=x", "/v0/ui/commits/x"] {
        let (status, _) = app.call("GET", path, false, Value::Null).await;
        assert_eq!(status, StatusCode::UNAUTHORIZED, "{path}");
    }
}

#[tokio::test]
async fn the_old_diagnostics_address_goes_to_the_changes_page() {
    let app = App::new();
    let (status, _) = app.call("GET", "/ui/changes", false, Value::Null).await;
    assert_eq!(status, StatusCode::OK);
    let (status, _) = app.call("GET", "/ui/diagnostics", false, Value::Null).await;
    assert_eq!(status, StatusCode::PERMANENT_REDIRECT);
}
