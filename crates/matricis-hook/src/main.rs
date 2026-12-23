//! matricis-hook: reads hook JSON on stdin and forwards it to matricisd.
//! It must fail open: exit 0 and write nothing when the daemon is off or has an error.
use std::io::Write;
use std::panic::{catch_unwind, AssertUnwindSafe};

fn main() {
    // A panic must not write to the terminal or change the exit code.
    std::panic::set_hook(Box::new(|_| {}));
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
