//! Configuration of the daemon: folder, port and token.
//!
//! Rules:
//! - `MATRICIS_HOME` overrides the folder. The default is
//!   `.matricis\app` in the user profile.
//! - `config.toml` holds the line `port = N`. The default port is 47700.
//! - `config.toml` can hold the line `git_timeout_ms = N` (20 to 2000). The default is 150.
//!   It is the time limit of one git call in the shell-write detection.
//! - `config.toml` can hold the line `intake_dir = 'folder'`: the data folder of the intake bot.
//!   The default is `.matricis\intake` in the user profile.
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
/// The folder is not in AppData: Windows gives each Store app (the Claude desktop app is one) a
/// private copy of AppData, and the hooks in that app then read an old token.
pub fn config_dir(matricis_home: Option<&str>, profile: Option<&str>) -> Option<PathBuf> {
    if let Some(home) = matricis_home.filter(|value| !value.is_empty()) {
        return Some(PathBuf::from(home));
    }
    profile
        .filter(|value| !value.is_empty())
        .map(|value| Path::new(value).join(".matricis").join("app"))
}

/// Find the configuration folder from the process environment.
pub fn config_dir_from_env() -> Option<PathBuf> {
    config_dir(
        std::env::var("MATRICIS_HOME").ok().as_deref(),
        std::env::var("USERPROFILE").ok().as_deref(),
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

/// Read `route_inject = true|false` from the text of `config.toml`. Return `None` if no valid line exists.
pub fn parse_route_inject(text: &str) -> Option<bool> {
    for line in text.lines() {
        let line = line.split('#').next().unwrap_or("").trim();
        if let Some((key, value)) = line.split_once('=') {
            if key.trim() == "route_inject" {
                match value.trim() {
                    "true" => return Some(true),
                    "false" => return Some(false),
                    _ => {}
                }
            }
        }
    }
    None
}

/// Read the default for route injection. A missing file or line gives `false`.
pub fn read_route_inject(dir: &Path) -> bool {
    fs::read_to_string(dir.join("config.toml"))
        .ok()
        .and_then(|text| parse_route_inject(&text))
        .unwrap_or(false)
}

/// Read `intake_dir = 'folder'` from the text of `config.toml`. The quotation marks are optional.
/// The value has no escape sequences, so a Windows path needs single backslashes.
pub fn parse_intake_dir(text: &str) -> Option<PathBuf> {
    text.lines()
        .filter_map(|line| line.split('#').next()?.split_once('='))
        .filter(|(key, _)| key.trim() == "intake_dir")
        .map(|(_, value)| value.trim().trim_matches(['\'', '"']))
        .find(|value| !value.is_empty())
        .map(PathBuf::from)
}

/// Find the data folder of the intake bot. The bot uses the same default folder.
pub fn read_intake_dir(dir: &Path) -> Option<PathBuf> {
    fs::read_to_string(dir.join("config.toml"))
        .ok()
        .and_then(|text| parse_intake_dir(&text))
        .or_else(|| {
            let profile = std::env::var_os("USERPROFILE").or_else(|| std::env::var_os("HOME"))?;
            Some(Path::new(&profile).join(".matricis").join("intake"))
        })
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

/// Return the first eight hexadecimal characters of the SHA-256 token digest.
pub fn token_fingerprint(token: &str) -> String {
    let digest = sha256(token.as_bytes());
    to_hex(&digest[..4])
}

#[allow(clippy::chunks_exact_to_as_chunks)]
fn sha256(input: &[u8]) -> [u8; 32] {
    const K: [u32; 64] = [
        0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4,
        0xab1c5ed5, 0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe,
        0x9bdc06a7, 0xc19bf174, 0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f,
        0x4a7484aa, 0x5cb0a9dc, 0x76f988da, 0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7,
        0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967, 0x27b70a85, 0x2e1b2138, 0x4d2c6dfc,
        0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85, 0xa2bfe8a1, 0xa81a664b,
        0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070, 0x19a4c116,
        0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
        0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7,
        0xc67178f2,
    ];
    let mut data = input.to_vec();
    let bit_len = (data.len() as u64) * 8;
    data.push(0x80);
    while data.len() % 64 != 56 {
        data.push(0);
    }
    data.extend_from_slice(&bit_len.to_be_bytes());
    let mut h: [u32; 8] = [
        0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a, 0x510e527f, 0x9b05688c, 0x1f83d9ab,
        0x5be0cd19,
    ];
    for block in data.chunks_exact(64) {
        let mut w = [0u32; 64];
        for (i, bytes) in block.chunks_exact(4).take(16).enumerate() {
            w[i] = u32::from_be_bytes(bytes.try_into().unwrap());
        }
        for i in 16..64 {
            let s0 = w[i - 15].rotate_right(7) ^ w[i - 15].rotate_right(18) ^ (w[i - 15] >> 3);
            let s1 = w[i - 2].rotate_right(17) ^ w[i - 2].rotate_right(19) ^ (w[i - 2] >> 10);
            w[i] = w[i - 16]
                .wrapping_add(s0)
                .wrapping_add(w[i - 7])
                .wrapping_add(s1);
        }
        let (mut a, mut b, mut c, mut d, mut e, mut f, mut g, mut hh) =
            (h[0], h[1], h[2], h[3], h[4], h[5], h[6], h[7]);
        for i in 0..64 {
            let s1 = e.rotate_right(6) ^ e.rotate_right(11) ^ e.rotate_right(25);
            let ch = (e & f) ^ ((!e) & g);
            let t1 = hh
                .wrapping_add(s1)
                .wrapping_add(ch)
                .wrapping_add(K[i])
                .wrapping_add(w[i]);
            let s0 = a.rotate_right(2) ^ a.rotate_right(13) ^ a.rotate_right(22);
            let maj = (a & b) ^ (a & c) ^ (b & c);
            let t2 = s0.wrapping_add(maj);
            (hh, g, f, e, d, c, b, a) = (g, f, e, d.wrapping_add(t1), c, b, a, t1.wrapping_add(t2));
        }
        for (value, add) in h.iter_mut().zip([a, b, c, d, e, f, g, hh]) {
            *value = value.wrapping_add(add);
        }
    }
    let mut out = [0u8; 32];
    for (i, value) in h.iter().enumerate() {
        out[i * 4..i * 4 + 4].copy_from_slice(&value.to_be_bytes());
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

/// Write a file that only the current user can read. On Windows, the user profile
/// already has user-only access rules.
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
    fn route_inject_is_read() {
        assert_eq!(parse_route_inject("route_inject = true"), Some(true));
        assert_eq!(
            parse_route_inject("port = 1\nroute_inject=false # note"),
            Some(false)
        );
        assert_eq!(parse_route_inject("route_inject = yes"), None);
        assert_eq!(parse_route_inject(""), None);
    }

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
            Some(Path::new("C:\\a").join(".matricis").join("app"))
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
        assert_eq!(token_fingerprint("abc"), "ba7816bf");
        assert_eq!(token_fingerprint(&"0".repeat(64)), "60e05bd1");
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
