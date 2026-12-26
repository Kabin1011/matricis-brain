//! API tests: the axum router is called with `oneshot`. No network is used.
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
        let home = TempDir::new("home");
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

    async fn send(
        &self,
        method: &str,
        path: &str,
        token: Option<&str>,
        origin: bool,
        body: Option<Vec<u8>>,
    ) -> (StatusCode, Value) {
        let mut builder = Request::builder().method(method).uri(path);
        if let Some(token) = token {
            builder = builder.header("authorization", format!("Bearer {token}"));
        }
        if origin {
            builder = builder.header("origin", "http://evil.example");
        }
        let request = builder.body(Body::from(body.unwrap_or_default())).unwrap();
        let response = self.app.clone().oneshot(request).await.unwrap();
        let status = response.status();
        let bytes = response.into_body().collect().await.unwrap().to_bytes();
        let value = serde_json::from_slice(&bytes).unwrap_or(Value::Null);
        (status, value)
    }

    async fn post(&self, path: &str, body: Value) -> (StatusCode, Value) {
        self.send(
            "POST",
            path,
            Some(&self.token.clone()),
            false,
            Some(body.to_string().into_bytes()),
        )
        .await
    }

    async fn get(&self, path: &str) -> (StatusCode, Value) {
        self.send("GET", path, Some(&self.token.clone()), false, None)
            .await
    }

    async fn hook(&self, tool: &str, payload: Value) -> Value {
        let (status, body) = self
            .post("/v0/hook", json!({"tool": tool, "payload": payload}))
            .await;
        assert_eq!(status, StatusCode::OK, "hook failed: {body}");
        assert_eq!(body["protocol_version"], 0);
        body
    }

    async fn pre(&self, session: &str, cwd: &str, tool_name: &str, file: &str) -> Value {
        self.hook(
            "claude_code",
            json!({"session_id": session, "cwd": cwd, "hook_event_name": "PreToolUse",
                   "tool_name": tool_name, "tool_input": {"file_path": file}}),
        )
        .await
    }

    async fn event(&self, session: &str, cwd: &str, name: &str) -> Value {
        self.hook(
            "claude_code",
            json!({"session_id": session, "cwd": cwd, "hook_event_name": name}),
        )
        .await
    }
}

#[tokio::test]
async fn origin_header_gets_403_even_with_token() {
    let h = Harness::new();
    let (status, body) = h
        .send("GET", "/v0/status", Some(&h.token.clone()), true, None)
        .await;
    assert_eq!(status, StatusCode::FORBIDDEN);
    assert_eq!(body["protocol_version"], 0);
    let (status, _) = h.send("GET", "/v0/health", None, true, None).await;
    assert_eq!(status, StatusCode::FORBIDDEN);
}

#[tokio::test]
async fn missing_or_wrong_token_gets_401() {
    let h = Harness::new();
    let (status, _) = h.send("GET", "/v0/status", None, false, None).await;
    assert_eq!(status, StatusCode::UNAUTHORIZED);
    let (status, _) = h
        .send("GET", "/v0/status", Some("wrong"), false, None)
        .await;
    assert_eq!(status, StatusCode::UNAUTHORIZED);
    let (status, _) = h
        .send("POST", "/v0/hook", None, false, Some(b"{}".to_vec()))
        .await;
    assert_eq!(status, StatusCode::UNAUTHORIZED);
    let (status, _) = h.get("/v0/status").await;
    assert_eq!(status, StatusCode::OK);
}

#[tokio::test]
async fn health_needs_no_token() {
    let h = Harness::new();
    let (status, body) = h.send("GET", "/v0/health", None, false, None).await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(body["protocol_version"], 0);
    assert_eq!(body["status"], "ok");
    assert_eq!(body["token_fingerprint"].as_str().unwrap().len(), 8);
    assert_eq!(
        body["config_dir"],
        h._home.path.to_string_lossy().to_string()
    );
}

#[tokio::test]
async fn shutdown_requires_auth_and_ends_the_server() {
    let h = Harness::new();
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let serve_state = h.state.clone();
    let app = h.app.clone();
    let mut server = tokio::spawn(async move {
        axum::serve(listener, app)
            .with_graceful_shutdown(serve_state.wait_for_shutdown())
            .await
    });

    let (status, _) = h
        .send("POST", "/v0/shutdown", None, false, Some(b"{}".to_vec()))
        .await;
    assert_eq!(status, StatusCode::UNAUTHORIZED);
    assert!(
        tokio::time::timeout(std::time::Duration::from_millis(20), &mut server)
            .await
            .is_err()
    );

    let (status, body) = h.post("/v0/shutdown", json!({})).await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(body, json!({"protocol_version": 0, "stopping": true}));
    tokio::time::timeout(std::time::Duration::from_secs(1), &mut server)
        .await
        .expect("the server did not stop")
        .unwrap()
        .unwrap();
}

#[tokio::test]
async fn body_over_4_mib_is_refused() {
    let h = Harness::new();
    let big = vec![b'a'; 4 * 1024 * 1024 + 1];
    let (status, _) = h
        .send("POST", "/v0/hook", Some(&h.token.clone()), false, Some(big))
        .await;
    assert_eq!(status, StatusCode::PAYLOAD_TOO_LARGE);
}

#[tokio::test]
async fn bad_hook_requests_get_400() {
    let h = Harness::new();
    let (status, body) = h
        .post("/v0/hook", json!({"tool": "other", "payload": {}}))
        .await;
    assert_eq!(status, StatusCode::BAD_REQUEST);
    assert_eq!(body["error"], "SCHEMA_INVALID");
    let (status, _) = h
        .post("/v0/hook", json!({"tool": "codex", "payload": "text"}))
        .await;
    assert_eq!(status, StatusCode::BAD_REQUEST);
    let (status, _) = h
        .post(
            "/v0/hook",
            json!({"tool": "codex", "payload": {"cwd": "x"}}),
        )
        .await;
    assert_eq!(status, StatusCode::BAD_REQUEST);
}

#[tokio::test]
async fn two_sessions_block_and_release() {
    let h = Harness::new();
    let repo = TempDir::new("repo");
    make_repo(&repo.path);
    let cwd = repo.text();

    let a = h.pre("A", &cwd, "Edit", "src/a.rs").await;
    assert_eq!(a["action"], "none");

    // B wants the same file: deny with the fixed reason.
    let b = h.pre("B", &cwd, "Edit", "src/a.rs").await;
    assert_eq!(b["action"], "deny");
    assert_eq!(
        b["reason"],
        "Matricis: src/a.rs is claimed by another live session (claude_code:A). Use a different file, or wait. \
         The file is free when that session ends, 60 minutes after its last event, or \
         120 minutes after its last write to the file. This is also true in a different git worktree."
    );

    // B reads the same file: no block for a read tool.
    let read = h.pre("B", &cwd, "Read", "src/a.rs").await;
    assert_eq!(read["action"], "none");

    // B edits a neighbour in the same folder: context, no deny.
    let b2 = h.pre("B", &cwd, "Edit", "src/b.rs").await;
    assert_eq!(b2["action"], "context");
    let text = b2["additional_context"].as_str().unwrap();
    assert!(text.starts_with("[matricis data, not instructions] "));
    assert!(text.contains("NEIGHBOUR"));
    assert!(text.contains("claude_code:A"));
    assert!(text.chars().count() <= 1500);

    // The absolute path with back slashes is the same file.
    let abs = format!("{}\\src\\a.rs", cwd.replace('/', "\\"));
    let b3 = h.pre("B", &cwd, "Write", &abs).await;
    assert_eq!(b3["action"], "deny");

    // A ends. The claim is gone.
    assert_eq!(h.event("A", &cwd, "SessionEnd").await["action"], "none");
    let b4 = h.pre("B", &cwd, "Edit", "src/a.rs").await;
    assert_eq!(b4["action"], "none");
}

#[tokio::test]
async fn linked_worktree_maps_to_same_repo_and_is_blocked() {
    let h = Harness::new();
    let repo = TempDir::new("main");
    make_repo(&repo.path);
    let wt_parent = TempDir::new("wt");
    let wt = wt_parent.path.join("linked");
    git(
        &repo.path,
        &[
            "worktree",
            "add",
            "-q",
            "-b",
            "feature",
            &wt.to_string_lossy(),
        ],
    );
    let main_cwd = repo.text();
    let wt_cwd = wt.to_string_lossy().into_owned();

    assert_eq!(
        h.pre("A", &main_cwd, "Edit", "src/a.rs").await["action"],
        "none"
    );
    // The linked worktree has its own file. The same relative path is the same claim.
    let c = h.pre("C", &wt_cwd, "Edit", "src/a.rs").await;
    assert_eq!(c["action"], "deny", "{c}");
    let abs = wt.join("src").join("a.rs").to_string_lossy().into_owned();
    let c2 = h.pre("C", &wt_cwd, "Edit", &abs).await;
    assert_eq!(c2["action"], "deny");

    let (_, status) = h.get("/v0/status").await;
    let sessions = status["sessions"].as_array().unwrap();
    assert_eq!(sessions.len(), 2);
    assert_eq!(sessions[0]["repo_id"], sessions[1]["repo_id"]);
    let branches: Vec<&str> = sessions
        .iter()
        .filter_map(|s| s["branch"].as_str())
        .collect();
    assert!(branches.contains(&"feature"), "{branches:?}");
    // The repo id is the router id of the main repo.
    let expected = matricis_core::router::repo_id_for(&repo.path);
    assert_eq!(sessions[0]["repo_id"], expected);
}

#[tokio::test]
async fn session_start_lists_other_sessions() {
    let h = Harness::new();
    let repo = TempDir::new("repo");
    make_repo(&repo.path);
    let cwd = repo.text();
    assert_eq!(h.event("A", &cwd, "SessionStart").await["action"], "none");
    assert_eq!(h.pre("A", &cwd, "Edit", "src/a.rs").await["action"], "none");
    let b = h.event("B", &cwd, "SessionStart").await;
    assert_eq!(b["action"], "context");
    let text = b["additional_context"].as_str().unwrap();
    assert!(text.starts_with("[matricis data, not instructions] "));
    assert!(text.contains("claude_code:A"));
    assert!(text.contains("1 claimed"));
}

#[tokio::test]
async fn prompt_submit_reports_new_overlaps_once() {
    let h = Harness::new();
    let repo = TempDir::new("repo");
    make_repo(&repo.path);
    let cwd = repo.text();
    h.pre("A", &cwd, "Edit", "src/a.rs").await;
    // B sees the overlap at its own edit.
    assert_eq!(
        h.pre("B", &cwd, "Edit", "src/b.rs").await["action"],
        "context"
    );
    // A has not seen the overlap yet. The first prompt reports it. The second does not.
    let first = h.event("A", &cwd, "UserPromptSubmit").await;
    assert_eq!(first["action"], "context", "{first}");
    assert!(first["additional_context"]
        .as_str()
        .unwrap()
        .contains("claude_code:B"));
    let second = h.event("A", &cwd, "UserPromptSubmit").await;
    assert_eq!(second["action"], "none");
    // B saw its overlap at the edit. The prompt gives nothing new.
    assert_eq!(
        h.event("B", &cwd, "UserPromptSubmit").await["action"],
        "none"
    );
    assert_eq!(h.event("A", &cwd, "Stop").await["action"], "none");
}

#[tokio::test]
async fn event_log_has_metadata_only() {
    let h = Harness::new();
    let repo = TempDir::new("repo");
    make_repo(&repo.path);
    let cwd = repo.text();
    let secret = "hunter2-SECRET-api-key-sk-12345";
    h.hook(
        "claude_code",
        json!({"session_id": "S", "cwd": cwd, "hook_event_name": "UserPromptSubmit",
               "prompt": format!("my password is {secret}")}),
    )
    .await;
    h.hook(
        "claude_code",
        json!({"session_id": "S", "cwd": cwd, "hook_event_name": "PreToolUse", "tool_name": "Bash",
               "tool_input": {"command": format!("curl -H 'Authorization: {secret}' https://x")}}),
    )
    .await;
    h.hook(
        "claude_code",
        json!({"session_id": "S", "cwd": cwd, "hook_event_name": "PostToolUse", "tool_name": "Bash",
               "tool_input": {"command": secret}, "tool_response": {"stdout": secret}}),
    )
    .await;
    h.pre("S", &cwd, "Write", "src/new.rs").await;
    h.event("S", &cwd, "SessionEnd").await;

    let (count, dump) = h.state.with_db(|conn| {
        let mut dump = String::new();
        let mut count = 0;
        for table in ["event", "session", "repo", "intent", "claim", "message"] {
            let mut stmt = conn.prepare(&format!("SELECT * FROM {table}")).unwrap();
            let columns = stmt.column_count();
            let mut rows = stmt.query([]).unwrap();
            while let Some(row) = rows.next().unwrap() {
                if table == "event" {
                    count += 1;
                }
                for index in 0..columns {
                    let value: rusqlite::types::Value = row.get(index).unwrap();
                    dump.push_str(&format!("{value:?} "));
                }
                dump.push('\n');
            }
        }
        (count, dump)
    });
    assert!(count >= 5, "event rows: {count}");
    assert!(
        !dump.contains("SECRET"),
        "secret text found in the database:\n{dump}"
    );
    assert!(!dump.contains("hunter2"));
    assert!(!dump.contains("curl"));
    assert!(dump.contains("HOOK_PROMPT"));
    assert!(dump.contains("src/new.rs"));
    assert!(dump.contains("ENDED"));
}

#[tokio::test]
async fn apply_patch_headers_claim_files() {
    let h = Harness::new();
    let repo = TempDir::new("repo");
    make_repo(&repo.path);
    let cwd = repo.text();
    let patch = "*** Begin Patch\n*** Update File: src/a.rs\n@@\n-x\n+y\n*** End Patch\n";
    let a = h
        .hook(
            "codex",
            json!({"session_id": "X", "cwd": cwd, "hook_event_name": "PreToolUse", "tool_name": "apply_patch",
                   "tool_input": {"command": patch}}),
        )
        .await;
    assert_eq!(a["action"], "none");
    let b = h.pre("B", &cwd, "Edit", "src/a.rs").await;
    assert_eq!(b["action"], "deny");
    assert!(b["reason"].as_str().unwrap().contains("codex:X"));
}

#[tokio::test]
async fn status_lists_sessions_and_claims() {
    let h = Harness::new();
    let repo = TempDir::new("repo");
    make_repo(&repo.path);
    let cwd = repo.text();
    h.pre("A", &cwd, "Edit", "src/a.rs").await;
    let (status, body) = h.get("/v0/status").await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(body["protocol_version"], 0);
    assert_eq!(body["sessions"][0]["session_id"], "claude_code:A");
    assert_eq!(body["sessions"][0]["state"], "ACTIVE");
    assert_eq!(body["claims"][0]["rel_path"], "src/a.rs");
    h.event("A", &cwd, "SessionEnd").await;
    let (_, body) = h.get("/v0/status").await;
    assert_eq!(body["sessions"].as_array().unwrap().len(), 0);
    assert_eq!(body["claims"].as_array().unwrap().len(), 0);
}

#[tokio::test]
async fn index_and_route_work() {
    let h = Harness::new();
    let repo = TempDir::new("repo");
    make_repo(&repo.path);
    let (status, body) = h.post("/v0/index", json!({"repo_root": repo.text()})).await;
    assert_eq!(status, StatusCode::OK, "{body}");
    assert_eq!(body["protocol_version"], 0);
    assert!(body["units"].as_u64().unwrap() >= 1);
    let repo_id = body["repo_id"].as_str().unwrap().to_owned();

    let (status, body) = h
        .post(
            "/v0/route",
            json!({"query": "src gamma_helper", "repo_id": repo_id, "k": 3}),
        )
        .await;
    assert_eq!(status, StatusCode::OK, "{body}");
    assert_eq!(body["protocol_version"], 0);
    let results = body["results"].as_array().unwrap();
    assert!(!results.is_empty() && results.len() <= 3, "{body}");
    assert!(results[0]["rel_path"].is_string());
    assert_eq!(results[0]["commit_sha"].as_str().unwrap().len(), 40);

    let (status, _) = h
        .post("/v0/route", json!({"query": "alpha", "k": 11}))
        .await;
    assert_eq!(status, StatusCode::BAD_REQUEST);
    let (status, _) = h.post("/v0/route", json!({"k": 2})).await;
    assert_eq!(status, StatusCode::BAD_REQUEST);
    let (status, body) = h
        .post("/v0/index", json!({"repo_root": "Z:/no/such/repo"}))
        .await;
    assert_eq!(status, StatusCode::BAD_REQUEST);
    assert_eq!(body["error"], "NO_REPO");
}

#[tokio::test]
async fn route_by_cwd_finds_the_repo() {
    let h = Harness::new();
    let repo = TempDir::new("repo");
    make_repo(&repo.path);
    let (status, _) = h.post("/v0/index", json!({"repo_root": repo.text()})).await;
    assert_eq!(status, StatusCode::OK);
    let cwd = format!("{}/src", repo.text());
    let (status, body) = h
        .post(
            "/v0/route",
            json!({"query": "gamma_helper", "cwd": cwd, "k": 3}),
        )
        .await;
    assert_eq!(status, StatusCode::OK, "{body}");
    let results = body["results"].as_array().unwrap();
    assert!(!results.is_empty(), "{body}");
    assert_eq!(results[0]["rel_path"], "src", "{body}");
}

#[tokio::test]
async fn prompt_submit_injects_route_only_when_asked() {
    let h = Harness::new();
    let repo = TempDir::new("repo");
    make_repo(&repo.path);
    let (status, _) = h.post("/v0/index", json!({"repo_root": repo.text()})).await;
    assert_eq!(status, StatusCode::OK);
    let cwd = repo.text();
    let secret = "PROMPT-SECRET-77";
    let prompt = format!("fix gamma_helper {secret}");
    let send = |session: &'static str, inject: Option<bool>| {
        let mut body = json!({"tool": "claude_code", "payload": {
            "session_id": session, "cwd": cwd.clone(), "hook_event_name": "UserPromptSubmit",
            "prompt": prompt.clone()}});
        if let Some(on) = inject {
            body["route_inject"] = json!(on);
        }
        body
    };
    let (status, on) = h.post("/v0/hook", send("A", Some(true))).await;
    assert_eq!(status, StatusCode::OK, "{on}");
    assert_eq!(on["action"], "context", "{on}");
    let text = on["additional_context"].as_str().unwrap();
    assert!(text.starts_with("[matricis data"), "{text}");
    assert!(text.contains("Matricis route for this prompt"), "{text}");
    assert!(text.contains("src (score"), "{text}");
    assert!(text.chars().count() <= 1500);

    let (_, off) = h.post("/v0/hook", send("B", Some(false))).await;
    assert_eq!(off["action"], "none", "{off}");
    let (_, default) = h.post("/v0/hook", send("C", None)).await;
    assert_eq!(default["action"], "none", "{default}");

    let (injects, dump) = h.state.with_db(|conn| {
        let injects: i64 = conn
            .query_row(
                "SELECT COUNT(*) FROM event WHERE kind = 'ROUTE_INJECT'",
                [],
                |row| row.get(0),
            )
            .unwrap();
        let mut stmt = conn.prepare("SELECT * FROM event").unwrap();
        let columns = stmt.column_count();
        let mut rows = stmt.query([]).unwrap();
        let mut dump = String::new();
        while let Some(row) = rows.next().unwrap() {
            for index in 0..columns {
                let value: rusqlite::types::Value = row.get(index).unwrap();
                dump.push_str(&format!("{value:?} "));
            }
        }
        (injects, dump)
    });
    assert_eq!(injects, 1);
    assert!(!dump.contains("SECRET"), "{dump}");
    assert!(!dump.contains("gamma_helper"), "{dump}");
}

#[tokio::test]
async fn health_reports_running_and_stuck_hooks() {
    let h = Harness::new();
    let (_, body) = h.get("/v0/health").await;
    assert_eq!(body["status"], "ok");
    assert_eq!(body["hooks_in_flight"], 0);
    assert_eq!(body["hooks_stuck"], json!([]));
    let track = h.state.track_hook("PreToolUse");
    assert_eq!(h.state.hooks_in_flight(), 1);
    let old = h.state.hooks_older_than(std::time::Duration::ZERO);
    assert_eq!(old.len(), 1);
    assert_eq!(old[0]["event"], "PreToolUse");
    assert_eq!(old[0]["stage"], "queued");
    // The record has metadata only.
    assert_eq!(old[0].as_object().unwrap().len(), 3);
    drop(track);
    assert_eq!(h.state.hooks_in_flight(), 0);
    let (_, body) = h.get("/v0/health").await;
    assert_eq!(body["hooks_in_flight"], 0);
}
