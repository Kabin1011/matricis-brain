//! Keep the daemon and the Telegram bot running, and collect the state for the icon and the window.
//!
//! The bot is a Python program (`proto/intake`). The installer copies it beside the programs.
//! The app starts it without a window. The output goes to `bot.log` in the data folder of the bot.
//!
//! The orders of the owner go from the window through this process to the standard input of the bot.
//! There is no HTTP route and no file for them, because each program of the user can use these.
//! The daemon reads some of these orders in the database of the bot. For this, the app makes a key at its start and gives it
//! to both programs through their standard input. The bot signs with it, and the daemon checks the signature (D-051).

use base64::{engine::general_purpose::STANDARD as BASE64, Engine};
use matricis_cli::{daemon, dashboard_url, install};
use serde_json::{json, Value};
use std::fs;
use std::io::{self, Write};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, ExitStatus, Stdio};
use std::sync::mpsc::{Receiver, RecvTimeoutError};
use std::sync::{Mutex, OnceLock};
use std::time::{Duration, Instant};

const TICK: Duration = Duration::from_secs(3);
/// The bot ends with this code when the owner must do something first (`NOT_READY` in intake.py).
const NOT_READY: i32 = 3;
const FIRST_DELAY: Duration = Duration::from_secs(5);
const LONGEST_DELAY: Duration = Duration::from_secs(300);
/// Try again at this interval when the owner must do something first.
const NOT_READY_DELAY: Duration = Duration::from_secs(20);
/// After this time without a stop, the next stop counts as the first one.
const STABLE: Duration = Duration::from_secs(120);
const DAEMON_PAUSE: Duration = Duration::from_secs(15);
const LOG_LIMIT: u64 = 1024 * 1024;
/// Longest text of the owner in one order, in characters.
const LONGEST_NOTE: usize = 20_000;
/// Largest package with the files of a request. The page permits 19 MB of files.
const LARGEST_PACKAGE: usize = 20_000_000;
const LONGEST_ANSWER: usize = 4_000;
/// Questions of one task.
const MOST_ANSWERS: usize = 100;

/// What the icon and the window show.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct State {
    /// Address of the page. `None` while the daemon does not answer.
    pub url: Option<String>,
    /// One line about the first problem.
    pub problem: Option<String>,
    pub waiting: usize,
    /// The bot works on a task now.
    pub busy: bool,
    pub bot_paused: bool,
}

impl State {
    pub fn tooltip(&self) -> String {
        match &self.problem {
            Some(problem) => format!("Matricis: {problem}"),
            None if self.busy => "Matricis: the bot works on a task".into(),
            None if self.waiting == 1 => "Matricis: 1 task waits for you".into(),
            None => format!("Matricis: {} tasks wait for you", self.waiting),
        }
    }
}

pub enum Order {
    PauseBot(bool),
    /// Start the bot again now, for example after a change of its settings.
    RestartBot,
    /// Give one order to the bot. It comes from `page_order`.
    Bot(PageOrder),
    /// Stop the bot and the daemon, and end the supervisor.
    Quit,
}

/// An order of the owner from the page.
#[derive(Debug, PartialEq, Eq)]
pub struct PageOrder {
    pub id: String,
    /// One line of JSON for the bot.
    pub line: String,
    /// The app asks this question in a window of its own before it sends the line.
    pub question: Option<String>,
    /// The ZIP file with the files of a new request. It is too large for the line.
    pub package: Option<Vec<u8>>,
}

/// Return the address of a source or of a page in Notion that the owner opens in the browser. The address comes from
/// a model or from a web page, so only a plain address with https is correct.
pub fn web_link(text: &str) -> Option<&str> {
    let link = text.strip_prefix("open ")?;
    let plain = |b: u8| b.is_ascii_graphic() && !b"\"'<>\\^`{|}".contains(&b);
    (link.starts_with("https://") && link.len() <= 2000 && link.bytes().all(plain)).then_some(link)
}

/// True for the answers of the owner to the questions of a task: the number of each question, and a text.
fn good_answers(answers: &Value) -> bool {
    answers.is_null()
        || answers.as_object().is_some_and(|all| {
            all.len() <= MOST_ANSWERS
                && all.iter().all(|(index, text)| {
                    index.parse::<u8>().is_ok()
                        && text
                            .as_str()
                            .is_some_and(|text| text.chars().count() <= LONGEST_ANSWER)
                })
        })
}

/// True for the id of an item of a session that waits for the owner.
fn good_ask(id: &str) -> bool {
    let plain = |b: u8| b.is_ascii_alphanumeric() || b"_-".contains(&b);
    (1..=100).contains(&id.len()) && id.bytes().all(plain)
}

/// Read a message of the page. Return `None` if it is not an order that the app knows.
pub fn page_order(text: &str) -> Option<PageOrder> {
    let order: Value = serde_json::from_str(text).ok()?;
    let id = order["id"].as_str()?;
    let action = order["do"].as_str()?;
    let provider = order["provider"].as_str().unwrap_or("");
    let number = order["number"].as_i64().unwrap_or(0);
    let task = order["task"].as_str().unwrap_or("");
    let note = order["note"].as_str().unwrap_or("");
    let repo = order["repo"].as_str().unwrap_or("");
    // An errand is work without code: "research" on the web, or a change in "notion".
    let kind = order["kind"].as_str().unwrap_or("");
    let about_repo = matches!(action, "hide" | "show") || (action == "read" && kind.is_empty());
    let about_errand = matches!(
        action,
        "errand" | "write" | "refuse" | "again" | "totask" | "tonotion"
    );
    let prefixes: &[&str] = if about_errand { &["R-", "N-"] } else { &["T-"] };
    // What the owner decided about an item of a session. `ask` is the id of the item.
    let about_ask = matches!(action, "reply" | "allow" | "deny" | "say");
    let ask = order["ask"].as_str().unwrap_or("");
    let known_task = prefixes
        .iter()
        .find_map(|prefix| task.strip_prefix(prefix))
        .is_some_and(|digits| !digits.is_empty() && digits.bytes().all(|b| b.is_ascii_digit()));
    let package = match order["package"].as_str() {
        None => None,
        Some(text) if action == "add" && text.len() / 4 * 3 <= LARGEST_PACKAGE => {
            Some(BASE64.decode(text).ok()?)
        }
        Some(_) => return None,
    };
    let question = match action {
        action if action.starts_with("agent_") => {
            if !matches!(provider, "codex" | "claude") || number <= 0 {
                return None;
            }
            match action {
                "agent_approve" | "agent_change" if good_ask(ask) && (action == "agent_approve" || !note.trim().is_empty()) =>
                    Some(format!("Allow {provider} to edit files for {task}?\n\nThe agent can change files in the repository during Work. Codex can also run local commands.")),
                "agent_plan" => Some(format!("Start {task} with {provider}?\n\nNo agent changes a file before you approve a plan. The agents receive task details and recent conversation context. This replaces any idle background session for this task.")),
                "agent_chat" if !note.trim().is_empty() => None,
                "agent_stop" if good_ask(ask) => None,
                "agent_review" | "agent_reopen" => None,
                _ => return None,
            }
        }
        "open" => Some(format!(
            "Start or resume {task} in Claude Code?\n\nThe session runs in the background in your repository. A new session asks you to approve the plan before it changes files. You can answer in Matricis or Telegram."
        )),
        "write" => Some(format!(
            "Do you want to write the changes of {task} to Notion?\n\nThe page shows each change. The bot writes these changes only."
        )),
        // The note has the ids of the tasks that go into this one. The owner can split them again.
        "combine" if !note.trim().is_empty() => None,
        "revise" if !note.trim().is_empty() && good_ask(ask) => Some(format!(
            "Return {task} to Work?\n\nClaude Code can change files in the approved session. If it needs a new session, it will ask you to approve a new plan."
        )),
        "reject" | "done" | "check" | "join" | "split" | "correct" => None,
        "errand" | "refuse" | "again" | "totask" | "tonotion" => None,
        // The bot refuses "go" for a session and for a change in Notion. They need the questions above.
        "go" => None,
        "add" | "read" | "clear" | "move" | "hide" | "show" => None,
        // A question to Claude. The answer changes nothing.
        "ask" if !note.trim().is_empty() => None,
        // One reply that the bot puts below the open questions. The tasks change only after "answer_all".
        "match" if !note.trim().is_empty() => None,
        "answer_all" if order["answers"].as_object().is_some_and(|all| !all.is_empty()) => None,
        "reply" if order["answers"].as_object().is_some_and(|all| !all.is_empty()) => None,
        "allow" | "deny" => None,
        "say" if !note.trim().is_empty() => None,
        _ => return None,
    };
    if id.is_empty()
        || id.len() > 40
        || !id.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'-')
        || note.chars().count() > LONGEST_NOTE
        || (about_ask && !good_ask(ask))
        || (!(about_repo
            || matches!(
                action,
                "add" | "read" | "clear" | "go" | "ask" | "match" | "answer_all"
            ))
            && !known_task)
        || !matches!(kind, "" | "research" | "notion")
        || (about_repo && repo.is_empty())
        || !good_answers(&order["answers"])
        // The text of each question that the owner answered. The bot compares it with the present question.
        || !good_answers(&order["asked"])
        || repo.len() > 30
        || !repo
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b"_.-".contains(&b))
    {
        return None;
    }
    let mut line = json!({"id": id, "do": action, "number": number, "task": task, "note": note, "repo": repo, "kind": kind, "ask": ask, "answers": order["answers"], "asked": order["asked"], "package": package.is_some()});
    if action.starts_with("agent_") {
        line["provider"] = json!(provider);
    }
    Some(PageOrder {
        id: id.to_owned(),
        line: line.to_string(),
        question,
        package,
    })
}

/// Find the first problem in the replies of the daemon.
pub fn problem(tasks: &Value, page: &Value, paused: bool) -> Option<String> {
    let bot = &tasks["bot"];
    let error = bot["error"].as_str().unwrap_or("");
    if bot["state"] == "stopped" && !paused {
        return Some(if error.is_empty() {
            "the bot does not run".into()
        } else {
            error.to_owned()
        });
    }
    if bot["state"] == "running" && !error.is_empty() {
        return Some(error.to_owned());
    }
    if page["recording"]["missing"] == true {
        return Some("session events are missing".into());
    }
    match page["overlaps"].as_array().map_or(0, Vec::len) {
        0 => None,
        _ => Some("two sessions edit the same files".into()),
    }
}

/// The Telegram bot as a child process.
pub struct Bot {
    script: PathBuf,
    data: PathBuf,
    child: Option<(Child, Instant)>,
    next_start: Instant,
    delay: Duration,
    group: process::Group,
    /// The first order for each new bot: how it talks to the daemon.
    link: Option<String>,
}

impl Bot {
    pub fn new(script: PathBuf, data: PathBuf) -> Self {
        Self {
            script,
            data,
            child: None,
            next_start: Instant::now(),
            delay: FIRST_DELAY,
            group: process::Group::new(),
            link: None,
        }
    }

    /// Start the bot if it does not run and the pause is over.
    pub fn tick(&mut self, now: Instant) {
        if let Some((child, started)) = &mut self.child {
            let Ok(Some(status)) = child.try_wait() else {
                return;
            };
            if now.duration_since(*started) > STABLE {
                self.delay = FIRST_DELAY;
            }
            self.child = None;
            self.plan_restart(now, status);
        }
        if now < self.next_start || !self.data.join("bot.json").is_file() || !self.script.is_file()
        {
            return;
        }
        match self.spawn() {
            Ok(child) => {
                self.child = Some((child, now));
                if let Some(link) = self.link.clone() {
                    self.give(&link);
                }
            }
            Err(error) => {
                self.log(&format!(
                    "Cannot start Python: {error}. Install Python 3 from python.org."
                ));
                self.next_start = now + LONGEST_DELAY;
            }
        }
    }

    /// Give one order to the bot. If the bot does not run, the order is lost, and the page shows no result.
    pub fn give(&mut self, line: &str) {
        let input = self
            .child
            .as_mut()
            .and_then(|(child, _)| child.stdin.as_mut());
        let sent = input.is_some_and(|input| writeln!(input, "{line}").is_ok());
        if !sent {
            self.log("The bot does not run, so it did not get an order of the app.");
        }
    }

    /// Give one order of the page to the bot. The files of a request go in a file that the bot reads and deletes.
    /// A different program can also write there, but only the line in the pipe starts work, and this work is a draft.
    fn give_order(&mut self, order: &PageOrder) {
        if let (Some(package), Some(_)) = (&order.package, &self.child) {
            let folder = self.data.join("packages");
            let path = folder.join(format!("{}.zip", order.id));
            if let Err(error) = fs::create_dir_all(&folder).and_then(|()| fs::write(path, package))
            {
                // Without the file, the bot tells the owner that the files did not arrive.
                self.log(&format!("Cannot write the files of a request: {error}"));
            }
        }
        self.give(&order.line);
    }

    fn plan_restart(&mut self, now: Instant, status: ExitStatus) {
        if status.code() == Some(NOT_READY) {
            self.next_start = now + NOT_READY_DELAY;
            return;
        }
        self.log(&format!(
            "The bot stopped ({status}). Next start in {} s.",
            self.delay.as_secs()
        ));
        self.next_start = now + self.delay;
        self.delay = (self.delay * 2).min(LONGEST_DELAY);
    }

    fn spawn(&self) -> io::Result<Child> {
        let mut last = io::Error::from(io::ErrorKind::NotFound);
        for (program, first) in [("python", None), ("py", Some("-3")), ("python3", None)] {
            let mut command = Command::new(program);
            command
                .args(first)
                // Isolated mode: the folder and the variables of the user cannot change the imports.
                .args(["-I", "-B", "-u", "-X", "utf8"])
                .arg(&self.script)
                .arg("--data")
                .arg(&self.data)
                .arg("service")
                .current_dir(&self.data)
                .stdin(Stdio::piped())
                .stdout(self.log_file()?)
                .stderr(self.log_file()?);
            process::hide_window(&mut command);
            match command.spawn() {
                Ok(child) => {
                    self.group.add(&child);
                    return Ok(child);
                }
                Err(error) if error.kind() == io::ErrorKind::NotFound => last = error,
                Err(error) => return Err(error),
            }
        }
        Err(last)
    }

    fn log_path(&self) -> PathBuf {
        self.data.join("bot.log")
    }

    fn log_file(&self) -> io::Result<fs::File> {
        log_file(&self.log_path())
    }

    fn log(&self, text: &str) {
        if let Ok(mut file) = self.log_file() {
            let _ = writeln!(file, "{text}");
        }
    }

    /// Stop the bot and all programs that it started.
    pub fn stop(&mut self) {
        if let Some((mut child, _)) = self.child.take() {
            self.group.end();
            let _ = child.kill();
            let _ = child.wait();
            self.group = process::Group::new();
        }
        self.next_start = Instant::now();
        self.delay = FIRST_DELAY;
    }
}

pub fn daemon_exe() -> Option<PathBuf> {
    let bin = install::Paths::from_env().ok().map(|paths| paths.bin_dir);
    daemon::find_daemon_exe(own_dir().as_deref(), bin.as_deref())
}

pub fn own_dir() -> Option<PathBuf> {
    std::env::current_exe().ok()?.parent().map(PathBuf::from)
}

/// Return the program file and the data folder of the bot.
pub fn bot_paths(config_dir: &Path) -> Option<(PathBuf, PathBuf)> {
    let script = own_dir()?.join("intake").join("intake.py");
    Some((script, matricisd::config::read_intake_dir(config_dir)?))
}

fn daemon_problem(target: &daemon::Target, health: &Value) -> Option<String> {
    let local = target
        .token()
        .ok()
        .map(|token| daemon::token_fingerprint(&token));
    let remote = health["token_fingerprint"].as_str();
    daemon::token_mismatch(local.as_deref(), remote)
        .then(|| "another copy of the daemon runs. Restart the computer".into())
}

fn read_state(target: &daemon::Target, paused: bool) -> State {
    let mut state = State {
        bot_paused: paused,
        ..State::default()
    };
    let Ok(health) = target.health() else {
        state.problem = Some("starts".into());
        return state;
    };
    state.url = target
        .token()
        .ok()
        .map(|token| dashboard_url(target.port, &token));
    state.problem = daemon_problem(target, &health);
    if state.problem.is_some() {
        return state;
    }
    let get = |path| target.call("GET", path, None, daemon::SHORT_TIMEOUT);
    match (get("/v0/ui/tasks"), get("/v0/ui/state")) {
        (Ok(tasks), Ok(page)) => {
            state.waiting = tasks["tasks"].as_array().map_or(0, |tasks| {
                tasks.iter().filter(|t| t["column"] == "waiting").count()
            });
            state.busy = matricis_cli::setup::busy(&tasks);
            state.problem = problem(&tasks, &page, paused);
        }
        (Err(error), _) | (_, Err(error)) => state.problem = Some(error),
    }
    state
}

/// The app has no console, so a crash is not visible. Write its reason to `app.log`.
pub fn log_panics() {
    let usual = std::panic::take_hook();
    std::panic::set_hook(Box::new(move |info| {
        if let Ok(target) = daemon::Target::from_env() {
            let line = format!(
                "{} version {}: {info}",
                chrono::Local::now().to_rfc3339(),
                matricis_core::VERSION
            );
            let _ =
                log_file(&target.dir.join("app.log")).and_then(|mut file| writeln!(file, "{line}"));
        }
        usual(info);
    }));
}

/// Open a log file to add lines. A large file gets the name `.old.log`.
fn log_file(path: &Path) -> io::Result<fs::File> {
    if fs::metadata(path).is_ok_and(|file| file.len() > LOG_LIMIT) {
        let _ = fs::rename(path, path.with_extension("old.log"));
    }
    fs::OpenOptions::new().create(true).append(true).open(path)
}

/// Keep `run` alive. After a crash, the drop of the bot ends its processes, and `run` starts again.
pub fn run_always(orders: &Receiver<Order>, shared: &Mutex<State>) {
    let call = || run(orders, shared);
    while std::panic::catch_unwind(std::panic::AssertUnwindSafe(call)).is_err() {
        shared.lock().unwrap_or_else(|e| e.into_inner()).problem =
            Some("a part of the app starts again after an error".into());
        std::thread::sleep(FIRST_DELAY);
    }
}

/// Return the key that signs the orders of the owner. It is new at each start of the app, and it is never in a file.
fn order_key() -> &'static str {
    static KEY: OnceLock<String> = OnceLock::new();
    KEY.get_or_init(|| matricisd::config::new_token().unwrap_or_default())
}

/// Return the first order for the bot: the address and the token of the daemon, and the key.
fn link(target: &daemon::Target, key: &str) -> Option<String> {
    let url = format!("http://127.0.0.1:{}", target.port);
    let token = target.token().ok()?;
    Some(json!({"do": "link", "url": url, "token": token, "key": key}).to_string())
}

/// Run until the order `Quit`. Put each new state in `shared`.
fn run(orders: &Receiver<Order>, shared: &Mutex<State>) {
    let Ok(target) = daemon::Target::from_env() else {
        return;
    };
    let mut bot = bot_paths(&target.dir).map(|(script, data)| Bot::new(script, data));
    let (mut paused, mut last_start, mut last_restart) = (false, None::<Instant>, None);
    let key = order_key();
    let start = |target: &daemon::Target| {
        daemon::start_with_key(target, daemon_exe(), Some(key));
    };
    loop {
        match target.health() {
            // A hook handler that does not end blocks the daemon.
            Ok(health) => {
                let known = health["order_key"] == daemon::token_fingerprint(key);
                // The installer or a command started this daemon, so it does not have the key.
                if !known && last_start.is_none_or(|at| at.elapsed() > DAEMON_PAUSE) {
                    last_start = Some(Instant::now());
                    daemon::stop(&target);
                    start(&target);
                } else {
                    let exe = daemon_exe();
                    daemon::restart_if_stuck(&target, &health, exe, &mut last_restart, Some(key));
                }
            }
            Err(_) if last_start.is_none_or(|at| at.elapsed() > DAEMON_PAUSE) => {
                last_start = Some(Instant::now());
                start(&target);
            }
            Err(_) => {}
        }
        if let Some(bot) = bot.as_mut().filter(|_| !paused) {
            // The daemon makes the token at its first start, so the bot can need a later try.
            if bot.link.is_none() {
                bot.link = link(&target, key);
                if let Some(link) = bot.link.clone().filter(|_| bot.child.is_some()) {
                    bot.give(&link);
                }
            }
            bot.tick(Instant::now());
        }
        let state = read_state(&target, paused);
        *shared.lock().unwrap_or_else(|e| e.into_inner()) = state;
        match orders.recv_timeout(TICK) {
            Ok(Order::PauseBot(pause)) => {
                paused = pause;
                if let Some(bot) = bot.as_mut().filter(|_| pause) {
                    bot.stop();
                }
            }
            Ok(Order::RestartBot) => {
                if let Some(bot) = &mut bot {
                    bot.stop();
                }
            }
            Ok(Order::Bot(order)) => {
                if let Some(bot) = &mut bot {
                    bot.give_order(&order);
                }
            }
            Ok(Order::Quit) | Err(RecvTimeoutError::Disconnected) => break,
            Err(RecvTimeoutError::Timeout) => {}
        }
    }
    if let Some(bot) = &mut bot {
        bot.stop();
    }
    daemon::stop(&target);
}

/// Windows ends all processes of a group when the app ends, also after a crash of the app.
/// Two copies of the bot would disturb each other.
#[cfg(windows)]
pub mod process {
    use std::ffi::c_void;
    use std::os::windows::io::AsRawHandle;
    use std::os::windows::process::CommandExt;
    use std::process::{Child, Command};

    #[repr(C)]
    #[derive(Default)]
    struct Limits {
        process_time: i64,
        job_time: i64,
        flags: u32,
        min_set: usize,
        max_set: usize,
        active: u32,
        affinity: usize,
        priority: u32,
        scheduling: u32,
        io: [u64; 6],
        memory: [usize; 4],
    }

    #[link(name = "kernel32")]
    extern "system" {
        fn CreateJobObjectW(attributes: *const c_void, name: *const u16) -> *mut c_void;
        fn SetInformationJobObject(
            job: *mut c_void,
            class: i32,
            info: *const c_void,
            size: u32,
        ) -> i32;
        fn AssignProcessToJobObject(job: *mut c_void, process: *mut c_void) -> i32;
        fn TerminateJobObject(job: *mut c_void, code: u32) -> i32;
        fn CloseHandle(handle: *mut c_void) -> i32;
    }
    const EXTENDED_LIMITS: i32 = 9;
    const KILL_ON_CLOSE: u32 = 0x2000;
    /// A window of Claude Code leaves the group (`_start` in handoff.py), so it stays when the app ends.
    const BREAKAWAY_OK: u32 = 0x0800;
    const CREATE_NO_WINDOW: u32 = 0x0800_0000;

    pub struct Group(*mut c_void);

    // SAFETY: a job handle has no thread affinity.
    unsafe impl Send for Group {}

    impl Group {
        pub fn new() -> Self {
            let limits = Limits {
                flags: KILL_ON_CLOSE | BREAKAWAY_OK,
                ..Limits::default()
            };
            // SAFETY: the structure lives during the call and has the layout of
            // JOBOBJECT_EXTENDED_LIMIT_INFORMATION. A null handle makes the calls fail.
            unsafe {
                let job = CreateJobObjectW(std::ptr::null(), std::ptr::null());
                SetInformationJobObject(
                    job,
                    EXTENDED_LIMITS,
                    (&raw const limits).cast(),
                    size_of::<Limits>() as u32,
                );
                Self(job)
            }
        }

        pub fn add(&self, child: &Child) {
            // SAFETY: both handles are open.
            unsafe { AssignProcessToJobObject(self.0, child.as_raw_handle().cast()) };
        }

        pub fn end(&self) {
            // SAFETY: the handle is open until the drop.
            unsafe { TerminateJobObject(self.0, 1) };
        }
    }

    impl Drop for Group {
        fn drop(&mut self) {
            // SAFETY: the handle is ours, and nobody uses it after the drop.
            unsafe { CloseHandle(self.0) };
        }
    }

    /// The programs that the bot starts use the same hidden console, so no window appears.
    pub fn hide_window(command: &mut Command) {
        command.creation_flags(CREATE_NO_WINDOW);
    }
}

#[cfg(not(windows))]
pub mod process {
    use std::process::{Child, Command};

    /// The app runs only on Windows. The tests of the supervisor need this form.
    pub struct Group;

    impl Group {
        pub fn new() -> Self {
            Self
        }
        pub fn add(&self, _child: &Child) {}
        pub fn end(&self) {}
    }

    pub fn hide_window(_command: &mut Command) {}
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn bot(name: &str, script: &str) -> Bot {
        let data = std::env::temp_dir().join(format!("matricis-app-{name}-{}", std::process::id()));
        let _ = fs::remove_dir_all(&data);
        fs::create_dir_all(&data).unwrap();
        fs::write(data.join("intake.py"), script).unwrap();
        Bot::new(data.join("intake.py"), data)
    }

    fn wait(bot: &mut Bot) -> String {
        bot.child.as_mut().unwrap().0.wait().unwrap();
        fs::read_to_string(bot.log_path()).unwrap()
    }

    #[test]
    fn bot_needs_settings_and_starts_again_after_a_pause() {
        let mut bot = bot("restart", "import sys; print(sys.argv[1:]); sys.exit(1)");
        let start = Instant::now();
        bot.tick(start);
        assert!(bot.child.is_none(), "no bot.json");

        fs::write(bot.data.join("bot.json"), "{}").unwrap();
        bot.tick(start);
        let log = wait(&mut bot);
        assert!(log.contains("--data") && log.contains("service"), "{log}");
        bot.tick(start);
        assert!(bot.child.is_none(), "the bot waits before the next start");
        bot.tick(start + FIRST_DELAY);
        assert!(bot.child.is_some());
        wait(&mut bot);
        bot.tick(start + FIRST_DELAY);
        assert_eq!(bot.next_start, start + FIRST_DELAY * 3, "a longer pause");
        fs::remove_dir_all(&bot.data).unwrap();
    }

    #[test]
    fn missing_setup_gives_short_equal_pauses() {
        let mut bot = bot("setup", "import sys; sys.exit(3)");
        fs::write(bot.data.join("bot.json"), "{}").unwrap();
        let start = Instant::now();
        bot.tick(start);
        wait(&mut bot);
        bot.tick(start);
        assert_eq!(bot.next_start, start + NOT_READY_DELAY);
        assert_eq!(bot.delay, FIRST_DELAY);
        fs::remove_dir_all(&bot.data).unwrap();
    }

    #[test]
    fn stop_ends_the_process() {
        let mut bot = bot("stop", "import time; time.sleep(60)");
        fs::write(bot.data.join("bot.json"), "{}").unwrap();
        let start = Instant::now();
        bot.tick(start);
        bot.stop();
        assert!(bot.child.is_none());
        assert!(start.elapsed() < Duration::from_secs(30));
        fs::remove_dir_all(&bot.data).unwrap();
    }

    #[test]
    fn the_bot_gets_the_orders_in_its_input() {
        let mut bot = bot("order", "print('got', input())");
        fs::write(bot.data.join("bot.json"), "{}").unwrap();
        bot.give("too early");
        bot.tick(Instant::now());
        let order = page_order(
            &json!({"id": "a-1", "do": "correct", "number": 2, "task": "T-0002", "note": "gi\u{1edd}\nline 2"})
                .to_string(),
        )
        .unwrap();
        assert_eq!(order.question, None);
        bot.give(&order.line);
        let log = wait(&mut bot);
        let line = log
            .lines()
            .find_map(|line| line.strip_prefix("got "))
            .unwrap();
        let seen: Value = serde_json::from_str(line).unwrap();
        assert_eq!(seen["note"], "gi\u{1edd}\nline 2");
        assert!(
            log.contains("did not get an order") && !log.contains("too early"),
            "{log}"
        );
        fs::remove_dir_all(&bot.data).unwrap();
    }

    #[test]
    fn the_files_of_a_request_go_in_a_file_for_the_bot() {
        let order = |action: &str, package: &str| {
            page_order(
                &json!({"id": "a-1", "do": action, "note": "x", "package": package}).to_string(),
            )
        };
        assert_eq!(order("ask", "UEs="), None);
        assert_eq!(order("add", "not base64"), None);
        assert_eq!(order("add", &"A".repeat(LARGEST_PACKAGE / 3 * 4 + 8)), None);
        let order = order("add", "UEs=").unwrap();
        assert!(order.line.contains("\"package\":true") && !order.line.contains("UEs="));
        let mut bot = bot("package", "input()");
        let path = bot.data.join("packages").join("a-1.zip");
        fs::write(bot.data.join("bot.json"), "{}").unwrap();
        bot.give_order(&order);
        assert!(!path.exists(), "no bot reads and deletes this file");
        bot.tick(Instant::now());
        bot.give_order(&order);
        assert_eq!(fs::read(path).unwrap(), b"PK");
        wait(&mut bot);
        fs::remove_dir_all(&bot.data).unwrap();
    }

    #[test]
    fn the_agent_requires_a_known_provider_and_an_approval() {
        let order = |action: &str, provider: &str, ask: &str| {
            page_order(&json!({
            "id":"a","do":action,"provider":provider,"ask":ask,"number":1,"task":"T-0001","note":"Hello"
        }).to_string())
        };
        assert!(order("agent_approve", "claude", "").is_none());
        assert!(order("agent_chat", "unknown", "").is_none());
        assert!(order("agent_approve", "codex", "4")
            .unwrap()
            .question
            .is_some());
        assert!(order("agent_chat", "claude", "")
            .unwrap()
            .line
            .contains("claude"));
    }

    #[test]
    fn a_change_request_needs_a_check_and_a_note() {
        let order = |ask: &str, note: &str| {
            page_order(
                &json!({"id":"k","do":"revise","number":3,"task":"T-0003","ask":ask,"note":note})
                    .to_string(),
            )
        };
        assert!(order("", "Fix the date").is_none());
        assert!(order("check-1", " ").is_none());
        let request = order("check-1", "Fix the date").unwrap();
        assert!(request.question.unwrap().contains("T-0003"));
        assert!(request.line.contains("check-1"));
    }

    #[test]
    fn a_session_and_a_change_in_notion_need_a_second_answer() {
        let order = |action: &str, task: &str, id: &str| {
            page_order(&json!({"id": id, "do": action, "number": 3, "task": task}).to_string())
        };
        for (action, task) in [("open", "T-0002"), ("write", "N-0002")] {
            let question = order(action, task, "a").unwrap().question.unwrap();
            assert!(question.contains(task), "{question}");
        }
        assert_eq!(order("again", "R-0002", "a").unwrap().question, None);
        assert_eq!(order("done", "T-0002", "a").unwrap().question, None);
        assert_eq!(order("combine", "T-0002", "a"), None, "no task to combine");
        let both =
            json!({"id": "a", "do": "combine", "number": 3, "task": "T-0002", "note": "T-0003"});
        assert_eq!(page_order(&both.to_string()).unwrap().question, None);
        assert_eq!(order("check", "T-0002", "a").unwrap().question, None);
        assert!(order("check", "R-0002", "a").is_none());
        for (action, task, id) in [
            ("forever", "T-0002", "a"),
            ("build", "T-0002", "a"),
            ("open", "T-0002 and all others", "a"),
            ("open", "", "a"),
            ("open", "N-0002", "a"),
            ("write", "T-0002", "a"),
            ("done", "T-0002", "a');x('"),
        ] {
            assert_eq!(order(action, task, id), None, "{action} {task} {id}");
        }
        assert_eq!(page_order("x"), None);
        let read =
            |repo: &str| page_order(&json!({"id": "a", "do": "read", "repo": repo}).to_string());
        assert!(read("web").unwrap().line.contains("\"repo\":\"web\""));
        assert_eq!(read("a b"), None);
        assert_eq!(read(""), None);
        let kind =
            |kind: &str| page_order(&json!({"id": "a", "do": "read", "kind": kind}).to_string());
        assert!(kind("notion").unwrap().line.contains("\"kind\":\"notion\""));
        assert_eq!(kind("all"), None);
        assert_eq!(kind("large"), None);
        let long = json!({"id": "a", "do": "add", "note": "x".repeat(LONGEST_NOTE + 1)});
        assert_eq!(page_order(&long.to_string()), None);
    }

    #[test]
    fn a_question_to_claude_and_answers_need_no_dialog() {
        let ask =
            |note: &str| page_order(&json!({"id": "a", "do": "ask", "note": note}).to_string());
        let order = ask("What stops T-0002?").unwrap();
        assert_eq!(order.question, None);
        assert!(order.line.contains("What stops T-0002?"));
        assert_eq!(ask("  "), None);
        let answer = |answers: Value| {
            page_order(
                &json!({"id": "a", "do": "correct", "number": 2, "task": "T-0002", "answers": answers})
                    .to_string(),
            )
        };
        let line = answer(json!({"0": "Yes", "2": ""})).unwrap().line;
        let seen: Value = serde_json::from_str(&line).unwrap();
        assert_eq!(seen["answers"], json!({"0": "Yes", "2": ""}));
        let page = |action: &str, note: &str, answers: Value| {
            let order = json!({"id": "a", "do": action, "note": note, "answers": answers});
            page_order(&order.to_string()).map(|order| order.question)
        };
        assert_eq!(page("answer_all", "plan", json!({"3": "Yes"})), Some(None));
        assert_eq!(page("answer_all", "", json!({})), None);
        let order = json!({"id": "a", "do": "answer_all", "answers": {"3": "Yes"}, "asked": {"3": "Is it new?"}});
        let line = page_order(&order.to_string()).unwrap().line;
        let seen: Value = serde_json::from_str(&line).unwrap();
        assert_eq!(seen["asked"], json!({"3": "Is it new?"}));
        assert_eq!(page("match", "1a, 2b", Value::Null), Some(None));

        let ask = |action: &str, task: &str, ask: &str, note: &str, answers: Value| {
            let order = json!({"id": "a", "do": action, "task": task, "ask": ask, "note": note, "answers": answers});
            page_order(&order.to_string()).map(|order| order.question)
        };
        let yes = json!({"0": "UTC"});
        assert_eq!(ask("reply", "T-0002", "1-2", "", yes.clone()), Some(None));
        assert_eq!(ask("reply", "T-0002", "1-2", "", json!({})), None);
        assert_eq!(ask("reply", "T-0002", "", "", yes.clone()), None);
        assert_eq!(ask("reply", "T-0002", "a b", "", yes.clone()), None);
        assert_eq!(ask("reply", "", "1-2", "", yes), None);
        for (action, note, good) in [
            ("allow", "", true),
            ("deny", "", true),
            ("deny", "Change b", true),
            ("say", "Push it", true),
            ("say", " ", false),
            ("hand_back", "", false),
        ] {
            let order = ask(action, "T-0002", "1-2", note, Value::Null);
            assert_eq!(order.is_some(), good, "{action} {note}");
        }
        assert_eq!(page("match", " ", Value::Null), None);
        for wrong in [
            json!(["a"]),
            json!({"x": "a"}),
            json!({"0": 1}),
            json!({"0": "x".repeat(LONGEST_ANSWER + 1)}),
        ] {
            assert_eq!(answer(wrong), None);
        }
    }

    #[test]
    fn the_page_opens_web_addresses_only() {
        let link = "https://www.notion.so/a?b=c&d=%20";
        assert_eq!(web_link(&format!("open {link}")), Some(link));
        for text in [
            "open http://a.example",
            "open C:\\Windows\\notepad.exe",
            "open file:///c:/a",
            "open https://a.example/ --x",
            "open https://a.example/\"b",
            link,
        ] {
            assert_eq!(web_link(text), None, "{text}");
        }
    }

    #[test]
    fn the_first_problem_is_shown() {
        let tasks = |state: &str, error: &str| json!({"bot": {"state": state, "error": error}});
        let page = |missing: bool, overlaps: Value| json!({"recording": {"missing": missing}, "overlaps": overlaps});
        let good = page(false, json!([]));
        assert_eq!(problem(&tasks("running", ""), &good, false), None);
        assert_eq!(problem(&tasks("not_set_up", ""), &good, false), None);
        assert_eq!(problem(&tasks("stopped", ""), &good, true), None);
        let text = |tasks: Value, page: &Value| problem(&tasks, page, false).unwrap();
        assert_eq!(text(tasks("stopped", ""), &good), "the bot does not run");
        assert_eq!(text(tasks("running", "409"), &good), "409");
        assert!(text(tasks("running", ""), &page(true, json!([]))).contains("missing"));
        assert!(text(tasks("running", ""), &page(false, json!([{}]))).contains("same files"));
    }

    #[test]
    fn tooltip_counts_the_tasks() {
        let mut state = State {
            waiting: 1,
            ..State::default()
        };
        assert_eq!(state.tooltip(), "Matricis: 1 task waits for you");
        state.problem = Some("starts".into());
        assert_eq!(state.tooltip(), "Matricis: starts");
    }
}
