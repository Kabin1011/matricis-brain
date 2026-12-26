//! Close the window of the Claude Code session that started this hook (D-053).
//!
//! Claude Code ends normally when it gets Ctrl+C two times. Then it also ends its Remote Control. A text that the owner did
//! not send, or a dialog, needs one time more. The keys go only to the console of this one process. A different program must
//! send them, because Claude Code can stop its hooks when it ends.

/// Start the program that closes the window. Do nothing if Claude Code is not a parent of this hook.
pub fn close_own() {
    #[cfg(windows)]
    if let Some(claude) = win::parent_claude() {
        use std::os::windows::process::CommandExt;
        if let Ok(program) = std::env::current_exe() {
            let _ = std::process::Command::new(program)
                .args(["close", &claude.to_string()])
                .stdin(std::process::Stdio::null())
                .stdout(std::process::Stdio::null())
                .stderr(std::process::Stdio::null())
                .creation_flags(win::DETACHED_PROCESS)
                .spawn();
        }
    }
}

/// Close the window of a Claude Code process.
pub fn close(process: &str) {
    #[cfg(windows)]
    if let Ok(id) = process.parse() {
        win::close(id);
    }
    #[cfg(not(windows))]
    let _ = process;
}

/// A process: its id, the id of its parent and the name of its program.
pub type Process = (u32, u32, String);

/// Return the nearest parent of a process that is Claude Code. `is_older` tells if the first process started before the second
/// one: Windows can give the id of a parent that ended to a new program.
pub fn claude_above(
    all: &[Process],
    start: u32,
    is_older: impl Fn(u32, u32) -> bool,
) -> Option<u32> {
    let find = |id: u32| all.iter().find(|process| process.0 == id);
    let mut child = find(start)?;
    for _ in 0..16 {
        let parent = find(child.1).filter(|parent| parent.0 != child.0)?;
        if !is_older(parent.0, child.0) {
            return None;
        }
        if parent.2.eq_ignore_ascii_case("claude.exe") {
            return Some(parent.0);
        }
        child = parent;
    }
    None
}

#[cfg(windows)]
mod win {
    use super::Process;
    use std::ffi::c_void;
    use std::time::Duration;

    pub const DETACHED_PROCESS: u32 = 0x8;
    const PAUSE: Duration = Duration::from_millis(300);
    /// Claude Code needs about 2 seconds to end.
    const END_MS: u32 = 15_000;
    const MOST_PRESSES: usize = 4;

    type Handle = *mut c_void;
    const INVALID: Handle = -1_isize as Handle;
    const SYNCHRONIZE: u32 = 0x0010_0000;
    const TERMINATE: u32 = 0x1;
    const QUERY_LIMITED: u32 = 0x1000;

    #[repr(C)]
    struct Entry {
        size: u32,
        usage: u32,
        id: u32,
        heap: usize,
        module: u32,
        threads: u32,
        parent: u32,
        priority: i32,
        flags: u32,
        name: [u16; 260],
    }

    /// `INPUT_RECORD` with a key event.
    #[repr(C)]
    struct Key {
        event: u16,
        down: i32,
        repeat: u16,
        code: u16,
        scan: u16,
        char: u16,
        state: u32,
    }

    #[link(name = "kernel32")]
    extern "system" {
        fn CreateToolhelp32Snapshot(flags: u32, process: u32) -> Handle;
        fn Process32FirstW(snapshot: Handle, entry: *mut Entry) -> i32;
        fn Process32NextW(snapshot: Handle, entry: *mut Entry) -> i32;
        fn OpenProcess(access: u32, inherit: i32, id: u32) -> Handle;
        fn GetProcessTimes(
            process: Handle,
            created: *mut u64,
            ended: *mut u64,
            kernel: *mut u64,
            user: *mut u64,
        ) -> i32;
        fn TerminateProcess(process: Handle, code: u32) -> i32;
        fn WaitForSingleObject(process: Handle, ms: u32) -> u32;
        fn CloseHandle(handle: Handle) -> i32;
        fn FreeConsole() -> i32;
        fn AttachConsole(process: u32) -> i32;
        fn SetConsoleCtrlHandler(handler: *const c_void, add: i32) -> i32;
        fn CreateFileW(
            name: *const u16,
            access: u32,
            share: u32,
            security: *const c_void,
            create: u32,
            flags: u32,
            template: Handle,
        ) -> Handle;
        fn WriteConsoleInputW(input: Handle, keys: *const Key, count: u32, done: *mut u32) -> i32;
    }

    fn processes() -> Vec<Process> {
        const PROCESSES: u32 = 2;
        let mut found = Vec::new();
        // SAFETY: the snapshot is valid until the end of the block, and `entry` has its correct size.
        unsafe {
            let snapshot = CreateToolhelp32Snapshot(PROCESSES, 0);
            if snapshot == INVALID {
                return found;
            }
            let mut entry: Entry = std::mem::zeroed();
            entry.size = std::mem::size_of::<Entry>() as u32;
            let mut more = Process32FirstW(snapshot, &mut entry);
            while more != 0 {
                let end = entry.name.iter().position(|unit| *unit == 0);
                let name = String::from_utf16_lossy(&entry.name[..end.unwrap_or(260)]);
                found.push((entry.id, entry.parent, name));
                more = Process32NextW(snapshot, &mut entry);
            }
            CloseHandle(snapshot);
        }
        found
    }

    fn created(id: u32) -> Option<u64> {
        let (mut start, mut other) = (0, [0; 3]);
        // SAFETY: a FILETIME has the size of a u64, and all pointers are valid for the call.
        unsafe {
            let process = OpenProcess(QUERY_LIMITED, 0, id);
            if process.is_null() {
                return None;
            }
            let [ended, kernel, user] = &mut other;
            let good = GetProcessTimes(process, &mut start, ended, kernel, user);
            CloseHandle(process);
            (good != 0).then_some(start)
        }
    }

    fn is_older(first: u32, second: u32) -> bool {
        matches!((created(first), created(second)), (Some(a), Some(b)) if a <= b)
    }

    pub fn parent_claude() -> Option<u32> {
        super::claude_above(&processes(), std::process::id(), is_older)
    }

    pub fn close(id: u32) {
        // SAFETY: the handle is open until the end, so Windows does not give the id to a different process.
        unsafe {
            let process = OpenProcess(SYNCHRONIZE | TERMINATE, 0, id);
            if process.is_null() {
                return;
            }
            let claude = processes()
                .iter()
                .any(|one| one.0 == id && one.2.eq_ignore_ascii_case("claude.exe"));
            if claude {
                press_ctrl_c(id, process);
                if WaitForSingleObject(process, END_MS) != 0 {
                    // With the exit code 0, the terminal closes the window too.
                    TerminateProcess(process, 0);
                }
            }
            CloseHandle(process);
        }
    }

    unsafe fn press_ctrl_c(id: u32, process: Handle) {
        const KEY_EVENT: u16 = 1;
        const LEFT_CTRL: u32 = 0x8;
        const READ_WRITE: u32 = 0xC000_0000;
        const SHARE_ALL: u32 = 3;
        const OPEN_EXISTING: u32 = 3;
        FreeConsole();
        if AttachConsole(id) == 0 {
            return;
        }
        SetConsoleCtrlHandler(std::ptr::null(), 1); // This program must not stop.
        let name: Vec<u16> = "CONIN$\0".encode_utf16().collect();
        let null = std::ptr::null_mut();
        let input = CreateFileW(
            name.as_ptr(),
            READ_WRITE,
            SHARE_ALL,
            null,
            OPEN_EXISTING,
            0,
            null,
        );
        if input == INVALID {
            return;
        }
        for _ in 0..MOST_PRESSES {
            let key = |down| Key {
                event: KEY_EVENT,
                down,
                repeat: 1,
                code: 0x43,
                scan: 0,
                char: 3,
                state: LEFT_CTRL,
            };
            WriteConsoleInputW(input, [key(1), key(0)].as_ptr(), 2, &mut 0);
            if WaitForSingleObject(process, PAUSE.as_millis() as u32) == 0 {
                break;
            }
        }
        CloseHandle(input);
        FreeConsole(); // The window can close only without this program.
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn finds_only_the_claude_code_that_started_the_hook() {
        let process = |id, parent, name: &str| (id, parent, name.to_owned());
        let all = [
            process(1, 0, "claude.exe"),
            process(2, 1, "explorer.exe"),
            process(3, 2, "Claude.exe"),
            process(4, 3, "bash.exe"),
            process(5, 4, "matricis-hook.exe"),
            process(6, 9, "matricis-hook.exe"),
            process(7, 7, "matricis-hook.exe"),
        ];
        assert_eq!(claude_above(&all, 5, |_, _| true), Some(3));
        assert_eq!(claude_above(&all, 5, |a, _| a != 3), None, "a new program");
        assert_eq!(claude_above(&all, 6, |_, _| true), None);
        assert_eq!(claude_above(&all, 7, |_, _| true), None);
    }
}
