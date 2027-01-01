//! Tests of the read-only task page. The table definitions come from the source of the bot.
mod common;

use axum::body::Body;
use axum::http::{Request, StatusCode};
use common::TempDir;
use http_body_util::BodyExt;
use rusqlite::Connection;
use serde_json::{json, Value};
use std::path::Path;
use tower::ServiceExt;

const BOT_STORE: &str = include_str!("../../../proto/intake/store.py");

fn bot_db(folder: &Path) -> Connection {
    let schema = BOT_STORE
        .split("\"\"\"")
        .nth(3)
        .expect("the schema of the bot");
    assert!(schema.contains("CREATE TABLE"), "{schema}");
    let conn = Connection::open(folder.join("intake.db")).unwrap();
    conn.execute_batch(schema).unwrap();
    conn.execute(
        "INSERT INTO batch(id,created,commit_id,messages,warnings,stats) VALUES(1,1,'','[\"CHAT-SECRET\"]','[]','[]')",
        [],
    )
    .unwrap();
    conn
}

fn add_draft(conn: &Connection, number: i64, state: &str, body: Value) {
    conn.execute(
        "INSERT INTO draft(id,batch,state,body,quotes,changed) VALUES(?1,1,?2,?3,'[\"CHAT-SECRET\"]',10)",
        (number, state, body.to_string()),
    )
    .unwrap();
}

struct App {
    state: matricisd::api::AppState,
    home: TempDir,
    router: axum::Router,
    token: String,
}

fn app() -> App {
    let home = TempDir::new("tasks");
    let state = matricisd::init_state(&home.path).unwrap();
    state.set_intake_dir(home.path.clone());
    let token = std::fs::read_to_string(home.path.join("token")).unwrap();
    App {
        router: matricisd::api::app(state.clone()),
        state,
        token: token.trim().to_owned(),
        home,
    }
}

impl App {
    async fn call(&self, method: &str, path: &str, token: bool) -> (StatusCode, String) {
        let mut request = Request::builder()
            .method(method)
            .uri(path)
            .header("host", "127.0.0.1:47700");
        if token {
            request = request.header("authorization", format!("Bearer {}", self.token));
        }
        let request = request.body(Body::empty()).unwrap();
        let response = self.router.clone().oneshot(request).await.unwrap();
        let status = response.status();
        let bytes = response.into_body().collect().await.unwrap().to_bytes();
        (status, String::from_utf8(bytes.to_vec()).unwrap())
    }

    async fn get(&self, path: &str) -> Value {
        let (status, body) = self.call("GET", path, true).await;
        assert_eq!(status, StatusCode::OK, "{body}");
        serde_json::from_str(&body).unwrap()
    }
}

#[tokio::test]
async fn the_agent_stream_is_private_and_follows_one_task() {
    let app = app();
    let conn = bot_db(&app.home.path);
    let body = json!({"repo":"clock","live":{"provider":"codex","stage":"code","busy":true}});
    add_draft(&conn, 1, "working", body.clone());
    add_draft(&conn, 2, "working", body);
    conn.execute_batch("INSERT INTO conversation(request,task,repo,draft,provider,kind,message,state,thread,changed)
         VALUES('a','T-0001','clock',1,'codex','chat','Hello','running','PRIVATE-ID',1),
         ('b','T-0002','clock',2,'claude','chat','Other task','running','',1);").unwrap();
    let path = "/v0/ui/tasks/1/stream";
    assert_eq!(
        app.call("GET", path, false).await.0,
        StatusCode::UNAUTHORIZED
    );
    let request = Request::builder()
        .uri(path)
        .header("host", "127.0.0.1:47700")
        .header("authorization", format!("Bearer {}", app.token))
        .body(Body::empty())
        .unwrap();
    let mut stream = app
        .router
        .clone()
        .oneshot(request)
        .await
        .unwrap()
        .into_body();
    let read = |bytes: axum::body::Bytes| String::from_utf8(bytes.to_vec()).unwrap();
    let first = read(stream.frame().await.unwrap().unwrap().into_data().unwrap());
    assert!(first.contains("Hello"));
    for secret in ["Other task", "CHAT-SECRET", "PRIVATE-ID"] {
        assert!(!first.contains(secret));
    }
    let task = app.get("/v0/ui/tasks/1").await;
    assert_eq!(task["column"], "working");
    assert_eq!(task["can_check"], false);
    conn.execute(
        "UPDATE conversation SET answer='Partial',changed=2 WHERE request='a'",
        [],
    )
    .unwrap();
    let frame = tokio::time::timeout(std::time::Duration::from_secs(4), stream.frame())
        .await
        .unwrap()
        .unwrap()
        .unwrap();
    assert!(read(frame.into_data().unwrap()).contains("Partial"));
}

#[tokio::test]
async fn each_state_goes_to_its_column() {
    let app = app();
    let conn = bot_db(&app.home.path);
    let draft = |title: &str| json!({"title": title, "type": "bug", "missing": []});
    add_draft(&conn, 1, "draft", draft("ready"));
    add_draft(
        &conn,
        2,
        "draft",
        json!({"title": "empty field", "missing": ["Time"]}),
    );
    add_draft(&conn, 3, "replaced", draft("old version"));
    add_draft(
        &conn,
        30,
        "duplicate",
        json!({"title": "again", "same": {"number": 1, "reason": "r", "adds": ["step 2"]}}),
    );
    add_draft(&conn, 4, "rejected", draft("rejected"));
    let ask = json!([{"text": "Which zone?", "blocking": true}, {"text": "Which colour?", "blocking": false}]);
    add_draft(&conn, 5, "draft", json!({"title": "ask", "questions": ask}));
    add_draft(&conn, 6, "working", json!({"title": "s", "session": "u"}));
    conn.execute("UPDATE draft SET changed = unixepoch() WHERE id = 6", [])
        .unwrap();
    add_draft(&conn, 7, "done", draft("done"));
    add_draft(&conn, 8, "approved", draft("older version"));

    let body = app.get("/v0/ui/tasks").await;
    let seen: Vec<(i64, &str, &str)> = body["tasks"]
        .as_array()
        .unwrap()
        .iter()
        .map(|task| {
            (
                task["number"].as_i64().unwrap(),
                task["column"].as_str().unwrap(),
                task["note"].as_str().unwrap(),
            )
        })
        .collect();
    assert_eq!(
        seen,
        [
            (8, "closed", "Closed in an older version."),
            (7, "closed", "Done"),
            (6, "working", "In a Claude Code session."),
            (5, "waiting", "2 questions for you"),
            (4, "closed", "Rejected"),
            (2, "waiting", "1 field is empty"),
            (1, "waiting", "Ready for Claude Code."),
        ]
    );
    assert_eq!(body["tasks"][2]["state"], "working");
    let first = app.get("/v0/ui/tasks/1").await;
    assert_eq!(
        first["repeats"],
        json!([{"number": 30, "id": "T-0009", "title": "again", "adds": ["step 2"], "combined": false}])
    );
}

#[tokio::test]
async fn detail_shows_the_task_and_no_chat() {
    let app = app();
    let conn = bot_db(&app.home.path);
    add_draft(
        &conn,
        1,
        "draft",
        json!({"title": "Clock", "what": "It is late."}),
    );
    let body = app.get("/v0/ui/tasks/1").await;
    assert_eq!(body["draft"]["what"], "It is late.");
    let list = app.get("/v0/ui/tasks").await;
    assert!(!format!("{body}{list}").contains("CHAT-SECRET"));

    let (status, _) = app.call("GET", "/v0/ui/tasks/99", true).await;
    assert_eq!(status, StatusCode::NOT_FOUND);
}

#[tokio::test]
async fn errands_have_their_result_but_no_words_of_the_chat() {
    let app = app();
    let conn = bot_db(&app.home.path);
    conn.execute(
        "INSERT INTO setting VALUES('alive', '9999999999'), ('held', '[{\"id\":\"errand:3\",\"task\":\"R-0003\"}]')",
        [],
    )
    .unwrap();
    for (kind, state, more) in [
        ("research", "done", json!({"title": "T", "findings": []})),
        (
            "notion",
            "waiting",
            json!({"title": "T", "calls": [{"state": "open", "input": {"page_id": "p"}}]}),
        ),
        ("research", "running", json!({})),
        ("notion", "failed", json!({"error": "E"})),
        ("notion", "replaced", json!({})),
        // A correction of errand 5 keeps its id, and the next errand gets the next number.
        ("notion", "failed", json!({"error": "E", "first": 5})),
        ("research", "running", json!({})),
    ] {
        let mut body = json!({"title": "CHAT-SECRET", "request": "CHAT-SECRET", "before": ["CHAT-SECRET"], "pictures": [1]});
        body.as_object_mut()
            .unwrap()
            .extend(more.as_object().unwrap().clone());
        conn.execute(
            "INSERT INTO errand(kind,state,body,changed) VALUES(?1,?2,?3,10)",
            (kind, state, body.to_string()),
        )
        .unwrap();
    }
    let data = app.get("/v0/ui/tasks").await;
    assert!(!data.to_string().contains("CHAT-SECRET"));
    let rows: Vec<_> = data["errands"]
        .as_array()
        .unwrap()
        .iter()
        .map(|row| {
            (
                row["id"].as_str().unwrap(),
                row["column"].as_str().unwrap(),
                row["note"].as_str().unwrap(),
            )
        })
        .collect();
    assert_eq!(
        rows,
        [
            ("R-0006", "working", "Waits for the bot."),
            ("N-0005", "waiting", "Did not finish."),
            ("N-0004", "waiting", "Did not finish."),
            ("R-0003", "waiting", "Waits for quota."),
            ("N-0002", "waiting", "1 change waits for your approval"),
            ("R-0001", "closed", "Research finished."),
        ]
    );
    assert_eq!(
        data["errands"][4]["body"]["calls"][0]["input"]["page_id"],
        "p"
    );
    // An older bot has no such table.
    conn.execute("DROP TABLE errand", []).unwrap();
    assert_eq!(app.get("/v0/ui/tasks").await["errands"], json!([]));
}

#[tokio::test]
async fn missing_data_of_the_bot_is_not_an_error() {
    let app = app();
    let empty = app.get("/v0/ui/tasks").await;
    assert_eq!(empty["available"], false);
    assert_eq!(empty["bot"]["state"], "not_set_up");
    assert!(!app.home.path.join("intake.db").exists());

    // One bad row must not hide the others.
    let conn = bot_db(&app.home.path);
    add_draft(&conn, 1, "draft", json!({"title": "Old"}));
    add_draft(&conn, 2, "draft", json!({"title": "Bad"}));
    conn.execute("UPDATE draft SET body = '{' WHERE id = 2", [])
        .unwrap();
    let body = app.get("/v0/ui/tasks").await;
    assert_eq!(body["tasks"].as_array().unwrap().len(), 2);
    assert_eq!(body["tasks"][1]["title"], "Old");
}

#[tokio::test]
async fn the_page_reads_only_and_the_data_needs_the_token() {
    let app = app();
    let conn = bot_db(&app.home.path);
    add_draft(&conn, 1, "draft", json!({"title": "A"}));
    let (status, page) = app.call("GET", "/ui", false).await;
    assert_eq!(status, StatusCode::OK);
    assert!(page.contains("<title>Matricis</title>") && !page.contains(&app.token));
    for path in ["/v0/ui/tasks", "/v0/ui/tasks/1", "/v0/ui/state"] {
        let (status, _) = app.call("GET", path, false).await;
        assert_eq!(status, StatusCode::UNAUTHORIZED);
        for method in ["POST", "PUT", "PATCH", "DELETE"] {
            let (status, _) = app.call(method, path, true).await;
            assert_eq!(status, StatusCode::METHOD_NOT_ALLOWED);
        }
    }
    let before = std::fs::read(app.home.path.join("intake.db")).unwrap();
    app.get("/v0/ui/tasks/1").await;
    assert_eq!(
        before,
        std::fs::read(app.home.path.join("intake.db")).unwrap()
    );

    // The bot can write while the page is open, and a locked file gives a clear error.
    conn.execute_batch("BEGIN EXCLUSIVE").unwrap();
    let (status, body) = app.call("GET", "/v0/ui/tasks", true).await;
    assert_eq!(status, StatusCode::SERVICE_UNAVAILABLE, "{body}");
    conn.execute_batch("COMMIT").unwrap();
    app.get("/v0/ui/tasks").await;
}

#[tokio::test]
async fn the_page_gets_the_questions_and_the_answers() {
    let app = app();
    let conn = bot_db(&app.home.path);
    let questions = json!([{"text": "A?", "blocking": true}, {"text": "B?", "blocking": false}]);
    add_draft(
        &conn,
        1,
        "draft",
        json!({"title": "A", "questions": questions}),
    );
    for (number, state, body) in [
        (
            1,
            "done",
            json!({"question": "Q1", "answer": "A1", "tasks": ["T-0001"], "message": 77}),
        ),
        (2, "work", json!({"question": "CHAT-SECRET"})),
        (
            3,
            "failed",
            json!({"question": "Q3", "error": "quota", "order": "k", "stats": []}),
        ),
    ] {
        conn.execute(
            "INSERT INTO talk(id,state,body,changed) VALUES(?1,?2,?3,30)",
            (number, state, body.to_string()),
        )
        .unwrap();
    }
    let data = app.get("/v0/ui/tasks").await;
    assert_eq!(data["tasks"][0]["note"], "2 questions for you");
    let talks = data["talks"].as_array().unwrap();
    assert_eq!(talks.len(), 2, "a message that was work is not a question");
    assert_eq!(
        (&talks[0]["answer"], &talks[1]["order"]),
        (&json!("A1"), &json!("k"))
    );
    assert!(!data.to_string().contains("CHAT-SECRET") && talks[0]["message"].is_null());

    // The bot of an older version has no table.
    conn.execute_batch("DROP TABLE talk").unwrap();
    assert_eq!(app.get("/v0/ui/tasks").await["talks"], json!([]));
}

#[tokio::test]
async fn a_task_keeps_its_id_after_an_answer() {
    let app = app();
    let conn = bot_db(&app.home.path);
    add_draft(&conn, 1, "replaced", json!({"title": "A"}));
    add_draft(&conn, 2, "draft", json!({"title": "B"}));
    add_draft(&conn, 3, "replaced", json!({"title": "A"}));
    add_draft(&conn, 4, "draft", json!({"title": "A"}));
    let same =
        |number: i64| json!({"title": "C", "same": {"number": number, "reason": "", "adds": []}});
    add_draft(&conn, 5, "duplicate", same(4));
    add_draft(&conn, 6, "draft", same(4));
    conn.execute_batch(
        "UPDATE draft SET replaces=1 WHERE id=3; UPDATE draft SET replaces=3 WHERE id=4",
    )
    .unwrap();
    let body = app.get("/v0/ui/tasks").await;
    let seen: Vec<(i64, &str)> = body["tasks"]
        .as_array()
        .unwrap()
        .iter()
        .map(|task| {
            (
                task["number"].as_i64().unwrap(),
                task["id"].as_str().unwrap(),
            )
        })
        .collect();
    assert_eq!(seen, [(6, "T-0004"), (4, "T-0001"), (2, "T-0002")]);
    let first = app.get("/v0/ui/tasks/4").await;
    assert_eq!(first["repeats"][0]["id"], "T-0003");
    assert_eq!(first["repeats"][0]["number"], 5);
    let possible = app.get("/v0/ui/tasks/6").await;
    assert_eq!(possible["draft"]["same"]["id"], "T-0001");
}

#[tokio::test]
async fn the_page_gets_the_open_questions_with_the_answers_that_wait() {
    let app = app();
    let conn = bot_db(&app.home.path);
    assert_eq!(app.get("/v0/ui/tasks").await["questions"], json!([]));
    let set = |name: &str, value: Value| {
        conn.execute(
            "INSERT OR REPLACE INTO setting VALUES(?1,?2)",
            (name, value.to_string()),
        )
        .unwrap();
    };
    let one =
        |n: i64, index: i64| json!({"n": n, "key": "d2", "index": index, "text": "Which page?"});
    set("listed", json!([one(1, 0), one(2, 1)]));
    set(
        "answers",
        json!({"d2": {"card": 5, "given": {"1": {"kind": "own", "text": "Home"}}}, "d9": {}}),
    );
    let found = &app.get("/v0/ui/tasks").await["questions"];
    assert_eq!(found[0]["given"], Value::Null);
    assert_eq!(found[1]["given"]["text"], "Home");
    // An answer that is on its way to the task is not open, but only while the bot runs.
    set("sent", json!([{"order": "a", "key": "d2", "index": 1}]));
    let sent = |body: &Value| [0, 1].map(|at| body["questions"][at]["sent"] == true);
    assert_eq!(sent(&app.get("/v0/ui/tasks").await), [false, false]);
    let now = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap()
        .as_secs();
    set("alive", json!(now));
    assert_eq!(sent(&app.get("/v0/ui/tasks").await), [false, true]);
}

#[tokio::test]
async fn the_state_of_the_bot_is_visible() {
    let app = app();
    let conn = bot_db(&app.home.path);
    let set = |name: &str, value: String| {
        conn.execute(
            "INSERT OR REPLACE INTO setting VALUES(?1,?2)",
            (name, value),
        )
        .unwrap();
    };
    let now = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap()
        .as_secs();
    add_draft(&conn, 1, "draft", json!({"title": "A", "repo": "web"}));
    std::fs::write(app.home.path.join("bot.json"), "{}").unwrap();
    set(
        "work",
        json!({"id": "T-0001", "step": "english", "since": now}).to_string(),
    );
    set("alive", (now - 300).to_string());
    set("error", "No token".to_owned());
    let stopped = app.get("/v0/ui/tasks").await;
    assert_eq!(stopped["bot"]["state"], "stopped");
    assert_eq!(stopped["bot"]["error"], "No token");
    assert_eq!(stopped["tasks"][0]["column"], "waiting");

    set("alive", format!("{now}.25"));
    let running = app.get("/v0/ui/tasks").await;
    assert_eq!(running["bot"]["state"], "running");
    assert_eq!(running["tasks"][0]["column"], "working");
    assert_eq!(running["tasks"][0]["repo"], "web");
    assert_eq!(app.get("/v0/ui/tasks/1").await["step"], "english");
    assert_eq!(
        running["bot"]["telegram"], true,
        "an older bot has no value"
    );

    set("telegram", "off".to_owned());
    set(
        "replies",
        json!([{"id": "a", "result": "done"}]).to_string(),
    );
    set("repos", json!(["web", "server"]).to_string());
    set("inbox", "3".to_owned());
    set(
        "held",
        json!([{"id": "open:1", "task": "T-0001", "until": 9.0, "step": "english"}]).to_string(),
    );
    set(
        "repo_info",
        json!([{"name": "web", "found": true}]).to_string(),
    );
    let bot = &app.get("/v0/ui/tasks").await["bot"];
    assert_eq!(bot["repos"][1], "server");
    assert_eq!(bot["inbox"], 3);
    let task = &app.get("/v0/ui/tasks").await["tasks"][0];
    assert_eq!(task["held"]["id"], "open:1");
    assert_eq!(bot["repo_info"][0]["found"], true);
    assert_eq!(bot["telegram"], false);
    assert_eq!(bot["replies"][0]["result"], "done");
}

#[tokio::test]
async fn the_page_state_has_the_recording_and_the_conflicts() {
    let app = app();
    let state = app.get("/v0/ui/state").await;
    assert_eq!(state["sessions"], 0);
    assert_eq!(state["overlaps"], json!([]));
    assert!(state["recording"]["missing"].is_boolean());
}

#[test]
fn config_can_name_the_folder_of_the_bot() {
    use matricisd::config::parse_intake_dir;
    let path = |text| parse_intake_dir(text).map(|p| p.to_string_lossy().into_owned());
    assert_eq!(
        path("port = 1\n intake_dir = 'D:\\a b\\intake' # note"),
        Some("D:\\a b\\intake".into())
    );
    assert_eq!(path("intake_dir = \"\"\nport = 1"), None);
}

/// Send one hook event of the session `u` to the daemon.
async fn hook(app: &App, name: &str, more: Value) {
    post(app, "/v0/hook", name, more).await;
}

async fn post(app: &App, path: &str, name: &str, more: Value) -> Value {
    let mut payload =
        json!({"session_id": "u", "cwd": env!("CARGO_MANIFEST_DIR"), "hook_event_name": name});
    for (key, value) in more.as_object().unwrap() {
        payload[key] = value.clone();
    }
    let request = Request::builder()
        .method("POST")
        .uri(path)
        .header("host", "127.0.0.1:47700")
        .header("authorization", format!("Bearer {}", app.token))
        .header("content-type", "application/json")
        .body(Body::from(
            json!({"tool": "claude_code", "payload": payload}).to_string(),
        ))
        .unwrap();
    let response = app.router.clone().oneshot(request).await.unwrap();
    assert_eq!(response.status(), StatusCode::OK);
    let bytes = response.into_body().collect().await.unwrap().to_bytes();
    serde_json::from_slice(&bytes).unwrap()
}

#[tokio::test]
async fn a_task_shows_what_its_session_does() {
    let mut app = app();
    let conn = bot_db(&app.home.path);
    add_draft(
        &conn,
        1,
        "working",
        json!({"title": "Clock", "session": "u"}),
    );
    let question = json!({"tool_name": "AskUserQuestion", "tool_input": {"questions": [{"question": "SECRET colour?"}]}});
    let limit = "SECRET limit, resets 6:08am";
    let agents = json!({"background_tasks": [{"type": "subagent", "status": "running"}]});
    let steps = [
        ("Stop", agents, "working", "works", None),
        (
            "SessionStart",
            json!({"source": "startup"}),
            "waiting",
            "waits",
            None,
        ),
        (
            "UserPromptSubmit",
            json!({"prompt": "SECRET"}),
            "working",
            "works",
            None,
        ),
        (
            "SessionStart",
            json!({"source": "compact"}),
            "working",
            "works",
            None,
        ),
        (
            "PreToolUse",
            question,
            "waiting",
            "asks",
            Some("SECRET colour?"),
        ),
        (
            "Notification",
            json!({"notification_type": "permission_prompt", "message": "SECRET"}),
            "waiting",
            "asks",
            Some("SECRET colour?"),
        ),
        (
            "PostToolUse",
            json!({"tool_name": "AskUserQuestion"}),
            "working",
            "works",
            None,
        ),
        (
            "StopFailure",
            json!({"error": "rate_limit", "last_assistant_message": limit}),
            "waiting",
            "limit",
            Some(limit),
        ),
        (
            "StopFailure",
            json!({"error": "server_error"}),
            "waiting",
            "failed",
            None,
        ),
        ("Interrupt", json!({}), "waiting", "waits", None),
        (
            "Stop",
            json!({"last_assistant_message": "SECRET done. Push?"}),
            "waiting",
            "waits",
            Some("SECRET done. Push?"),
        ),
        (
            "Notification",
            json!({"notification_type": "idle_prompt"}),
            "waiting",
            "waits",
            Some("SECRET done. Push?"),
        ),
    ];
    for (name, more, column, state, text) in steps {
        hook(&app, name, more).await;
        let task = &app.get("/v0/ui/tasks").await["tasks"][0];
        assert_eq!(task["column"], column, "{name}: {task}");
        assert_eq!(task["session"]["state"], state, "{name}: {task}");
        assert_eq!(task["session"]["text"], json!(text), "{name}");
        assert!(task["session"]["at"].as_i64().unwrap() > 1_700_000_000);
    }

    // A new start of the daemon keeps the state. The words were in memory only, and never in the log.
    app.router = matricisd::api::app({
        let state = matricisd::init_state(&app.home.path).unwrap();
        state.set_intake_dir(app.home.path.clone());
        state
    });
    let task = app.get("/v0/ui/tasks/1").await;
    assert_eq!(task["note"], "Claude Code waits for your answer.");
    assert_eq!(task["session"]["text"], Value::Null);
    hook(&app, "SessionEnd", json!({"reason": "other"})).await;
    let task = app.get("/v0/ui/tasks/1").await;
    assert_eq!(task["session"]["state"], "closed");
    for file in std::fs::read_dir(&app.home.path).unwrap().flatten() {
        let bytes = std::fs::read(file.path()).unwrap_or_default();
        assert!(
            !String::from_utf8_lossy(&bytes).contains("SECRET "),
            "{file:?}"
        );
    }
}

#[tokio::test]
async fn a_task_shows_its_stage_and_the_plan() {
    let mut app = app();
    let conn = bot_db(&app.home.path);
    add_draft(
        &conn,
        1,
        "working",
        json!({"title": "Clock", "session": "u", "size": "large"}),
    );
    let plan = "SECRET plan";
    let steps = [
        ("UserPromptSubmit", json!({}), "works", "plan", None),
        (
            "PreToolUse",
            json!({"tool_name": "ExitPlanMode", "tool_input": {"plan": plan}}),
            "plan",
            "plan",
            Some(plan),
        ),
        (
            "Notification",
            json!({"notification_type": "permission_prompt"}),
            "plan",
            "plan",
            Some(plan),
        ),
        (
            "PostToolUse",
            json!({"tool_name": "ExitPlanMode"}),
            "works",
            "code",
            Some(plan),
        ),
        (
            "PreToolUse",
            json!({"tool_name": "Agent", "tool_input": {"subagent_type": "plan-review"}}),
            "works",
            "code",
            Some(plan),
        ),
        ("Stop", json!({}), "waits", "code", Some(plan)),
    ];
    for (name, more, state, stage, plan) in steps {
        hook(&app, name, more).await;
        let task = app.get("/v0/ui/tasks/1").await;
        let session = &task["session"];
        assert_eq!(
            (&session["state"], &session["stage"], &session["plan"]),
            (&json!(state), &json!(stage), &json!(plan)),
            "{name}"
        );
        assert_eq!(task["size"], "large");
        assert_eq!(task["can_check"], state == "waits");
        assert_eq!(
            task["note"] == "The plan waits for your approval.",
            state == "plan"
        );
    }
    // The author waits while a separate session checks its work. A fault in the author still needs the owner.
    let set = |state: &str| {
        conn.execute(
            "UPDATE draft SET body = json_set(body, '$.verify', json_object('state', ?1))",
            [state],
        )
        .unwrap()
    };
    set("runs");
    let task = app.get("/v0/ui/tasks/1").await;
    assert_eq!(task["can_check"], false);
    assert_eq!(
        (&task["column"], &task["note"], &task["verify"]),
        (
            &json!("working"),
            &json!("A separate session checks the work."),
            &json!({"state": "runs"})
        )
    );
    hook(&app, "StopFailure", json!({"error": "unknown"})).await;
    assert_eq!(app.get("/v0/ui/tasks/1").await["column"], "waiting");
    hook(&app, "Stop", json!({})).await;
    set("passed");
    assert_eq!(app.get("/v0/ui/tasks/1").await["column"], "waiting");

    // The record of the session says what a person must do. Git says if there is something to push.
    let action = json!({"who": "Owner", "what": "Add credits at the provider", "seen": ""});
    let long = json!({"who": "", "what": "é".repeat(500)});
    for (verify, note) in [
        (
            json!({"state": "passed", "commits": 0, "waits": [action]}),
            "Next: Owner: Add credits at the provider".to_owned(),
        ),
        (
            json!({"state": "passed", "commits": 2, "waits": [action]}),
            "Ready to push.".into(),
        ),
        (
            json!({"state": "passed", "commits": 1, "items": [{"result": "met"}, {"result": "cannot tell"}, {"result": "cannot tell"}]}),
            "Ready to push, but 2 of 3 points are not confirmed.".into(),
        ),
        (
            json!({"state": "error", "commits": 1}),
            "Ready to push, but not checked.".into(),
        ),
        (
            json!({"state": "failed", "commits": 0, "waits": [action]}),
            "The independent check found faults.".into(),
        ),
        (
            json!({"state": "passed", "commits": 0, "waits": [long]}),
            format!("Next: {}...", "é".repeat(160)),
        ),
        (
            json!({"state": "passed", "commits": 0, "waits": []}),
            "Nothing is open. Look at the result, then select Done.".into(),
        ),
        (
            json!({"state": "passed", "commits": 0, "waits": "wrong"}),
            "Claude Code waits for your answer.".into(),
        ),
    ] {
        conn.execute(
            "UPDATE draft SET body = json_set(body, '$.verify', json(?1))",
            [verify.to_string()],
        )
        .unwrap();
        let task = app.get("/v0/ui/tasks/1").await;
        assert_eq!(
            (&task["column"], &task["note"]),
            (&json!("waiting"), &json!(note))
        );
    }

    // After a new start, the event log says that the owner approved the plan. A new event keeps this stage.
    let state = matricisd::init_state(&app.home.path).unwrap();
    state.set_intake_dir(app.home.path.clone());
    app.router = matricisd::api::app(state);
    conn.execute("UPDATE draft SET body = json_remove(body, '$.verify')", [])
        .unwrap();
    let task = app.get("/v0/ui/tasks/1").await;
    assert_eq!(task["session"]["ask"], Value::Null);
    assert_eq!(task["can_check"], true);
    assert_eq!(task["column"], "waiting");
    hook(&app, "UserPromptSubmit", json!({})).await;
    let task = app.get("/v0/ui/tasks/1").await;
    assert_eq!(task["session"]["stage"], "code");
    assert_eq!(task["session"]["plan"], Value::Null);
}

#[tokio::test]
async fn a_session_without_a_sign_does_not_show_as_work() {
    let mut app = app();
    let conn = bot_db(&app.home.path);
    for (number, session) in [(1, "u"), (2, "no-hooks")] {
        add_draft(
            &conn,
            number,
            "working",
            json!({"title": "Clock", "session": session}),
        );
    }
    conn.execute("UPDATE draft SET changed = unixepoch() WHERE id = 2", [])
        .unwrap();
    hook(&app, "UserPromptSubmit", json!({})).await;
    for number in [1, 2] {
        let task = app.get(&format!("/v0/ui/tasks/{number}")).await;
        assert_eq!(task["column"], "working", "{task}");
    }
    // Only the time changes. Task 1 has an old event, and task 2 has no event.
    let old = chrono::Utc::now() - chrono::Duration::minutes(12);
    let log = Connection::open(app.home.path.join("matricis.db")).unwrap();
    log.execute("UPDATE event SET at = ?1", [old.to_rfc3339()])
        .unwrap();
    conn.execute(
        "UPDATE draft SET changed = unixepoch() - 10800 WHERE id = 2",
        [],
    )
    .unwrap();
    let state = matricisd::init_state(&app.home.path).unwrap();
    state.set_intake_dir(app.home.path.clone());
    app.router = matricisd::api::app(state);
    for (number, time) in [(1, "12 minutes"), (2, "3 hours")] {
        let task = app.get(&format!("/v0/ui/tasks/{number}")).await;
        assert_eq!(task["column"], "waiting", "{task}");
        assert_eq!(
            task["note"],
            format!(
                "No sign from Claude Code for {time}. If it does not continue, select Open again."
            )
        );
    }
    // A new event makes the task normal again.
    hook(
        &app,
        "PostToolUse",
        json!({"tool_name": "Read", "tool_input": {}}),
    )
    .await;
    assert_eq!(app.get("/v0/ui/tasks/1").await["column"], "working");
}

/// "Open again" stops the session without an event, so its last report is still on the page for some seconds.
#[tokio::test]
async fn an_answer_to_the_report_before_a_new_start_goes_to_the_new_start() {
    use hmac::{Hmac, KeyInit, Mac};
    let app = app();
    app.state.set_order_key("key\n");
    let conn = bot_db(&app.home.path);
    let draft = json!({"title": "Clock", "session": "u"});
    add_draft(&conn, 1, "working", draft);
    let report = |event: &'static str, id: &str| {
        post(
            &app,
            "/v0/ask",
            event,
            json!({"matricis_id": id, "last_assistant_message": "Ready."}),
        )
    };
    hook(
        &app,
        "PostToolUse",
        json!({"tool_name": "Read", "tool_input": {}}),
    )
    .await;
    assert_eq!(report("Stop", "r1").await["action"], "wait");
    let order = r#"{"do": "say", "text": "Push it"}"#;
    let mut mac = Hmac::<sha2::Sha256>::new_from_slice(b"key").unwrap();
    mac.update(format!("r1\n{order}").as_bytes());
    let mac: String = mac
        .finalize()
        .into_bytes()
        .iter()
        .map(|byte| format!("{byte:02x}"))
        .collect();
    let orders = json!([{"id": "r1", "order": order, "mac": mac}]).to_string();
    conn.execute(
        "INSERT INTO setting(name, value) VALUES('session_orders', ?1)",
        [orders],
    )
    .unwrap();
    assert_eq!(report("SessionStart", "r2").await["action"], "wake");
    let task = app.get("/v0/ui/tasks/1").await;
    assert_eq!(task["session"]["message"]["text"], "Push it");
    let get = json!({"tool_name": "AskUserQuestion", "matricis_id": "q",
        "tool_input": {"questions": [{"question": "Which message waits for me in Matricis?"}]}});
    let reply = post(&app, "/v0/ask", "PermissionRequest", get).await;
    assert_eq!(
        reply["answers"]["Which message waits for me in Matricis?"],
        "Push it"
    );
    // The order is used, so the next report does not get it again.
    assert_eq!(report("Stop", "r3").await["action"], "wait");
    assert_eq!(report("Stop", "r4").await["action"], "wait");
}

#[tokio::test]
async fn the_owner_answers_the_session_in_the_app() {
    let app = app();
    let conn = bot_db(&app.home.path);
    add_draft(
        &conn,
        1,
        "working",
        json!({"title": "Clock", "session": "u"}),
    );
    let question = |id: &str| json!({"tool_name": "AskUserQuestion", "matricis_id": id, "tool_input": {"questions": [{"question": "SECRET zone?"}]}});
    let none = json!({"action": "none"});
    let ask = |more: Value| post(&app, "/v0/ask", "PermissionRequest", more);

    hook(&app, "PreToolUse", question("t1")).await;
    assert_eq!(ask(question("t1")).await["action"], "wait");
    let task = app.get("/v0/ui/tasks/1").await;
    assert_eq!(task["session"]["ask"]["id"], "t1");
    assert_eq!(task["note"], "Claude Code asks a question.");
    let asks = app.get("/v0/ui/asks").await;
    assert_eq!(asks["asks"][0]["id"], "T-0001");
    assert_eq!(asks["asks"][0]["session"]["ask"]["kind"], "question");

    // The entry for t2 has the signature of a different one.
    let orders = r#"[{"id": "t0", "order": "{\"do\":\"reply\",\"answers\":{\"0\":\"UTC\"}}", "mac": "fba0c9486aadf94327103a22da66c04ff537fd627ede39a6f4220ece3913852d"}, {"id": "t1", "order": "{\"do\":\"reply\",\"answers\":{\"0\":\"UTC\"}}", "mac": "ed868e1efca8559e52b94972bbd3aed228d0b13d4e9179c189834288fccf13dd"}, {"id": "t2", "order": "{\"do\":\"reply\",\"answers\":{\"0\":\"UTC\"}}", "mac": "ed868e1efca8559e52b94972bbd3aed228d0b13d4e9179c189834288fccf13dd"}]"#;
    conn.execute(
        "INSERT INTO setting(name, value) VALUES('session_orders', ?1)",
        [orders],
    )
    .unwrap();
    assert_eq!(ask(question("t1")).await["action"], "wait", "no key");
    app.state.set_order_key("key\n");
    let answer = json!({"action": "answer", "answers": {"SECRET zone?": "UTC"}});
    assert_eq!(ask(question("t1")).await, answer);
    let task = app.get("/v0/ui/tasks/1").await;
    assert_eq!(task["session"]["ask"], Value::Null);
    assert_eq!(ask(question("t2")).await["action"], "wait");

    // The owner answers in Claude Code.
    hook(&app, "PostToolUse", question("t2")).await;
    assert_eq!(ask(question("t2")).await, none);

    let plan = json!({"tool_name": "ExitPlanMode", "matricis_id": "p", "tool_input": {"plan": "SECRET plan"}});
    ask(plan).await;
    let task = app.get("/v0/ui/tasks/1").await;
    assert_eq!(task["note"], "The plan waits for your approval.");
    conn.execute("UPDATE draft SET state = 'done'", []).unwrap();
    assert_eq!(app.get("/v0/ui/asks").await["asks"], json!([]));
    let log = std::fs::read(app.home.path.join("matricis.db")).unwrap();
    assert!(!String::from_utf8_lossy(&log).contains("SECRET "));
}

/// A turn of a task conversation has its session in `live`, and only while the turn runs (D-062).
#[tokio::test]
async fn the_owner_gets_the_permission_of_a_conversation() {
    let app = app();
    let conn = bot_db(&app.home.path);
    let live = json!({"provider": "claude", "stage": "code", "busy": true, "session": "u"});
    add_draft(&conn, 1, "working", json!({"title": "Clock", "live": live}));
    let push = json!({"tool_name": "Bash", "matricis_id": "p", "tool_input": {"command": "git push origin main"}});
    hook(&app, "PreToolUse", push.clone()).await;
    let task = app.get("/v0/ui/tasks/1").await;
    assert_eq!(task["note"], "Claude is working.");
    let reply = post(&app, "/v0/ask", "PermissionRequest", push.clone()).await;
    assert_eq!(reply["action"], "wait");
    let task = app.get("/v0/ui/tasks/1").await;
    assert_eq!(task["column"], "waiting");
    assert_eq!(task["note"], "Claude asks for your permission.");
    assert_eq!(task["session"]["ask"]["text"], "git push origin main");
    let asks = app.get("/v0/ui/asks").await;
    assert_eq!(asks["asks"][0]["session"]["ask"]["kind"], "permission");

    // The owner allows it with a signed order.
    use hmac::{Hmac, KeyInit, Mac};
    app.state.set_order_key("key\n");
    let order = r#"{"do": "allow"}"#;
    let mut mac = Hmac::<sha2::Sha256>::new_from_slice(b"key").unwrap();
    mac.update(format!("p\n{order}").as_bytes());
    let bytes = mac.finalize().into_bytes();
    let mac: String = bytes.iter().map(|byte| format!("{byte:02x}")).collect();
    let orders = json!([{"id": "p", "order": order, "mac": mac}]).to_string();
    conn.execute(
        "INSERT INTO setting(name, value) VALUES('session_orders', ?1)",
        [orders],
    )
    .unwrap();
    let reply = post(&app, "/v0/ask", "PermissionRequest", push).await;
    assert_eq!(reply["action"], "allow");

    // After the turn, the task has no session.
    conn.execute(
        "UPDATE draft SET body = json_set(body, '$.live.session', '', '$.live.busy', json('false'))",
        [],
    )
    .unwrap();
    assert_eq!(app.get("/v0/ui/tasks/1").await["session"], Value::Null);
}

/// The orchestrator selects the steps, so the page has no order for a check (D-065).
#[tokio::test]
async fn a_task_with_an_orchestrator_says_who_works_and_what_it_waits_for() {
    let app = app();
    let conn = bot_db(&app.home.path);
    let live = json!({"provider": "codex", "stage": "code", "busy": true, "busy_kind": "lead",
                      "turn": 3, "lead": {"thread": "t"}, "waits": ""});
    add_draft(&conn, 1, "working", json!({"title": "Clock", "live": live}));
    let set = |path: &str, value: Value| {
        conn.execute(
            "UPDATE draft SET body = json_set(body, ?1, json(?2))",
            rusqlite::params![path, value.to_string()],
        )
        .unwrap()
    };
    let note = async || {
        let task = app.get("/v0/ui/tasks/1").await;
        assert_eq!(task["can_check"], false);
        (task["column"].clone(), task["note"].clone())
    };
    assert_eq!(
        note().await,
        (json!("working"), json!("The orchestrator is working."))
    );
    set("$.live.busy_kind", json!("work"));
    assert_eq!(note().await, (json!("working"), json!("Codex is working.")));
    set("$.live.busy", json!(false));
    assert_eq!(note().await.1, "Read the reply of the orchestrator.");
    set("$.live.plan", json!(3));
    assert_eq!(note().await.1, "Review the plan.");
    set("$.live.waits", json!("Say if I must release it."));
    assert_eq!(
        note().await,
        (json!("waiting"), json!("Say if I must release it."))
    );
}

#[tokio::test]
async fn the_window_of_a_closed_task_closes_when_the_session_waits() {
    let app = app();
    let conn = bot_db(&app.home.path);
    add_draft(
        &conn,
        1,
        "working",
        json!({"title": "Clock", "session": "u"}),
    );
    let report = |id: &'static str| post(&app, "/v0/ask", "Stop", json!({"matricis_id": id}));
    let set = |state: &str, seconds: i64| {
        conn.execute(
            "UPDATE draft SET state = ?1, changed = unixepoch() + ?2",
            rusqlite::params![state, seconds],
        )
        .unwrap();
    };
    hook(&app, "UserPromptSubmit", json!({})).await;
    assert_eq!(report("r1").await["action"], "wait");
    // The owner wrote in the window after the task was closed, so the owner still uses it.
    set("done", -60);
    assert_eq!(report("r1").await["action"], "wait");
    for state in ["done", "rejected"] {
        set(state, 60);
        assert_eq!(report("r1").await["action"], "close");
    }
    set("working", 0);
    assert_eq!(report("r2").await["action"], "wait", "opened again");
    // Matricis did not open this session.
    set("done", 60);
    conn.execute(
        "UPDATE draft SET body = json_set(body, '$.session', 'x')",
        [],
    )
    .unwrap();
    assert_eq!(report("r3").await["action"], "wait");
}
