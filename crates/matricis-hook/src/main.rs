//! matricis-hook: reads hook JSON on stdin and forwards it to matricisd.
//! `matricis-hook claude_code ask` waits until the owner answers the session in the app or in Telegram (D-048, D-051). Its
//! exit code is 2 when it wakes an idle session. The path of Claude Code after `ask` means that the session runs in the
//! background (D-058): when the task is closed, this program stops it. Without the path, the session has a window, and
//! `matricis-hook close ID` closes it (D-053).
//! It must fail open: exit 0 and write nothing when the daemon is off or has an error.
use matricis_hook::Output;
use std::io::Write;
use std::panic::{catch_unwind, AssertUnwindSafe};

/// Wait for the owner, write the decision, and end. No event is lost here, so an error does not go to the log of lost events.
fn ask(tool: Option<&str>, stdin: &[u8], dir: Option<&std::path::Path>) -> ! {
    let now = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH);
    let id = format!(
        "{}-{}",
        std::process::id(),
        now.map_or(0, |time| time.as_nanos())
    );
    let (pause, away) = (matricis_hook::ASK_PAUSE, matricis_hook::DAEMON_AWAY);
    match matricis_hook::wait_for_owner(tool, stdin, dir, &id, pause, away) {
        Some(Output::Decision(text)) => {
            let _ = std::io::stdout().write_all(text.as_bytes());
            let _ = std::io::stdout().flush();
        }
        Some(Output::Wake(text)) => {
            let _ = std::io::stderr().write_all(text.as_bytes());
            std::process::exit(2);
        }
        Some(Output::Close) => match std::env::args().nth(3) {
            Some(claude) => {
                let payload = matricis_hook::parse_payload(stdin);
                matricis_hook::stop_session(&claude, payload["session_id"].as_str());
            }
            None => matricis_hook::window::close_own(),
        },
        None => {}
    }
    std::process::exit(0);
}

fn main() {
    // A panic must not write to the terminal or change the exit code.
    std::panic::set_hook(Box::new(|_| {}));
    if std::env::args().nth(1).as_deref() == Some("close") {
        matricis_hook::window::close(&std::env::args().nth(2).unwrap_or_default());
        return;
    }
    let dir = matricis_hook::config_dir(
        std::env::var("MATRICIS_HOME").ok().as_deref(),
        std::env::var("USERPROFILE").ok().as_deref(),
    );
    let stdin = matricis_hook::read_stdin_capped(std::io::stdin());
    let payload = matricis_hook::parse_payload(&stdin);
    let event = payload
        .get("hook_event_name")
        .and_then(serde_json::Value::as_str);
    let result = catch_unwind(AssertUnwindSafe(|| {
        let tool = std::env::args().nth(1);
        if std::env::args().nth(2).as_deref() == Some("ask") {
            ask(tool.as_deref(), &stdin, dir.as_deref());
        }
        matricis_hook::run(
            tool.as_deref(),
            &stdin,
            dir.as_deref(),
            matricis_hook::TOTAL_BUDGET,
        )
    }));
    match result {
        Ok(Ok(Some(output))) => {
            let mut out = std::io::stdout();
            let _ = out.write_all(output.as_bytes());
            let _ = out.flush();
        }
        Ok(Ok(None)) => {}
        Ok(Err(message)) => matricis_hook::log_failure(dir.as_deref(), event, &message),
        Err(_) => {}
    }
    std::process::exit(0);
}
