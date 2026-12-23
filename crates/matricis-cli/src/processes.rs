//! Find and stop the programs that run from the installed folder.

use std::path::Path;
use std::process::Command;
use std::time::{Duration, Instant};

/// Return true if two program paths name the same file. The compare ignores case and the slash form.
pub fn same_program_path(a: &str, b: &Path) -> bool {
    let norm = |text: &str| text.replace('/', "\\").to_ascii_lowercase();
    norm(a.trim()) == norm(&b.to_string_lossy())
}

/// Return the ids of the running processes whose program file is `exe`.
/// Other copies of the program (for example in a test folder) are not included.
pub fn running_at(exe: &Path) -> Vec<u32> {
    let Some(name) = exe.file_stem().and_then(|stem| stem.to_str()) else {
        return Vec::new();
    };
    let script = format!(
        "Get-Process -Name '{name}' -ErrorAction SilentlyContinue | ForEach-Object {{ \"$($_.Id)|$($_.Path)\" }}"
    );
    let Ok(output) = Command::new("powershell")
        .args(["-NoProfile", "-NonInteractive", "-Command", &script])
        .output()
    else {
        return Vec::new();
    };
    String::from_utf8_lossy(&output.stdout)
        .lines()
        .filter_map(|line| {
            let (id, path) = line.split_once('|')?;
            same_program_path(path, exe)
                .then(|| id.trim().parse().ok())
                .flatten()
        })
        .collect()
}

/// Wait until no process runs from `exe`. After `wait`, stop the remaining processes by id.
/// Return true when no process runs from `exe` at the end.
pub fn stop_at(exe: &Path, wait: Duration) -> bool {
    let wait_for_exit = |limit: Duration| {
        let deadline = Instant::now() + limit;
        loop {
            let ids = running_at(exe);
            if ids.is_empty() || Instant::now() >= deadline {
                return ids;
            }
            std::thread::sleep(Duration::from_millis(200));
        }
    };
    let left = wait_for_exit(wait);
    for id in &left {
        println!("process {id} did not exit, stop it");
        let _ = Command::new("taskkill")
            .args(["/PID", &id.to_string(), "/F"])
            .output();
    }
    left.is_empty() || wait_for_exit(Duration::from_secs(5)).is_empty()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn program_path_compare_ignores_case_and_slashes() {
        let installed = Path::new(r"C:\Users\A\matricis\bin\matricisd.exe");
        assert!(same_program_path(
            "c:/users/a/matricis/bin/MATRICISD.exe",
            installed
        ));
        assert!(!same_program_path(r"C:\Temp\bin\matricisd.exe", installed));
    }
}
