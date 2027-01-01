//! Read-only view of the tasks and the state of the intake bot (`proto/intake`), for the page `/ui`.
//!
//! Rules:
//! - The bot is the only writer of `intake.db`. This module opens the file with read-only access.
//! - The text of a task goes only to the page. It never goes to `matricis.db` or to a log.
//! - The chat messages, the quotes and the pictures stay in `intake.db`. The page does not get them.
//!   For this reason, the page does not get the fields `request` and `before` of an errand.
//! - The bot can be older than this program. A missing file or a missing `errand` table is not an error.

use crate::asks::{Order, Task};
use crate::sessions::{Doing, Now, Stage};
use rusqlite::{Connection, OpenFlags, OptionalExtension};
use serde_json::{json, Value};
use std::path::Path;
use std::time::{Duration, SystemTime, UNIX_EPOCH};

/// The page shows the newest tasks only.
const MAX_TASKS: usize = 200;
const MAX_ERRANDS: usize = 50;
const MAX_TALKS: usize = 30;
/// A session that works and gives no sign for this time can be stopped. Claude Code stops most commands after 10 minutes.
const QUIET_MINUTES: i64 = 10;
/// Characters of an open action in the list of the tasks.
const MAX_ACTION: usize = 160;
/// Time that a read waits for the bot, in milliseconds.
const BUSY_MS: u64 = 500;
/// The bot writes the time each 15 s. After this time without a new value, the bot does not run.
const ALIVE_S: f64 = 60.0;

/// Find what a session does now, by its id.
pub type Look<'a> = dyn Fn(&str) -> Option<Now> + 'a;

struct Draft {
    number: i64,
    batch: i64,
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
            "SELECT id, state, body, changed, batch FROM draft \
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
                batch: row.get(4)?,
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

/// Return the later requests that the bot joined to a task: the number, the id and the new facts. The tasks that the owner
/// combined into it have `combined`.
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
            let id = task_id(conn, number)?;
            found.push(json!({"number": number, "id": id, "title": body["title"], "adds": body["same"]["adds"], "combined": body["same"]["combined"] == true}));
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

/// Return the task of a session, with the order of the owner for one item. `wrote` tells if the owner wrote in the window
/// after a time (seconds since 1970). Then the owner still uses the session of a closed task, and it does not count as closed.
pub fn task_of(
    folder: &Path,
    key: &[u8],
    session: &str,
    id: &str,
    wrote: impl Fn(f64) -> bool,
) -> Result<Task, String> {
    let Some(conn) = open(folder)? else {
        return Ok(Task::Unknown);
    };
    let found: Option<(String, f64)> = conn
        .query_row(
            "SELECT state, changed FROM draft WHERE state IN ('working', 'done', 'rejected') \
             AND ?1 IN (json_extract(iif(json_valid(body), body, '{}'), '$.session'), \
                        json_extract(iif(json_valid(body), body, '{}'), '$.live.session')) \
             ORDER BY state = 'working' DESC, changed DESC LIMIT 1",
            [session],
            |row| Ok((row.get(0)?, row.get(1)?)),
        )
        .optional()
        .map_err(text_error)?;
    match found {
        Some((state, _)) if state == "working" => {}
        Some((_, closed)) if !wrote(closed) => return Ok(Task::Closed),
        _ => return Ok(Task::Unknown),
    }
    let orders = parse(setting(&conn, "session_orders")?);
    // The newest order counts.
    let order = items(&orders).iter().rev().find(|order| order["id"] == id);
    Ok(Task::Open(order.and_then(|order| Order::read(key, order))))
}

/// Return all that waits for the owner in the sessions of the open tasks, for the bot.
pub fn waiting(folder: &Path, look: &Look) -> Result<Value, String> {
    let Some(conn) = open(folder)? else {
        return Ok(json!([]));
    };
    let mut found = Vec::new();
    for draft in drafts(&conn, None)? {
        let Some(now) = session_of(&draft).and_then(look) else {
            continue;
        };
        // The bot looks if a session takes its message.
        if now.ask.is_some() || now.message.is_some() {
            found.push(json!({"number": draft.number, "id": task_id(&conn, draft.number)?, "title": draft.body["title"],
                "repo": draft.body["repo"], "verify": draft.body["verify"], "session": now.view(),
                "can_check": can_check(&draft, Some(&now))}));
        }
    }
    Ok(json!(found))
}

fn bot_runs(alive: &str) -> bool {
    let now = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map_or(0.0, |time| time.as_secs_f64());
    now - alive.parse().unwrap_or(0.0) < ALIVE_S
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
    let running = bot_runs(&read("alive")?);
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
        "providers": parse(read("providers")?),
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
        "english" => "The bot writes the task in English, then opens Claude Code.",
        "open" => "The bot opens Claude Code.",
        "changes" => "The bot sends your change request to Claude Code.",
        "research_web" => "The bot searches and reads the web.",
        "notion" => "The bot reads Notion and prepares the changes.",
        "write" => "The bot writes the approved changes to Notion.",
        _ => "The bot changes the task.",
    }
}

fn items(value: &Value) -> &[Value] {
    value.as_array().map(Vec::as_slice).unwrap_or(&[])
}

fn count(number: usize, one: &str, many: &str) -> String {
    format!("{number} {}", if number == 1 { one } else { many })
}

/// Return the column of the board and one line that says what the task waits for.
fn place(draft: &Draft, now: Option<&Now>) -> (&'static str, String) {
    let (empty, open) = (
        items(&draft.body["missing"]).len(),
        items(&draft.body["questions"]).len(),
    );
    let next = next_step(&draft.body["verify"]);
    match draft.state.as_str() {
        "draft" if empty > 0 => (
            "waiting",
            count(empty, "field is empty", "fields are empty"),
        ),
        "draft" if open > 0 => (
            "waiting",
            count(open, "question for you", "questions for you"),
        ),
        "draft" => ("waiting", "Ready for Claude Code.".into()),
        "working" if checks(draft, now) => {
            ("working", "A separate session checks the work.".into())
        }
        // The owner says when the task is done. A session that waits needs the owner.
        "working" => match now.map(|now| now.doing) {
            // A crash or a lost hook gives no event, so only the time can show it.
            None | Some(Doing::Works) if quiet_minutes(draft, now) >= QUIET_MINUTES => (
                "waiting",
                format!(
                    "No sign from Claude Code for {}. If it does not continue, select Open again.",
                    match quiet_minutes(draft, now) {
                        minutes if minutes < 120 => format!("{minutes} minutes"),
                        minutes => format!("{} hours", minutes / 60),
                    }
                ),
            ),
            None => ("working", "In a Claude Code session.".into()),
            Some(Doing::Works) => ("working", "Claude Code works.".into()),
            Some(Doing::Waits | Doing::Closed) if next.is_some() => {
                ("waiting", next.unwrap_or_default())
            }
            Some(Doing::Waits) => ("waiting", "Claude Code waits for your answer.".into()),
            Some(Doing::Asks) => (
                "waiting",
                match now.and_then(|now| now.ask.as_ref()) {
                    Some(ask) if ask["kind"] == "question" => "Claude Code asks a question.",
                    Some(_) => "Claude Code asks for a permission.",
                    None => "Claude Code asks a question or asks for permission.",
                }
                .into(),
            ),
            Some(Doing::Plan) => ("waiting", "The plan waits for your approval.".into()),
            Some(Doing::Limit) => ("waiting", "Claude Code is at the usage limit.".into()),
            Some(Doing::Failed) => ("waiting", "Claude Code stopped with an error.".into()),
            Some(Doing::Closed) => ("waiting", "The Claude Code session stopped.".into()),
        },
        "done" => ("closed", "Done".into()),
        "rejected" => ("closed", "Rejected".into()),
        "approved" => ("closed", "Closed in an older version.".into()),
        other => ("closed", other.to_owned()),
    }
}

/// Return what the owner does next, from the record of the session and from git (`verify.py`). There is no fixed list of
/// results: the session says in its own words what a person must do.
fn next_step(verify: &Value) -> Option<String> {
    let pushes = verify["commits"].as_i64().unwrap_or(0) > 0;
    match verify["state"].as_str()? {
        "failed" => return Some("The independent check found faults.".into()),
        "runs" => return None,
        "error" if !verify["again"].is_null() => return Some("The check waits for quota.".into()),
        "error" if !pushes => return Some("The check stopped. Read the error.".into()),
        "passed" if verify["manual"] == true => {
            return Some("Review the check of the current files.".into());
        }
        "passed" if pushes => {
            // The check found no fault, but it can leave points without a proof.
            let points = items(&verify["items"]);
            let open = points.iter().filter(|p| p["result"] != "met").count();
            return Some(match open {
                0 => "Ready to push.".into(),
                _ => format!(
                    "Ready to push, but {open} of {} points are not confirmed.",
                    points.len()
                ),
            });
        }
        _ if pushes => return Some("Ready to push, but not checked.".into()),
        _ => {}
    }
    if verify["commits"] == 0 && verify["waits"].as_array().is_some_and(Vec::is_empty) {
        if items(&verify["items"]).iter().any(|p| p["result"] != "met") {
            return Some("Review the points that the check could not confirm.".into());
        }
        return Some("Nothing is open. Look at the result, then select Done.".into());
    }
    let action = items(&verify["waits"]).first()?;
    let (who, what) = (
        action["who"].as_str().unwrap_or(""),
        action["what"].as_str()?,
    );
    let text = if who.is_empty() {
        what.to_owned()
    } else {
        format!("{who}: {what}")
    };
    let short: String = text.chars().take(MAX_ACTION).collect();
    let dots = if short.len() < text.len() { "..." } else { "" };
    Some(format!("Next: {short}{dots}"))
}

/// True while a separate session checks the work (`verify.py`) and the author waits. Its check has a time limit.
fn checks(draft: &Draft, now: Option<&Now>) -> bool {
    draft.body["verify"]["state"] == "runs"
        && matches!(
            now.map(|now| now.doing),
            None | Some(Doing::Waits | Doing::Closed)
        )
}

/// Return the time since the last event of the session, or since the start of the task if there was no event.
fn quiet_minutes(draft: &Draft, now: Option<&Now>) -> i64 {
    let last = now
        .and_then(|now| chrono::DateTime::parse_from_rfc3339(&now.at).ok())
        .map_or(draft.changed as i64, |time| time.timestamp());
    (chrono::Utc::now().timestamp() - last) / 60
}

// A check can use the current files if the author left no record. Never skip a plan or a question.
fn can_check(draft: &Draft, now: Option<&Now>) -> bool {
    let check = &draft.body["verify"];
    let idle = match now {
        Some(now) => {
            matches!(now.doing, Doing::Waits | Doing::Closed)
                && now.stage == Some(Stage::Code)
                && now.message.is_none()
                && now.ask.as_ref().is_none_or(|ask| ask["kind"] == "report")
        }
        None => check["manual"] == true,
    };
    draft.state == "working"
        && idle
        && (check.is_null()
            || (check["state"] == "error" && check["again"].is_null())
            || (check["manual"] == true && check["state"] != "runs" && check["again"].is_null()))
}

/// Return the session of an open task: the one in the background, or the turn of the conversation that runs now (D-062).
fn session_of(draft: &Draft) -> Option<&str> {
    [&draft.body["session"], &draft.body["live"]["session"]]
        .into_iter()
        .filter_map(Value::as_str)
        .find(|id| draft.state == "working" && !id.is_empty())
}

fn summary(id: &str, draft: &Draft, bot: &Value, look: &Look) -> Value {
    let now = session_of(draft).and_then(look);
    let work = &bot["work"];
    let step = work["step"].as_str().filter(|_| work["id"] == json!(id));
    let live = &draft.body["live"];
    let can_check = step.is_none()
        && if live.is_object() {
            // The orchestrator of a task orders each check (D-065).
            draft.state == "working"
                && live["stage"] == "code"
                && live["busy"] != true
                && !live["lead"].is_object()
        } else {
            can_check(draft, now.as_ref())
        };
    let (column, note) = match step {
        Some(step) => ("working", step_text(step).to_owned()),
        None if draft.state == "draft"
            && live.is_null()
            && !items(&bot["providers"]).is_empty()
            && items(&draft.body["missing"]).is_empty()
            && items(&draft.body["questions"]).is_empty() =>
        {
            ("waiting", "Discuss the request or start a plan.".into())
        }
        None if live.is_object() && matches!(draft.state.as_str(), "draft" | "working") => {
            let provider = if live["provider"] == "codex" {
                "Codex"
            } else {
                "Claude"
            };
            if now.as_ref().is_some_and(|now| now.ask.is_some()) {
                ("waiting", format!("{provider} asks for your permission."))
            } else if live["busy"] == true {
                (
                    "working",
                    if live["busy_kind"] == "lead" {
                        "The orchestrator is working.".into()
                    } else if live["busy_kind"] == "review" {
                        "An independent check is in progress.".into()
                    } else {
                        format!("{provider} is working.")
                    },
                )
            } else if let Some(error) = live["error"].as_str().filter(|s| !s.is_empty()) {
                ("waiting", error.to_owned())
            } else if live["lead"].is_object() {
                let waits = live["waits"].as_str().filter(|text| !text.is_empty());
                (
                    "waiting",
                    match waits {
                        Some(text) => text.to_owned(),
                        None if live["plan"].is_number() => "Review the plan.".into(),
                        None => "Read the reply of the orchestrator.".into(),
                    },
                )
            } else if live["stage"] == "plan" {
                ("waiting", "Review the plan or send a message.".into())
            } else if live["stage"] == "intake" {
                ("waiting", "Discuss the request or start a plan.".into())
            } else {
                (
                    "waiting",
                    next_step(&draft.body["verify"]).unwrap_or_else(|| {
                        format!("{provider} replied. Continue the work or start a check.")
                    }),
                )
            }
        }
        None if can_check
            && draft.body["verify"].is_null()
            && draft.body["previous_check"].is_object() =>
        {
            (
                "waiting",
                "Changes requested. Review the new work before you check again.".into(),
            )
        }
        None if can_check && draft.body["verify"].is_null() => (
            "waiting",
            "No work record. You can start an independent check.".into(),
        ),
        None if now.is_none()
            && draft.state == "working"
            && draft.body["verify"]["manual"] == true
            && !checks(draft, None) =>
        {
            (
                "waiting",
                next_step(&draft.body["verify"]).unwrap_or_default(),
            )
        }
        None => place(draft, now.as_ref()),
    };
    json!({
        "number": draft.number,
        "id": id,
        // The tasks from the same chat have the same number.
        "chat": draft.batch,
        "step": step,
        "title": draft.body["title"].as_str().unwrap_or("This task cannot be read"),
        "type": draft.body["type"],
        "repo": draft.body["repo"],
        "column": column,
        "held": items(&bot["held"]).iter().find(|entry| entry["task"] == json!(id)),
        "note": note,
        "state": draft.state,
        "size": draft.body["size"],
        "session": now.map(|now| now.view()),
        "verify": draft.body["verify"],
        "can_check": can_check,
        "live": live,
        "changed": draft.changed,
    })
}

/// Return the tasks for the board, newest first. `available` is false if the bot has no data yet.
pub fn list(folder: &Path, look: &Look) -> Result<Value, String> {
    let Some(conn) = open(folder)? else {
        return Ok(
            json!({"available": false, "tasks": [], "errands": [], "talks": [], "questions": [], "bot": bot(folder, None)?}),
        );
    };
    let bot = bot(folder, Some(&conn))?;
    let mut tasks = Vec::new();
    for draft in drafts(&conn, None)? {
        tasks.push(summary(&task_id(&conn, draft.number)?, &draft, &bot, look));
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

/// Return one task with all its fields. Return `None` if the task does not exist or has a new version.
pub fn detail(folder: &Path, number: i64, look: &Look) -> Result<Option<Value>, String> {
    let Some(conn) = open(folder)? else {
        return Ok(None);
    };
    let Some(draft) = drafts(&conn, Some(number))?.pop() else {
        return Ok(None);
    };
    let id = task_id(&conn, number)?;
    let mut view = summary(&id, &draft, &bot(folder, Some(&conn))?, look);
    view["draft"] = draft.body;
    if let Some(first) = view["draft"]["same"]["number"].as_i64() {
        view["draft"]["same"]["id"] = json!(task_id(&conn, first)?);
    }
    view["repeats"] = json!(repeats(&conn, number)?);
    Ok(Some(view))
}

/// Return the most recent agent turns. Never return intake messages or provider thread IDs.
pub fn conversation(folder: &Path, number: i64, since: f64) -> Result<Vec<Value>, String> {
    let Some(conn) = open(folder)? else {
        return Ok(vec![]);
    };
    if !has_table(&conn, "conversation")? {
        return Ok(vec![]);
    }
    let Some(draft) = drafts(&conn, Some(number))?.pop() else {
        return Ok(vec![]);
    };
    let id = task_id(&conn, number)?;
    let repo = draft.body["repo"].as_str().unwrap_or("");
    let mut stmt = conn
        .prepare(
            "SELECT id,provider,kind,message,answer,state,activity,changed FROM conversation
        WHERE task=?1 AND repo=?2 AND changed>?3 ORDER BY id DESC LIMIT 60",
        )
        .map_err(text_error)?;
    let mut turns = stmt
        .query_map((&id, repo, since), |row| {
            Ok(
                json!({"id": row.get::<_,i64>(0)?, "provider": row.get::<_,String>(1)?,
            "kind": row.get::<_,String>(2)?, "message": row.get::<_,String>(3)?,
            "answer": row.get::<_,String>(4)?, "state": row.get::<_,String>(5)?,
            "activity": row.get::<_,String>(6)?, "changed": row.get::<_,f64>(7)?}),
            )
        })
        .map_err(text_error)?
        .collect::<Result<Vec<_>, _>>()
        .map_err(text_error)?;
    turns.reverse();
    Ok(turns)
}
