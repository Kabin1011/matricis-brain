//! Configuration of the daemon: folder, port and token.
//!
//! Rules:
//! - `MATRICIS_HOME` overrides the folder. The default is `%APPDATA%\matricis`.
//! - `config.toml` holds the line `port = N`. The default port is 47700.
//! - `config.toml` can hold the line `git_timeout_ms = N` (20 to 2000). The default is 150.
//!   It is the time limit of one git call in the shell-write detection.
//! - The token file holds 64 lower-case hex characters. The daemon creates it at first start.

use std::fs;
use std::io::{self, Write};
use std::path::{Path, PathBuf};
use std::time::Duration;

/// Port that the daemon uses when `config.toml` gives no valid port.
pub const DEFAULT_PORT: u16 = 47700;
/// Number of random bytes in the token.
pub const TOKEN_BYTES: usize = 32;

/// Find the configuration folder. `MATRICIS_HOME` has priority.
pub fn config_dir(matricis_home: Option<&str>, appdata: Option<&str>) -> Option<PathBuf> {
    if let Some(home) = matricis_home.filter(|value| !value.is_empty()) {
        return Some(PathBuf::from(home));
    }
    appdata
        .filter(|value| !value.is_empty())
        .map(|value| Path::new(value).join("matricis"))
}

/// Find the configuration folder from the process environment.
pub fn config_dir_from_env() -> Option<PathBuf> {
    config_dir(
        std::env::var("MATRICIS_HOME").ok().as_deref(),
        std::env::var("APPDATA").ok().as_deref(),
    )
}

/// Read the port from the text of `config.toml`. Return the default if no valid line exists.
pub fn parse_port(text: &str) -> u16 {
    for line in text.lines() {
        let line = line.split('#').next().unwrap_or("").trim();
        if let Some((key, value)) = line.split_once('=') {
            if key.trim() == "port" {
                if let Ok(port) = value.trim().parse::<u16>() {
                    if port != 0 {
                        return port;
                    }
                }
            }
        }
    }
    DEFAULT_PORT
}

/// Read the port from `config.toml` in the folder. A missing file gives the default port.
pub fn read_port(dir: &Path) -> u16 {
    fs::read_to_string(dir.join("config.toml"))
        .map(|text| parse_port(&text))
        .unwrap_or(DEFAULT_PORT)
}

/// Smallest and largest value of `git_timeout_ms`.
pub const MIN_GIT_TIMEOUT_MS: u64 = 20;
pub const MAX_GIT_TIMEOUT_MS: u64 = 2000;

/// Read `git_timeout_ms` from the text of `config.toml`. Return `None` if no valid line exists.
pub fn parse_git_timeout_ms(text: &str) -> Option<u64> {
    for line in text.lines() {
        let line = line.split('#').next().unwrap_or("").trim();
        if let Some((key, value)) = line.split_once('=') {
            if key.trim() == "git_timeout_ms" {
                if let Ok(ms) = value.trim().parse::<u64>() {
                    if (MIN_GIT_TIMEOUT_MS..=MAX_GIT_TIMEOUT_MS).contains(&ms) {
                        return Some(ms);
                    }
                }
            }
        }
    }
    None
}

/// Read the time limit of one git call. A missing file or line gives the default.
pub fn read_git_timeout(dir: &Path) -> Duration {
    fs::read_to_string(dir.join("config.toml"))
        .ok()
        .and_then(|text| parse_git_timeout_ms(&text))
        .map(Duration::from_millis)
        .unwrap_or(crate::shellwrite::GIT_TIMEOUT)
}

/// Write bytes as lower-case hex text.
pub fn to_hex(bytes: &[u8]) -> String {
    const DIGITS: &[u8; 16] = b"0123456789abcdef";
    let mut out = String::with_capacity(bytes.len() * 2);
    for byte in bytes {
        out.push(DIGITS[(byte >> 4) as usize] as char);
        out.push(DIGITS[(byte & 15) as usize] as char);
    }
    out
}

/// Return true if the text is a valid token: 64 lower-case hex characters.
pub fn is_valid_token(text: &str) -> bool {
    text.len() == TOKEN_BYTES * 2 && text.bytes().all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'))
}

/// Make a new random token.
pub fn new_token() -> io::Result<String> {
    let mut bytes = [0u8; TOKEN_BYTES];
    getrandom::fill(&mut bytes).map_err(|e| io::Error::other(format!("random source: {e}")))?;
    Ok(to_hex(&bytes))
}

/// Read the token file. Create it with a new random token if it is missing or not valid.
pub fn load_or_create_token(dir: &Path) -> io::Result<String> {
    let path = dir.join("token");
    if let Ok(text) = fs::read_to_string(&path) {
        let token = text.trim();
        if is_valid_token(token) {
            return Ok(token.to_owned());
        }
    }
    fs::create_dir_all(dir)?;
    let token = new_token()?;
    write_private(&path, &format!("{token}\n"))?;
    Ok(token)
}

/// Write a file that only the current user can read. On Windows, the folder
/// under `%APPDATA%` already has user-only access rules.
fn write_private(path: &Path, text: &str) -> io::Result<()> {
    let mut options = fs::OpenOptions::new();
    options.write(true).create(true).truncate(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        options.mode(0o600);
    }
    let mut file = options.open(path)?;
    file.write_all(text.as_bytes())
}

/// Compare two byte strings in constant time for equal lengths.
/// The loop always visits every byte of the longer input.
pub fn constant_time_eq(left: &[u8], right: &[u8]) -> bool {
    let longest = left.len().max(right.len());
    let mut diff = (left.len() ^ right.len()) as u64;
    for index in 0..longest {
        let a = left.get(index).copied().unwrap_or(0);
        let b = right.get(index).copied().unwrap_or(0);
        diff |= u64::from(a ^ b);
    }
    diff == 0
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn git_timeout_is_read_and_limited() {
        assert_eq!(parse_git_timeout_ms("git_timeout_ms = 300"), Some(300));
        assert_eq!(
            parse_git_timeout_ms(
                "port = 1
git_timeout_ms=40 # note"
            ),
            Some(40)
        );
        assert_eq!(parse_git_timeout_ms("git_timeout_ms = 5"), None);
        assert_eq!(parse_git_timeout_ms("git_timeout_ms = 99999"), None);
        assert_eq!(parse_git_timeout_ms("git_timeout_ms = x"), None);
        assert_eq!(parse_git_timeout_ms(""), None);
    }

    #[test]
    fn config_dir_prefers_matricis_home() {
        assert_eq!(
            config_dir(Some("C:\\x"), Some("C:\\a")),
            Some(PathBuf::from("C:\\x"))
        );
        assert_eq!(
            config_dir(None, Some("C:\\a")),
            Some(Path::new("C:\\a").join("matricis"))
        );
        assert_eq!(config_dir(Some(""), None), None);
    }

    #[test]
    fn parse_port_reads_and_defaults() {
        assert_eq!(parse_port("port = 5000\n"), 5000);
        assert_eq!(parse_port("# c\nport=6001 # note\n"), 6001);
        assert_eq!(parse_port(""), DEFAULT_PORT);
        assert_eq!(parse_port("port = 0"), DEFAULT_PORT);
        assert_eq!(parse_port("port = 99999"), DEFAULT_PORT);
    }

    #[test]
    fn hex_and_token_format() {
        assert_eq!(to_hex(&[0, 15, 16, 255]), "000f10ff");
        let token = new_token().unwrap();
        assert!(is_valid_token(&token));
        assert!(!is_valid_token("ABC"));
    }

    #[test]
    fn constant_time_eq_works() {
        assert!(constant_time_eq(b"abc", b"abc"));
        assert!(!constant_time_eq(b"abc", b"abd"));
        assert!(!constant_time_eq(b"abc", b"abcd"));
        assert!(!constant_time_eq(b"", b"a"));
        assert!(constant_time_eq(b"", b""));
    }
}
