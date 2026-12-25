//! Questions of a Claude Code session that the owner can answer in the app (D-048).
//!
//! `matricis-hook claude_code ask` runs while the session waits at its tool `AskUserQuestion`. It asks the daemon again and
//! again, until the owner answers in the app or until the question goes back to the session. In this time, the window of
//! Claude Code and the phone do not show the question. Thus each doubt gives the question back.
//!
//! The daemon has no route that takes an answer: an agent on this computer can read the token (D-022). The app gives the
//! answer to the bot, the bot writes it to `intake.db`, and the daemon reads it there. The text of a question stays in memory.

use crate::api::lock;
use chrono::Utc;
use serde_json::{json, Map, Value};
use std::collections::HashMap;
use std::sync::Mutex;
use std::time::{Duration, Instant};

/// A question goes back to the session after this time without an answer.
const HOLD: Duration = Duration::from_secs(5 * 60);
/// The owner writes an answer now, so the question stays for this time.
const WRITES: Duration = Duration::from_secs(2 * 60);
/// No question stays longer. The hook has a limit of its own that is a little longer.
const LONGEST_HOLD: Duration = Duration::from_secs(20 * 60);
/// The hook asks two times each second. After this time without a sign, it does not run, for example after Esc.
const HOOK_GONE: Duration = Duration::from_secs(5);
/// The open page asks each second. WebView2 permits only one time each minute when the window is not visible for long.
const PAGE_GONE: Duration = Duration::from_secs(70);
const MAX_ID: usize = 100;
/// Words of a question that asks for a permission. The owner gives this permission in the session only.
const PERMISSIONS: [&str; 3] = ["push", "deploy", "production"];

/// What the bot wrote for a question.
#[derive(Debug, Clone, PartialEq)]
pub enum Reply {
    /// The number of each question, and the words of the owner.
    Answers(Value),
    /// The owner wants to answer in Claude Code.
    HandBack,
}

/// What the hook does next.
#[derive(Debug, PartialEq)]
pub enum Next {
    Wait,
    Answer(Value),
    /// Claude Code shows the question.
    HandBack,
}

#[derive(Debug, Clone)]
struct Ask {
    session: String,
    questions: Value,
    since: Instant,
    until: Instant,
    seen: Instant,
}

#[derive(Default)]
struct State {
    asks: HashMap<String, Ask>,
    /// The last time that the page in the window of the app asked for the tasks.
    page: Option<Instant>,
}

#[derive(Default)]
pub struct Asks(Mutex<State>);

/// Return the session, the id of the call and the questions of a hook payload.
pub fn parts(payload: &Value) -> Option<(&str, &str, &Value)> {
    let id = payload["tool_use_id"].as_str()?;
    let questions = &payload["tool_input"]["questions"];
    let good = payload["hook_event_name"] == "PreToolUse"
        && payload["tool_name"] == "AskUserQuestion"
        && (1..=MAX_ID).contains(&id.len())
        && questions.as_array().is_some_and(|all| !all.is_empty());
    good.then_some((payload["session_id"].as_str()?, id, questions))
}

/// True for a question about a push or a change of production. The owner answers it in the session.
fn asks_for_permission(questions: &Value) -> bool {
    let has = |text: &Value| {
        text.as_str().is_some_and(|text| {
            text.split(|c: char| !c.is_alphanumeric()).any(|word| {
                PERMISSIONS
                    .iter()
                    .any(|name| word.eq_ignore_ascii_case(name))
            })
        })
    };
    questions.as_array().into_iter().flatten().any(|one| {
        let mut labels = one["options"].as_array().into_iter().flatten();
        has(&one["question"]) || has(&one["header"]) || labels.any(|option| has(&option["label"]))
    })
}

/// Put the words of the owner below the text of each question, as Claude Code needs them.
fn answers(questions: &Value, given: &Value) -> Option<Value> {
    let mut found = Map::new();
    for (index, one) in questions.as_array()?.iter().enumerate() {
        let text = given[index.to_string()].as_str()?.trim();
        let text = if text.is_empty() { "You decide." } else { text };
        found.insert(one["question"].as_str()?.to_owned(), json!(text));
    }
    Some(Value::Object(found))
}

impl Asks {
    /// Note that the window of the app is open. `writes` is the question that the owner answers now.
    pub fn page(&self, writes: Option<&str>, now: Instant) {
        let mut state = lock(&self.0);
        state.page = Some(now);
        if let Some(ask) = writes.and_then(|id| state.asks.get_mut(id)) {
            ask.until = ask.until.max(now + WRITES).min(ask.since + LONGEST_HOLD);
        }
    }

    /// Decide what the hook of one question does next. `reply` is what the bot wrote for it.
    pub fn next(&self, payload: &Value, reply: Option<Reply>, now: Instant) -> Next {
        let Some((session, id, questions)) = parts(payload) else {
            return Next::HandBack;
        };
        let mut state = lock(&self.0);
        let open = state
            .page
            .is_some_and(|at| now.duration_since(at) < PAGE_GONE);
        state
            .asks
            .retain(|_, ask| now.duration_since(ask.seen) < HOOK_GONE);
        let ask = state.asks.entry(id.to_owned()).or_insert_with(|| Ask {
            session: session.to_owned(),
            questions: questions.clone(),
            since: now,
            until: now + HOLD,
            seen: now,
        });
        ask.seen = now;
        let next = match reply {
            Some(Reply::Answers(given)) => {
                answers(questions, &given).map_or(Next::HandBack, Next::Answer)
            }
            Some(Reply::HandBack) => Next::HandBack,
            None if open && now < ask.until && !asks_for_permission(questions) => {
                return Next::Wait
            }
            None => Next::HandBack,
        };
        state.asks.remove(id);
        next
    }

    /// Return the question of a session that waits in the app, for the page.
    pub fn of(&self, session: &str, now: Instant) -> Option<Value> {
        let state = lock(&self.0);
        let (id, ask) = state
            .asks
            .iter()
            .find(|(_, ask)| ask.session == session && now.duration_since(ask.seen) < HOOK_GONE)?;
        let left = ask.until.saturating_duration_since(now).as_secs_f64();
        // The page draws again after each change, so give a full minute.
        let until =
            ((Utc::now().timestamp_millis() as f64 / 1000.0 + left) / 60.0).round() as i64 * 60;
        Some(json!({"id": id, "questions": ask.questions, "until": until}))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn payload(question: &str) -> Value {
        json!({"session_id": "s", "hook_event_name": "PreToolUse", "tool_name": "AskUserQuestion", "tool_use_id": "t",
               "tool_input": {"questions": [{"question": question, "options": [{"label": "A"}]}, {"question": "Second?"}]}})
    }

    #[test]
    fn a_question_waits_for_the_owner_and_then_goes_back() {
        let (asks, start, ask) = (Asks::default(), Instant::now(), payload("First?"));
        assert_eq!(
            asks.next(&ask, None, start),
            Next::HandBack,
            "the app is closed"
        );
        assert!(asks.of("s", start).is_none());

        asks.page(None, start);
        assert_eq!(asks.next(&ask, None, start), Next::Wait);
        assert_eq!(
            asks.of("s", start).unwrap()["questions"][0]["question"],
            "First?"
        );
        assert!(asks.of("other", start).is_none());
        assert!(
            asks.of("s", start + HOOK_GONE).is_none(),
            "Esc in the session ends the hook"
        );

        // The hook asks all the time, and the page also.
        let run = |from: Instant, to: Instant, writes| {
            let mut now = from;
            while now < to {
                asks.page(writes, now);
                match asks.next(&ask, None, now) {
                    Next::Wait => now += Duration::from_secs(1),
                    _ => return now.duration_since(from),
                }
            }
            now.duration_since(from)
        };
        let second = Duration::from_secs(1);
        let later = start + HOLD * 2;
        assert_eq!(run(later, later + HOLD * 2, None), HOLD);
        let later = later + HOLD * 4;
        assert_eq!(
            run(later, later + LONGEST_HOLD * 2, Some("t")),
            LONGEST_HOLD
        );

        let later = later + LONGEST_HOLD * 4;
        asks.page(None, later);
        assert_eq!(asks.next(&ask, None, later), Next::Wait);
        assert_eq!(asks.next(&ask, None, later + second), Next::Wait);
        let closed = later + PAGE_GONE;
        assert_eq!(
            asks.next(&ask, None, closed),
            Next::HandBack,
            "the owner closed the window"
        );
    }

    #[test]
    fn the_answers_get_the_text_of_their_questions() {
        let (asks, now, ask) = (Asks::default(), Instant::now(), payload("First?"));
        let give = |given: Value| asks.next(&ask, Some(Reply::Answers(given)), now);
        assert_eq!(
            give(json!({"0": " A, B ", "1": ""})),
            Next::Answer(json!({"First?": "A, B", "Second?": "You decide."}))
        );
        assert_eq!(
            give(json!({"0": "A"})),
            Next::HandBack,
            "one answer is not there"
        );
        assert_eq!(asks.next(&ask, Some(Reply::HandBack), now), Next::HandBack);
        assert_eq!(
            asks.next(&json!({"tool_name": "Bash"}), None, now),
            Next::HandBack
        );
    }

    #[test]
    fn a_question_about_a_permission_stays_in_the_session() {
        let asks = Asks::default();
        let now = Instant::now();
        asks.page(None, now);
        for text in [
            "Can I push now?",
            "C\u{f3} push kh\u{f4}ng?",
            "Change PRODUCTION data?",
        ] {
            assert_eq!(
                asks.next(&payload(text), None, now),
                Next::HandBack,
                "{text}"
            );
        }
        assert_eq!(
            asks.next(&payload("Which pushbutton?"), None, now),
            Next::Wait
        );
    }
}
