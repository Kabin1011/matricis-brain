//! Read-only view of the tasks of the intake bot (`proto/intake`), for the page `/ui/tasks`.
//!
//! Rules:
//! - The bot is the only writer of `intake.db`. This module opens the file with read-only access.
//! - The text of a task goes only to the page. It never goes to `matricis.db` or to a log.
//! - The chat messages, the quotes and the pictures stay in `intake.db`. The page does not get them.
//! - The bot can be older than this program. A missing file or a missing `plan` table is not an error.

use rusqlite::{Connection, OpenFlags, OptionalExtension};
use serde_json::{json, Value};
use std::path::Path;
use std::time::Duration;

/// The page shows the newest tasks only.
const MAX_TASKS: usize = 200;
/// Time that a read waits for the bot, in milliseconds.
const BUSY_MS: u64 = 500;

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
             WHERE state <> 'replaced' AND (?1 IS NULL OR id = ?1) ORDER BY id DESC LIMIT ?2",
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
                    "No plan yet. Start it in Telegram, or wait if the bot writes it now.".into(),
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
            "All checks pass. Push the branch in Telegram.".into(),
        ),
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

fn summary(draft: &Draft, plans: &[Plan]) -> Value {
    let plan = plans.last();
    let (column, note) = place(draft, plan);
    json!({
        "number": draft.number,
        "id": format!("T-{:04}", draft.number),
        "title": draft.body["title"].as_str().unwrap_or("This task cannot be read"),
        "type": draft.body["type"],
        "column": column,
        "note": note,
        "changed": plan.map_or(draft.changed, |p| p.changed),
        "cost_usd": total_cost(plans),
    })
}

/// Return the tasks for the board, newest first. `available` is false if the bot has no data yet.
pub fn list(folder: &Path) -> Result<Value, String> {
    let Some(conn) = open(folder)? else {
        return Ok(json!({"available": false, "tasks": []}));
    };
    let with_plans = has_table(&conn, "plan")?;
    let mut tasks = Vec::new();
    for draft in drafts(&conn, None)? {
        let plans = if with_plans {
            plans(&conn, draft.number)?
        } else {
            Vec::new()
        };
        tasks.push(summary(&draft, &plans));
    }
    Ok(json!({"available": true, "tasks": tasks}))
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
    let mut view = summary(&draft, &plans);
    view["draft"] = draft.body;
    view["versions"] = json!(versions);
    view["plan"] = plans.into_iter().last().map_or(Value::Null, |p| p.body);
    Ok(Some(view))
}
