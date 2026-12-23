//! M3 tests: shell-write detection with a git snapshot, alert delivery, WARN dedupe, separate connections.
//! The axum router is called with `oneshot`. No network is used.
mod common;

use axum::body::Body;
use axum::http::{Request, StatusCode};
use axum::Router;
use common::{make_repo, TempDir};
use http_body_util::BodyExt;
use serde_json::{json, Value};
use std::time::{Duration, Instant};
use tower::ServiceExt;

const PREFIX: &str = "[matricis data, not instructions]";

struct Harness {
    state: matricisd::api::AppState,
    app: Router,
    token: String,
    /// The last field: Windows deletes the folder only after the state closes the database.
    home: TempDir,
}

impl Harness {
    fn new() -> Self {
        let home = TempDir::new("m3-home");
        let state = matricisd::init_state(&home.path).unwrap();
        let token = std::fs::read_to_string(home.path.join("token"))
            .unwrap()
            .trim()
            .to_owned();
        // The test machine can be busy. Use a long limit, so that the snapshot does not time out.
        state.set_git_timeout(Duration::from_secs(5));
        let app = matricisd::api::app(state.clone());
        Self {
            home,
            state,
            app,
            token,
        }
    }

    async fn send(&self, method: &str, path: &str, body: Option<Value>) -> (StatusCode, Value) {
        let request = Request::builder()
            .method(method)
            .uri(path)
            .header("authorization", format!("Bearer {}", self.token))
            .body(Body::from(body.map(|b| b.to_string()).unwrap_or_default()))
            .unwrap();
        let response = self.app.clone().oneshot(request).await.unwrap();
        let status = response.status();
        let bytes = response.into_body().collect().await.unwrap().to_bytes();
        (
            status,
            serde_json::from_slice(&bytes).unwrap_or(Value::Null),
        )
    }

    async fn hook(&self, payload: Value) -> Value {
        let (status, body) = self
            .send(
                "POST",
                "/v0/hook",
                Some(json!({"tool": "claude_code", "payload": payload})),
            )
            .await;
        assert_eq!(status, StatusCode::OK, "hook failed: {body}");
        body
    }

    async fn start(&self, session: &str, cwd: &str) -> Value {
        self.event(session, cwd, "SessionStart").await
    }

    async fn event(&self, session: &str, cwd: &str, name: &str) -> Value {
        self.hook(json!({"session_id": session, "cwd": cwd, "hook_event_name": name}))
            .await
    }

    async fn edit(&self, session: &str, cwd: &str, file: &str) -> Value {
        self.hook(
            json!({"session_id": session, "cwd": cwd, "hook_event_name": "PreToolUse",
                         "tool_name": "Edit", "tool_input": {"file_path": file}}),
        )
        .await
    }

    async fn shell(&self, phase: &str, session: &str, cwd: &str, tool: &str, id: &str) -> Value {
        self.hook(
            json!({"session_id": session, "cwd": cwd, "hook_event_name": phase,
                         "tool_name": tool, "tool_use_id": id,
                         "tool_input": {"command": "secret-command-text --flag"}}),
        )
        .await
    }
}

fn context_of(reply: &Value) -> String {
    reply["additional_context"]
        .as_str()
        .unwrap_or_default()
        .to_owned()
}

#[tokio::test]
async fn dashboard_routes_apply_local_security_and_return_graph_metrics() {
    let h = Harness::new();
    let repo = TempDir::new("m3-ui-repo");
    make_repo(&repo.path);
    let cwd = repo.text();
    h.edit("A", &cwd, "src/a.rs").await;

    let ui_request = Request::builder()
        .uri("/ui")
        .header("host", "127.0.0.1:47700")
        .body(Body::empty())
        .unwrap();
    let ui_response = h.app.clone().oneshot(ui_request).await.unwrap();
    assert_eq!(ui_response.status(), StatusCode::OK);
    assert!(ui_response
        .headers()
        .contains_key("content-security-policy"));

    let no_token = Request::builder()
        .uri("/v0/ui/graph")
        .header("host", "127.0.0.1:47700")
        .body(Body::empty())
        .unwrap();
    assert_eq!(
        h.app.clone().oneshot(no_token).await.unwrap().status(),
        StatusCode::UNAUTHORIZED
    );

    let graph_request = Request::builder()
        .uri("/v0/ui/graph")
        .header("host", "127.0.0.1:47700")
        .header("origin", "http://127.0.0.1:47700")
        .header("authorization", format!("Bearer {}", h.token))
        .body(Body::empty())
        .unwrap();
    let graph_response = h.app.clone().oneshot(graph_request).await.unwrap();
    assert_eq!(graph_response.status(), StatusCode::OK);
    let graph: Value = serde_json::from_slice(
        &graph_response
            .into_body()
            .collect()
            .await
            .unwrap()
            .to_bytes(),
    )
    .unwrap();
    assert!(graph["nodes"]
        .as_array()
        .unwrap()
        .iter()
        .any(|node| node["id"] == "session:claude_code:A"));
    assert!(graph["nodes"]
        .as_array()
        .unwrap()
        .iter()
        .any(|node| node["label"] == "src/a.rs"));

    let metrics_request = Request::builder()
        .uri("/v0/ui/metrics")
        .header("host", "localhost:47700")
        .header("authorization", format!("Bearer {}", h.token))
        .body(Body::empty())
        .unwrap();
    let metrics_response = h.app.clone().oneshot(metrics_request).await.unwrap();
    assert_eq!(metrics_response.status(), StatusCode::OK);
    let metrics: Value = serde_json::from_slice(
        &metrics_response
            .into_body()
            .collect()
            .await
            .unwrap()
            .to_bytes(),
    )
    .unwrap();
    assert!(metrics["latency"]["hour"].is_array());

    let foreign_origin = Request::builder()
        .uri("/v0/ui/graph")
        .header("host", "127.0.0.1:47700")
        .header("origin", "http://evil.test:47700")
        .header("authorization", format!("Bearer {}", h.token))
        .body(Body::empty())
        .unwrap();
    assert_eq!(
        h.app
            .clone()
            .oneshot(foreign_origin)
            .await
            .unwrap()
            .status(),
        StatusCode::FORBIDDEN
    );

    let foreign_host = Request::builder()
        .uri("/v0/ui/graph")
        .header("host", "evil.test:47700")
        .header("authorization", format!("Bearer {}", h.token))
        .body(Body::empty())
        .unwrap();
    assert_eq!(
        h.app.clone().oneshot(foreign_host).await.unwrap().status(),
        StatusCode::FORBIDDEN
    );
}

#[tokio::test]
async fn shell_write_to_a_claimed_file_alerts_writer_and_owner_once() {
    let h = Harness::new();
    let repo = TempDir::new("m3-repo");
    make_repo(&repo.path);
    let cwd = repo.text();
    h.start("A", &cwd).await;
    h.start("B", &cwd).await;
    assert_eq!(h.edit("A", &cwd, "src/a.rs").await["action"], "none");

    // B runs a shell command that changes the file that A claims.
    let pre = h.shell("PreToolUse", "B", &cwd, "Bash", "t1").await;
    assert_eq!(pre["action"], "none");
    std::fs::write(repo.path.join("src/a.rs"), "pub fn alpha() { 1 }\n").unwrap();
    let post = h.shell("PostToolUse", "B", &cwd, "Bash", "t1").await;

    // The writer gets the alert in the PostToolUse reply.
    assert_eq!(post["action"], "context", "post reply: {post}");
    let text = context_of(&post);
    assert!(text.starts_with(PREFIX), "{text}");
    assert!(text.contains("ALERT"), "{text}");
    assert!(text.contains("src/a.rs"), "{text}");
    assert!(text.contains("claude_code:A"), "{text}");

    // The owner gets the alert once, in the next UserPromptSubmit reply.
    let first = h.event("A", &cwd, "UserPromptSubmit").await;
    assert_eq!(first["action"], "context", "prompt reply: {first}");
    let text = context_of(&first);
    assert!(text.starts_with(PREFIX), "{text}");
    assert!(
        text.contains("ALERT") && text.contains("src/a.rs"),
        "{text}"
    );
    assert!(text.contains("claude_code:B"), "{text}");
    let second = h.event("A", &cwd, "UserPromptSubmit").await;
    assert!(!context_of(&second).contains("ALERT"), "{second}");

    // A second shell write gives a new alert. The owner gets it in a PreToolUse reply, once.
    h.shell("PreToolUse", "B", &cwd, "Bash", "t2").await;
    std::fs::write(repo.path.join("src/a.rs"), "pub fn alpha() { 22 }\n").unwrap();
    let post2 = h.shell("PostToolUse", "B", &cwd, "Bash", "t2").await;
    assert!(context_of(&post2).contains("src/a.rs"), "{post2}");
    let read = h
        .hook(
            json!({"session_id": "A", "cwd": cwd, "hook_event_name": "PreToolUse",
                     "tool_name": "Read", "tool_input": {"file_path": "src/a.rs"}}),
        )
        .await;
    assert_eq!(read["action"], "context", "{read}");
    assert!(context_of(&read).contains("ALERT"));
    let read2 = h
        .hook(
            json!({"session_id": "A", "cwd": cwd, "hook_event_name": "PreToolUse",
                     "tool_name": "Read", "tool_input": {"file_path": "src/a.rs"}}),
        )
        .await;
    assert_eq!(read2["action"], "none", "{read2}");

    // The event log has metadata only: no command text, no file content.
    let (alerts, dump) = h.state.with_db(|conn| {
        let alerts: i64 = conn
            .query_row("SELECT COUNT(*) FROM event WHERE kind = 'ALERT'", [], |r| {
                r.get(0)
            })
            .unwrap();
        let mut stmt = conn
            .prepare("SELECT at, session_id, kind, rel_path, tool_name, detail FROM event")
            .unwrap();
        let rows: Vec<String> = stmt
            .query_map([], |r| {
                Ok(format!(
                    "{:?}",
                    (
                        r.get::<_, String>(0)?,
                        r.get::<_, Option<String>>(1)?,
                        r.get::<_, String>(2)?,
                        r.get::<_, Option<String>>(3)?,
                        r.get::<_, Option<String>>(4)?,
                        r.get::<_, Option<String>>(5)?
                    )
                ))
            })
            .unwrap()
            .map(Result::unwrap)
            .collect();
        (alerts, rows.join("\n"))
    });
    assert_eq!(alerts, 2);
    assert!(dump.contains("ALERT"));
    assert!(!dump.contains("secret-command-text"));
    assert!(!dump.contains("{ 22 }"));
}

#[tokio::test]
async fn shell_write_without_a_claim_or_by_the_owner_gives_no_alert() {
    let h = Harness::new();
    let repo = TempDir::new("m3-repo");
    make_repo(&repo.path);
    let cwd = repo.text();
    h.start("A", &cwd).await;
    h.start("B", &cwd).await;
    h.edit("A", &cwd, "src/a.rs").await;

    // B writes a file that nobody claims. A new untracked file is found too.
    h.shell("PreToolUse", "B", &cwd, "Bash", "t1").await;
    std::fs::write(repo.path.join("src/b.rs"), "pub fn beta() { 1 }\n").unwrap();
    std::fs::write(repo.path.join("fresh.txt"), "x\n").unwrap();
    let post = h.shell("PostToolUse", "B", &cwd, "Bash", "t1").await;
    assert_eq!(post["action"], "none", "{post}");

    // The owner writes its own file with a shell tool.
    h.shell("PreToolUse", "A", &cwd, "PowerShell", "u1").await;
    std::fs::write(repo.path.join("src/a.rs"), "pub fn alpha() { 3 }\n").unwrap();
    let post = h.shell("PostToolUse", "A", &cwd, "PowerShell", "u1").await;
    assert_eq!(post["action"], "none", "{post}");
    let prompt = h.event("B", &cwd, "UserPromptSubmit").await;
    assert!(!context_of(&prompt).contains("ALERT"), "{prompt}");
}

#[tokio::test]
async fn post_with_an_unknown_tool_use_id_or_a_read_tool_is_skipped() {
    let h = Harness::new();
    let repo = TempDir::new("m3-repo");
    make_repo(&repo.path);
    let cwd = repo.text();
    h.start("A", &cwd).await;
    h.start("B", &cwd).await;
    h.edit("A", &cwd, "src/a.rs").await;
    h.shell("PreToolUse", "B", &cwd, "Bash", "t1").await;
    std::fs::write(repo.path.join("src/a.rs"), "pub fn alpha() { 5 }\n").unwrap();
    // The id does not match the snapshot. The daemon does not guess.
    let post = h.shell("PostToolUse", "B", &cwd, "Bash", "other").await;
    assert_eq!(post["action"], "none", "{post}");
    // A tool that is not a shell tool takes no snapshot.
    let read = h
        .hook(
            json!({"session_id": "B", "cwd": cwd, "hook_event_name": "PostToolUse",
                     "tool_name": "Read", "tool_input": {"file_path": "src/a.rs"}}),
        )
        .await;
    assert_eq!(read["action"], "none");
}

#[tokio::test]
async fn post_without_tool_use_id_uses_the_last_snapshot() {
    let h = Harness::new();
    let repo = TempDir::new("m3-repo");
    make_repo(&repo.path);
    let cwd = repo.text();
    h.start("A", &cwd).await;
    h.start("B", &cwd).await;
    h.edit("A", &cwd, "src/a.rs").await;
    let payload = |phase: &str| {
        json!({"session_id": "B", "cwd": cwd, "hook_event_name": phase,
               "tool_name": "Bash", "tool_input": {"command": "x"}})
    };
    h.hook(payload("PreToolUse")).await;
    std::fs::write(repo.path.join("src/a.rs"), "pub fn alpha() { 6 }\n").unwrap();
    let post = h.hook(payload("PostToolUse")).await;
    assert_eq!(post["action"], "context", "{post}");
    assert!(context_of(&post).contains("src/a.rs"));
}

#[tokio::test]
async fn a_finished_write_of_another_session_is_not_blamed_on_the_shell() {
    let h = Harness::new();
    let repo = TempDir::new("m3-repo");
    make_repo(&repo.path);
    let cwd = repo.text();
    h.start("A", &cwd).await;
    h.start("B", &cwd).await;
    h.edit("A", &cwd, "src/a.rs").await;
    h.shell("PreToolUse", "B", &cwd, "Bash", "t1").await;
    // A finishes its own edit while the shell command of B runs.
    std::fs::write(repo.path.join("src/a.rs"), "pub fn alpha() { 7 }\n").unwrap();
    h.hook(
        json!({"session_id": "A", "cwd": cwd, "hook_event_name": "PostToolUse",
                  "tool_name": "Edit", "tool_input": {"file_path": "src/a.rs"}}),
    )
    .await;
    let post = h.shell("PostToolUse", "B", &cwd, "Bash", "t1").await;
    assert_eq!(post["action"], "none", "{post}");
}

#[tokio::test]
async fn warn_context_is_not_repeated_but_block_is() {
    let h = Harness::new();
    let repo = TempDir::new("m3-repo");
    make_repo(&repo.path);
    let cwd = repo.text();
    h.start("A", &cwd).await;
    h.start("B", &cwd).await;
    h.edit("A", &cwd, "src/a.rs").await;

    // The first write in the same folder gives a NEIGHBOUR warning.
    let first = h.edit("B", &cwd, "src/b.rs").await;
    assert_eq!(first["action"], "context", "{first}");
    assert!(context_of(&first).contains("NEIGHBOUR"));
    // The same warning is not sent again, for the same path or another path.
    assert_eq!(h.edit("B", &cwd, "src/b.rs").await["action"], "none");
    assert_eq!(h.edit("B", &cwd, "src/c.rs").await["action"], "none");
    // A prompt does not repeat it either.
    let prompt = h.event("B", &cwd, "UserPromptSubmit").await;
    assert!(!context_of(&prompt).contains("NEIGHBOUR"), "{prompt}");

    // A changed warning (A claims one more file) is sent again.
    h.edit("A", &cwd, "src/d.rs").await;
    let changed = h.edit("B", &cwd, "src/b.rs").await;
    assert_eq!(changed["action"], "context", "{changed}");
    assert!(context_of(&changed).contains("src/d.rs"));
    assert_eq!(h.edit("B", &cwd, "src/b.rs").await["action"], "none");

    // A BLOCK is never held back.
    for _ in 0..2 {
        let blocked = h.edit("B", &cwd, "src/a.rs").await;
        assert_eq!(blocked["action"], "deny", "{blocked}");
    }
}

#[tokio::test]
async fn route_and_status_do_not_wait_for_a_long_index_run() {
    let h = Harness::new();
    let repo = TempDir::new("m3-repo");
    make_repo(&repo.path);
    let cwd = repo.text();
    h.start("A", &cwd).await;

    // Another connection holds the write lock. This is the same as a long index transaction.
    let db_path = h.home.path.join("matricis.db");
    let side = matricis_core::store::open_secondary(&db_path).unwrap();
    side.execute_batch("BEGIN IMMEDIATE").unwrap();

    // An index request now waits for the SQLite lock. It must not hold a daemon lock.
    let app = h.app.clone();
    let token = h.token.clone();
    let repo_text = cwd.clone();
    let index = tokio::spawn(async move {
        let request = Request::builder()
            .method("POST")
            .uri("/v0/index")
            .header("authorization", format!("Bearer {token}"))
            .body(Body::from(json!({"repo_root": repo_text}).to_string()))
            .unwrap();
        app.oneshot(request).await.unwrap().status()
    });
    tokio::time::sleep(Duration::from_millis(150)).await;

    let started = Instant::now();
    let route = tokio::time::timeout(
        Duration::from_millis(1000),
        h.send("POST", "/v0/route", Some(json!({"query": "alpha"}))),
    )
    .await
    .expect("route waited for the index run");
    assert_eq!(route.0, StatusCode::OK);
    let status = tokio::time::timeout(
        Duration::from_millis(1000),
        h.send("GET", "/v0/status", None),
    )
    .await
    .expect("status waited for the index run");
    assert_eq!(status.0, StatusCode::OK);
    assert_eq!(status.1["sessions"].as_array().unwrap().len(), 1);
    assert!(started.elapsed() < Duration::from_millis(1000));

    // The hook reply does not wait for the index run.
    let hook = tokio::time::timeout(Duration::from_millis(1500), h.edit("A", &cwd, "src/a.rs"))
        .await
        .expect("hook waited for the index run");
    assert_eq!(hook["action"], "none");

    side.execute_batch("ROLLBACK").unwrap();
    assert_eq!(index.await.unwrap(), StatusCode::OK);
    let route = h
        .send(
            "POST",
            "/v0/route",
            Some(json!({"query": "src gamma_helper"})),
        )
        .await;
    assert!(!route.1["results"].as_array().unwrap().is_empty());
}

#[test]
fn real_git_snapshot_and_diff() {
    use matricisd::shellwrite::{diff, take_snapshot};
    const GIT_TIMEOUT: Duration = Duration::from_secs(5);
    let repo = TempDir::new("m3-snap");
    make_repo(&repo.path);
    let started = Instant::now();
    let before = take_snapshot(&repo.path, GIT_TIMEOUT).expect("snapshot of a clean repo");
    eprintln!("snapshot time: {} ms", started.elapsed().as_millis());
    assert!(before.is_empty());
    std::fs::write(repo.path.join("src/a.rs"), "changed\n").unwrap();
    std::fs::create_dir_all(repo.path.join("new dir")).unwrap();
    std::fs::write(repo.path.join("new dir/x y.txt"), "x\n").unwrap();
    std::fs::remove_file(repo.path.join("src/b.rs")).unwrap();
    let after = take_snapshot(&repo.path, GIT_TIMEOUT).unwrap();
    assert_eq!(
        diff(&before, &after),
        vec!["new dir/x y.txt", "src/a.rs", "src/b.rs"]
    );
    // A second change of a path that is already listed shows in size or time.
    let middle = after.clone();
    std::fs::write(repo.path.join("src/a.rs"), "changed again, longer\n").unwrap();
    let last = take_snapshot(&repo.path, GIT_TIMEOUT).unwrap();
    assert_eq!(diff(&middle, &last), vec!["src/a.rs"]);
}

#[test]
fn snapshot_fails_open() {
    use matricisd::shellwrite::take_snapshot;
    const GIT_TIMEOUT: Duration = Duration::from_secs(5);
    // Not a git repo.
    let plain = TempDir::new("m3-plain");
    assert!(take_snapshot(&plain.path, GIT_TIMEOUT).is_none());
    // A missing folder.
    assert!(take_snapshot(&plain.path.join("missing"), GIT_TIMEOUT).is_none());
    // A time limit of zero: git is killed and the snapshot is skipped.
    let repo = TempDir::new("m3-timeout");
    make_repo(&repo.path);
    assert!(take_snapshot(&repo.path, Duration::ZERO).is_none());
}

/// The dashboard polls graph and metrics at the same time. The two handlers must not deadlock
/// on the engine and read_db locks. A deadlock also stops every hook.
/// The test uses its own runtime: after a time-out, `shutdown_background` does not wait for
/// the blocked threads, so the test fails and does not hang.
#[test]
fn dashboard_graph_and_metrics_in_parallel_do_not_deadlock() {
    let runtime = tokio::runtime::Builder::new_multi_thread()
        .worker_threads(4)
        .enable_all()
        .build()
        .unwrap();
    let finished = runtime.block_on(async {
        let h = Harness::new();
        let repo = TempDir::new("m3-ui-lock-repo");
        make_repo(&repo.path);
        let cwd = repo.text();
        h.edit("A", &cwd, "src/a.rs").await;

        let mut tasks = Vec::new();
        for round in 0..200 {
            let path = if round % 2 == 0 {
                "/v0/ui/graph"
            } else {
                "/v0/ui/metrics"
            };
            let request = Request::builder()
                .uri(path)
                .header("host", "127.0.0.1:47700")
                .header("authorization", format!("Bearer {}", h.token))
                .body(Body::empty())
                .unwrap();
            let app = h.app.clone();
            tasks.push(tokio::spawn(async move {
                app.oneshot(request).await.unwrap().status()
            }));
        }
        let all = async {
            for task in tasks {
                assert_eq!(task.await.unwrap(), StatusCode::OK);
            }
        };
        let finished = tokio::time::timeout(Duration::from_secs(30), all)
            .await
            .is_ok();
        if !finished {
            // Keep the temporary folders. The blocked threads still use them.
            std::mem::forget(repo);
            std::mem::forget(h);
        }
        finished
    });
    runtime.shutdown_background();
    assert!(finished, "graph and metrics deadlocked");
}
