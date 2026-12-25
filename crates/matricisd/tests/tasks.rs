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

fn add_plan(conn: &Connection, draft: i64, state: &str, body: Value) {
    conn.execute(
        "INSERT INTO plan(draft,state,body,changed) VALUES(?1,?2,?3,20)",
        (draft, state, body.to_string()),
    )
    .unwrap();
}

fn plan(questions: Value) -> Value {
    json!({"plan": {"title": "P", "questions": questions}, "stats": [{"step": "plan", "cost_usd": 0.5}]})
}

struct App {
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
        router: matricisd::api::app(state),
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
async fn each_state_goes_to_its_column() {
    let app = app();
    let conn = bot_db(&app.home.path);
    let draft = |title: &str| json!({"title": title, "type": "bug", "missing": []});
    add_draft(&conn, 1, "draft", draft("no plan"));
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
    let mut failed = plan(json!([]));
    failed["result"] = json!({"passed": false, "stats": [{"cost_usd": 0.25}]});
    for (number, state, body) in [
        (5, "waiting", plan(json!([]))),
        (6, "waiting", plan(ask)),
        (7, "waiting", failed),
        (8, "running", plan(json!([]))),
        (9, "built", plan(json!([]))),
        (10, "pushed", plan(json!([]))),
        (11, "rejected", plan(json!([]))),
    ] {
        add_draft(&conn, number, "approved", draft("has a plan"));
        add_plan(&conn, number, state, body);
    }
    add_draft(&conn, 12, "approved", draft("task file only"));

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
    let columns: Vec<_> = seen.iter().map(|task| (task.0, task.1)).collect();
    assert_eq!(
        columns,
        [
            (12, "closed"),
            (11, "closed"),
            (10, "closed"),
            (9, "ready"),
            (8, "working"),
            (7, "waiting"),
            (6, "waiting"),
            (5, "waiting"),
            (4, "closed"),
            (2, "waiting"),
            (1, "waiting"),
        ]
    );
    let note = |number: i64| seen.iter().find(|task| task.0 == number).unwrap().2;
    assert_eq!(note(2), "1 field is empty");
    assert_eq!(note(5), "The plan waits for your approval.");
    assert_eq!(note(6), "1 question stops the plan");
    assert_eq!(note(7), "The last build did not pass.");
    // The page draws the stage of each task from these two values.
    let stage = |index: usize| {
        let task = &body["tasks"][index];
        (task["plan_state"].clone(), task["built"].clone())
    };
    assert_eq!(stage(5), (json!("waiting"), json!(true)));
    assert_eq!(stage(7), (json!("waiting"), json!(false)));
    assert_eq!(stage(10), (Value::Null, json!(false)));
    let cost = &body["tasks"][5]["cost_usd"];
    assert_eq!(cost, 0.75);
    let first = app.get("/v0/ui/tasks/1").await;
    assert_eq!(
        first["repeats"],
        json!([{"number": 30, "id": "T-0013", "adds": ["step 2"]}])
    );
}

#[tokio::test]
async fn detail_shows_the_newest_plan_and_no_chat() {
    let app = app();
    let conn = bot_db(&app.home.path);
    add_draft(
        &conn,
        1,
        "approved",
        json!({"title": "Clock", "what": "It is late."}),
    );
    add_plan(&conn, 1, "replaced", plan(json!([])));
    let mut second = plan(json!([]));
    second["branch"] = json!("fix/t-0001-clock");
    add_plan(&conn, 1, "waiting", second);

    let body = app.get("/v0/ui/tasks/1").await;
    assert_eq!(body["plan"]["branch"], "fix/t-0001-clock");
    assert_eq!(body["draft"]["what"], "It is late.");
    assert_eq!(body["versions"].as_array().unwrap().len(), 2);
    assert_eq!(body["cost_usd"], 0.5);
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

    // The first version of the bot had no plan table. One bad row must not hide the others.
    let conn = bot_db(&app.home.path);
    conn.execute_batch("DROP TABLE plan").unwrap();
    add_draft(&conn, 1, "draft", json!({"title": "Old"}));
    add_draft(&conn, 2, "draft", json!({"title": "Bad"}));
    conn.execute("UPDATE draft SET body = '{' WHERE id = 2", [])
        .unwrap();
    let body = app.get("/v0/ui/tasks").await;
    assert_eq!(body["tasks"].as_array().unwrap().len(), 2);
    assert_eq!(body["tasks"][1]["title"], "Old");
    assert_eq!(app.get("/v0/ui/tasks/1").await["plan"], Value::Null);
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
        json!({"id": "T-0001", "step": "research", "since": now}).to_string(),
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
    assert_eq!(app.get("/v0/ui/tasks/1").await["step"], "research");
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
        json!([{"id": "plan:1", "task": "T-0001", "until": 9.0, "step": "plan"}]).to_string(),
    );
    set(
        "repo_info",
        json!([{"name": "web", "found": true}]).to_string(),
    );
    let bot = &app.get("/v0/ui/tasks").await["bot"];
    assert_eq!(bot["repos"][1], "server");
    assert_eq!(bot["inbox"], 3);
    let task = &app.get("/v0/ui/tasks").await["tasks"][0];
    assert_eq!(task["held"]["id"], "plan:1");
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
