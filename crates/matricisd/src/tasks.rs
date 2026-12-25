//! Read-only view of the tasks and the state of the intake bot (`proto/intake`), for the page `/ui`.
//!
//! Rules:
//! - The bot is the only writer of `intake.db`. This module opens the file with read-only access.
//! - The text of a task goes only to the page. It never goes to `matricis.db` or to a log.
//! - The chat messages, the quotes and the pictures stay in `intake.db`. The page does not get them.
//!   For this reason, the page does not get the fields `request` and `before` of an errand.
//! - The bot can be older than this program. A missing file, a missing `plan` table or a missing `errand` table is
//!   not an error.

use rusqlite::{Connection, OpenFlags, OptionalExtension};
use serde_json::{json, Value};
use std::path::Path;
use std::time::{Duration, SystemTime, UNIX_EPOCH};

/// The page shows the newest tasks only.
const MAX_TASKS: usize = 200;
const MAX_ERRANDS: usize = 50;
const MAX_TALKS: usize = 30;
/// Time that a read waits for the bot, in milliseconds.
const BUSY_MS: u64 = 500;
/// The bot writes the time each 15 s. After this time without a new value, the bot does not run.
const ALIVE_S: f64 = 60.0;

struct Draft {
    number: i64,
    state: String,
    body: Value,
    changed: f64,
}

struct Plan {
    number: i64,
    state: String,
    body: Value,
    changed: f64,
}

fn text_error(error: rusqlite::Error) -> String {
    format!("Cannot read intake.db: {error}")
}

/// Open the database of the bot. Return `None` if the bot has no data yet.
fn open(folder: &Path) -> Result<Option<Connection>, String> {
    let path = folder.join("intake.db");
    if !path.is_file() {
        return Ok(None);
    }
    let conn = Connection::open_with_flags(
        &path,
        OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_NO_MUTEX,
    )
    .map_err(text_error)?;
    conn.busy_timeout(Duration::from_millis(BUSY_MS))
        .map_err(text_error)?;
    Ok(has_table(&conn, "draft")?.then_some(conn))
}

fn has_table(conn: &Connection, name: &str) -> Result<bool, String> {
    conn.query_row(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?1",
        [name],
        |_| Ok(()),
    )
    .optional()
    .map(|row| row.is_some())
    .map_err(text_error)
}

/// A body that is not JSON gives an empty value. One bad row must not hide all other tasks.
fn parse(text: String) -> Value {
    serde_json::from_str(&text).unwrap_or(Value::Null)
}

fn drafts(conn: &Connection, number: Option<i64>) -> Result<Vec<Draft>, String> {
    let mut stmt = conn
        .prepare(
            "SELECT id, state, body, changed FROM draft \
             WHERE state NOT IN ('replaced', 'duplicate') AND (?1 IS NULL OR id = ?1) ORDER BY id DESC LIMIT ?2",
        )
        .map_err(text_error)?;
    let rows = stmt
        .query_map((number, MAX_TASKS as i64), |row| {
            Ok(Draft {
                number: row.get(0)?,
                state: row.get(1)?,
                body: parse(row.get(2)?),
                changed: row.get(3)?,
            })
        })
        .map_err(text_error)?;
    rows.collect::<Result<_, _>>().map_err(text_error)
}

/// Return all plans of a draft, oldest first.
fn plans(conn: &Connection, draft: i64) -> Result<Vec<Plan>, String> {
    let mut stmt = conn
        .prepare_cached("SELECT id, state, body, changed FROM plan WHERE draft = ?1 ORDER BY id")
        .map_err(text_error)?;
    let rows = stmt
        .query_map([draft], |row| {
            Ok(Plan {
                number: row.get(0)?,
                state: row.get(1)?,
                body: parse(row.get(2)?),
                changed: row.get(3)?,
            })
        })
        .map_err(text_error)?;
    rows.collect::<Result<_, _>>().map_err(text_error)
}

/// Return the id of a task. Each answer of the owner makes a new version of a draft. All versions have the id of the first
/// one, and a new version uses no number. The bot has the same rule (`Store.task_id`).
fn task_id(conn: &Connection, number: i64) -> Result<String, String> {
    conn.prepare_cached(
        "WITH RECURSIVE old(id, before) AS (SELECT id, replaces FROM draft WHERE id = ?1 UNION \
         SELECT draft.id, draft.replaces FROM draft JOIN old ON draft.id = old.before) \
         SELECT count(*) FROM draft WHERE replaces IS NULL AND id <= (SELECT coalesce(min(id), ?1) FROM old)",
    )
    .and_then(|mut stmt| stmt.query_row([number], |row| row.get::<_, i64>(0)))
    .map(|place| format!("T-{place:04}"))
    .map_err(text_error)
}

/// Return the later requests that the bot joined to a task: the number, the id and the new facts.
fn repeats(conn: &Connection, draft: i64) -> Result<Vec<Value>, String> {
    let mut stmt = conn
        .prepare("SELECT id, body FROM draft WHERE state = 'duplicate' ORDER BY id")
        .map_err(text_error)?;
    let rows = stmt
        .query_map([], |row| Ok((row.get::<_, i64>(0)?, parse(row.get(1)?))))
        .map_err(text_error)?;
    let mut found = Vec::new();
    for row in rows {
        let (number, body) = row.map_err(text_error)?;
        if body["same"]["number"].as_i64() == Some(draft) {
            found.push(json!({"number": number, "id": task_id(conn, number)?, "adds": body["same"]["adds"]}));
        }
    }
    Ok(found)
}

/// Fields of an errand that hold words of the chat, or that the page does not use.
const PRIVATE_ERRAND: [&str; 3] = ["request", "before", "pictures"];

/// Return the errands (web research and changes in Notion), newest first. The list has all details of each one.
fn errands(conn: &Connection, bot: &Value) -> Result<Vec<Value>, String> {
    let mut stmt = conn
        .prepare(
            // A correction has the number of the first version in `first`, and keeps the id of that version.
            "SELECT id, kind, state, body, changed, (SELECT count(*) FROM errand AS old \
             WHERE json_extract(iif(json_valid(old.body), old.body, '{}'), '$.first') IS NULL \
             AND old.id <= coalesce(json_extract(iif(json_valid(errand.body), errand.body, '{}'), '$.first'), errand.id)) \
             FROM errand WHERE state <> 'replaced' ORDER BY id DESC LIMIT ?1",
        )
        .map_err(text_error)?;
    let rows = stmt
        .query_map([MAX_ERRANDS as i64], |row| {
            Ok((
                row.get::<_, i64>(0)?,
                row.get::<_, String>(1)?,
                row.get::<_, String>(2)?,
                parse(row.get(3)?),
                row.get::<_, f64>(4)?,
                row.get::<_, i64>(5)?,
            ))
        })
        .map_err(text_error)?;
    let mut found = Vec::new();
    for row in rows {
        let (number, kind, state, mut body, changed, place) = row.map_err(text_error)?;
        let letter = if kind == "notion" { "N" } else { "R" };
        let id = format!("{letter}-{place:04}");
        let held = items(&bot["held"])
            .iter()
            .find(|entry| entry["task"] == json!(id));
        let step = bot["work"]["step"]
            .as_str()
            .filter(|_| bot["work"]["id"] == json!(id));
        let (column, note) = match step {
            Some(step) => ("working", step_text(step).to_owned()),
            None => errand_place(&kind, &state, &body, held.is_some()),
        };
        let has_result = body["findings"].is_array() || body["calls"].is_array();
        if let Some(fields) = body.as_object_mut() {
            if !has_result {
                fields.remove("title");
            }
            PRIVATE_ERRAND.iter().for_each(|name| {
                fields.remove(*name);
            });
        }
        found.push(json!({
            "number": number,
            "id": id,
            "kind": kind,
            "state": state,
            "step": step,
            "column": column,
            "held": held,
            "note": note,
            // Without a result, the title is the first line of the chat.
            "title": body["title"].as_str().filter(|_| has_result).unwrap_or(if kind == "notion" {
                "Change in Notion"
            } else {
                "Web research"
            }),
            "changed": changed,
            "body": body,
        }));
    }
    Ok(found)
}

/// Fields of an answer that the page uses. The question is the text of the owner, and not of the chat.
const TALK_FIELDS: [&str; 15] = [
    "question", "answer", "look", "repo", "commit", "old", "places", "tasks", "error", "until",
    "ask_repo", "order", "answers", "matched", "not_used",
];

/// Return the questions of the owner to Claude with their answers, oldest first.
fn talks(conn: &Connection) -> Result<Vec<Value>, String> {
    let mut stmt = conn
        .prepare("SELECT id, state, body, changed FROM talk WHERE state <> 'work' ORDER BY id DESC LIMIT ?1")
        .map_err(text_error)?;
    let rows = stmt
        .query_map([MAX_TALKS as i64], |row| {
            let body = parse(row.get(2)?);
            let mut talk = json!({
                "number": row.get::<_, i64>(0)?,
                "state": row.get::<_, String>(1)?,
                "changed": row.get::<_, f64>(3)?,
            });
            TALK_FIELDS
                .iter()
                .for_each(|name| talk[*name] = body[*name].clone());
            if body["answers"] == json!(true) {
                talk["question"] = Value::Null; // A reply can have the words of the chat.
            }
            Ok(talk)
        })
        .map_err(text_error)?;
    let mut found = rows.collect::<Result<Vec<_>, _>>().map_err(text_error)?;
    found.reverse();
    Ok(found)
}

/// Return the open questions of all tasks with their numbers. `given` is the answer that waits for the owner, or null.
/// `sent` is true while an answer is on its way to the task. A bot that does not run has no such answers.
/// The bot writes the list (`proto/intake/gather.py`).
fn questions(conn: &Connection, running: bool) -> Result<Value, String> {
    let (mut found, answers, sent) = (
        parse(setting(conn, "listed")?),
        parse(setting(conn, "answers")?),
        parse(setting(conn, "sent")?),
    );
    for item in found.as_array_mut().into_iter().flatten() {
        let (key, index) = (
            item["key"].as_str().unwrap_or(""),
            item["index"].to_string(),
        );
        item["given"] = answers[key]["given"][&index].clone();
        let on_its_way = running
            && items(&sent)
                .iter()
                .any(|one| one["key"] == item["key"] && one["index"] == item["index"]);
        item["sent"] = json!(on_its_way);
    }
    Ok(if found.is_array() { found } else { json!([]) })
}

/// Return the column of the board and one line that says what the errand waits for.
fn errand_place(kind: &str, state: &str, body: &Value, held: bool) -> (&'static str, String) {
    let open = items(&body["calls"])
        .iter()
        .filter(|call| call["state"] == "open")
        .count();
    match state {
        "running" | "writing" if held => ("waiting", "Waits for quota.".into()),
        "running" | "writing" => ("working", "Waits for the bot.".into()),
        "waiting" if open > 0 => (
            "waiting",
            count(
                open,
                "change waits for your approval",
                "changes wait for your approval",
            ),
        ),
        "waiting" => ("waiting", "The bot has a question.".into()),
        "failed" => ("waiting", "Did not finish.".into()),
        "done" if kind == "notion" => ("closed", "Written to Notion.".into()),
        "done" => ("closed", "Research finished.".into()),
        "rejected" => ("closed", "Rejected".into()),
        other => ("closed", other.to_owned()),
    }
}

fn setting(conn: &Connection, name: &str) -> Result<String, String> {
    conn.query_row("SELECT value FROM setting WHERE name=?1", [name], |row| {
        row.get(0)
    })
    .optional()
    .map(Option::unwrap_or_default)
    .map_err(text_error)
}

/// Return the state of the bot: `running`, `stopped` or `not_set_up`, the last error, the current work, if the
/// owner connected Telegram, and the results of the last orders from the app.
fn bot(folder: &Path, conn: Option<&Connection>) -> Result<Value, String> {
    let read = |name| conn.map_or(Ok(String::new()), |conn| setting(conn, name));
    let alive: f64 = read("alive")?.parse().unwrap_or(0.0);
    let now = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map_or(0.0, |time| time.as_secs_f64());
    let running = now - alive < ALIVE_S;
    let state = if running {
        "running"
    } else if folder.join("bot.json").is_file() {
        "stopped"
    } else {
        "not_set_up"
    };
    let work = if running {
        parse(read("work")?)
    } else {
        Value::Null
    };
    Ok(json!({
        "state": state,
        "error": read("error")?,
        "work": work,
        "telegram": read("telegram")? != "off",
        "replies": parse(read("replies")?),
        "repos": parse(read("repos")?),
        "repo_info": parse(read("repo_info")?),
        // Number of messages for which the bot does not know the repository.
        "inbox": read("inbox")?.parse().unwrap_or(0),
        // Work without quota: `id`, `task`, `step`, and `until` (Unix seconds).
        "held": parse(read("held")?),
    }))
}

/// Say what the bot does now with a task.
fn step_text(step: &str) -> &'static str {
    match step {
        "research" => "The bot reads the code.",
        "plan" => "The bot writes the plan.",
        "review" => "The bot looks for faults in the plan.",
        "build" => "The bot changes the code on a new branch.",
        "check" => "The bot runs the checks.",
        "verify" => "A different agent compares the code with the requirements.",
        "browser" => "The bot uses the changed part in a browser.",
        "report" => "The bot writes the report.",
        "research_web" => "The bot searches and reads the web.",
        "notion" => "The bot reads Notion and prepares the changes.",
        "write" => "The bot writes the approved changes to Notion.",
        _ => "The bot changes the task.",
    }
}

fn items(value: &Value) -> &[Value] {
    value.as_array().map(Vec::as_slice).unwrap_or(&[])
}

fn cost(stats: &Value) -> f64 {
    items(stats)
        .iter()
        .filter_map(|step| step["cost_usd"].as_f64())
        .sum()
}

/// Cost of the plan steps and of the last build of each plan, in USD at API prices.
/// A new plan holds the steps of the older plans. A second build of one plan replaces the first result,
/// so the true cost can be higher.
fn total_cost(plans: &[Plan]) -> f64 {
    let builds: f64 = plans.iter().map(|p| cost(&p.body["result"]["stats"])).sum();
    plans.last().map_or(0.0, |p| cost(&p.body["stats"])) + builds
}

fn count(number: usize, one: &str, many: &str) -> String {
    format!("{number} {}", if number == 1 { one } else { many })
}

/// Return the column of the board and one line that says what the task waits for.
fn place(draft: &Draft, plan: Option<&Plan>) -> (&'static str, String) {
    let Some(plan) = plan else {
        return match draft.state.as_str() {
            "draft" => match items(&draft.body["missing"]).len() {
                0 => (
                    "waiting",
                    match items(&draft.body["questions"]).len() {
                        0 => "No plan yet.".into(),
                        open => count(open, "question for you", "questions for you"),
                    },
                ),
                empty => (
                    "waiting",
                    count(empty, "field is empty", "fields are empty"),
                ),
            },
            "approved" => ("closed", "Saved as a task file. No plan.".into()),
            "rejected" => ("closed", "Rejected".into()),
            other => ("closed", other.to_owned()),
        };
    };
    match plan.state.as_str() {
        "running" => (
            "working",
            "The bot changes the code or runs the checks.".into(),
        ),
        "built" => (
            "ready",
            "All checks pass. The branch is ready to push.".into(),
        ),
        "pushed" if plan.body["pull_request"].is_string() => {
            ("closed", "Draft pull request is open.".into())
        }
        "pushed" => ("closed", "Branch pushed. No pull request.".into()),
        "rejected" => ("closed", "Plan rejected".into()),
        "waiting" => {
            let blocking = items(&plan.body["plan"]["questions"])
                .iter()
                .filter(|question| question["blocking"] == json!(true))
                .count();
            let text = if blocking > 0 {
                count(
                    blocking,
                    "question stops the plan",
                    "questions stop the plan",
                )
            } else if plan.body["result"].is_object() {
                "The last build did not pass.".to_owned()
            } else {
                "The plan waits for your approval.".to_owned()
            };
            ("waiting", text)
        }
        other => ("closed", other.to_owned()),
    }
}

fn summary(id: &str, draft: &Draft, plans: &[Plan], bot: &Value) -> Value {
    let plan = plans.last();
    let work = &bot["work"];
    let step = work["step"].as_str().filter(|_| work["id"] == json!(id));
    let (column, note) = match step {
        Some(step) => ("working", step_text(step).to_owned()),
        None => place(draft, plan),
    };
    json!({
        "number": draft.number,
        "id": id,
        "step": step,
        "title": draft.body["title"].as_str().unwrap_or("This task cannot be read"),
        "type": draft.body["type"],
        "repo": draft.body["repo"],
        "column": column,
        "held": items(&bot["held"]).iter().find(|entry| entry["task"] == json!(id)),
        "note": note,
        "plan_state": plan.map(|p| p.state.as_str()),
        "built": plan.is_some_and(|p| p.body["result"].is_object()),
        "changed": plan.map_or(draft.changed, |p| p.changed),
        "cost_usd": total_cost(plans),
    })
}

/// Return the tasks for the board, newest first. `available` is false if the bot has no data yet.
pub fn list(folder: &Path) -> Result<Value, String> {
    let Some(conn) = open(folder)? else {
        return Ok(
            json!({"available": false, "tasks": [], "errands": [], "talks": [], "questions": [], "bot": bot(folder, None)?}),
        );
    };
    let bot = bot(folder, Some(&conn))?;
    let with_plans = has_table(&conn, "plan")?;
    let mut tasks = Vec::new();
    for draft in drafts(&conn, None)? {
        let plans = if with_plans {
            plans(&conn, draft.number)?
        } else {
            Vec::new()
        };
        tasks.push(summary(
            &task_id(&conn, draft.number)?,
            &draft,
            &plans,
            &bot,
        ));
    }
    let errands = if has_table(&conn, "errand")? {
        errands(&conn, &bot)?
    } else {
        Vec::new()
    };
    let talks = if has_table(&conn, "talk")? {
        talks(&conn)?
    } else {
        Vec::new()
    };
    Ok(
        json!({"available": true, "tasks": tasks, "errands": errands, "talks": talks, "questions": questions(&conn, bot["state"] == "running")?, "bot": bot}),
    )
}

/// Return one task with its newest plan. Return `None` if the task does not exist or has a new version.
pub fn detail(folder: &Path, number: i64) -> Result<Option<Value>, String> {
    let Some(conn) = open(folder)? else {
        return Ok(None);
    };
    let Some(draft) = drafts(&conn, Some(number))?.pop() else {
        return Ok(None);
    };
    let plans = if has_table(&conn, "plan")? {
        plans(&conn, number)?
    } else {
        Vec::new()
    };
    let versions: Vec<Value> = plans
        .iter()
        .map(|p| json!({"number": p.number, "state": p.state, "changed": p.changed}))
        .collect();
    let id = task_id(&conn, number)?;
    let mut view = summary(&id, &draft, &plans, &bot(folder, Some(&conn))?);
    view["draft"] = draft.body;
    if let Some(first) = view["draft"]["same"]["number"].as_i64() {
        view["draft"]["same"]["id"] = json!(task_id(&conn, first)?);
    }
    view["repeats"] = json!(repeats(&conn, number)?);
    view["versions"] = json!(versions);
    view["plan"] = plans.into_iter().last().map_or(Value::Null, |p| p.body);
    Ok(Some(view))
}
