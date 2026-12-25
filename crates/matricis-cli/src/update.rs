//! Find a new version in the releases of the repository, and get its setup program.
//!
//! The release workflow makes one release for each merge into the main branch. `update.json` in the
//! release has the version and the SHA-256 of the setup program. This program does not use the API of
//! GitHub: without a sign-in, the API permits only 60 requests in one hour for all programs behind
//! one internet address. `curl.exe` is a part of Windows, so this program needs no TLS library.

use serde_json::Value;
use sha2::{Digest, Sha256};
use std::fs;
use std::path::{Path, PathBuf};
use std::process::Command;

pub const SETUP: &str = "MatricisSetup.exe";
/// The page where the owner can get the setup program by hand.
pub const PAGE: &str = "https://github.com/Kabin1011/matricis-brain/releases/latest";
const NEWEST: &str =
    "https://github.com/Kabin1011/matricis-brain/releases/latest/download/update.json";
const FILES: &str = "https://github.com/Kabin1011/matricis-brain/releases/download/";

/// A version that is newer than this program.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Release {
    pub version: String,
    url: String,
    sha256: String,
}

impl Release {
    #[doc(hidden)]
    pub fn for_test(version: &str) -> Self {
        Self {
            version: version.into(),
            url: String::new(),
            sha256: String::new(),
        }
    }
}

/// Ask GitHub for the newest release. Return `None` if this program is not older.
pub fn check() -> Result<Option<Release>, String> {
    let reply = curl(&["--max-time", "20", "--location", NEWEST])?;
    let release = serde_json::from_slice(&reply)
        .map_err(|error| format!("GitHub sent no valid reply: {error}"))?;
    let release = read_release(&release)?;
    Ok(is_newer(&release.version, matricis_core::VERSION).then_some(release))
}

/// Get the setup program. Return its path only if the content is correct.
pub fn download(release: &Release, folder: &Path) -> Result<PathBuf, String> {
    let error = |e: std::io::Error| format!("{}: {e}", folder.display());
    fs::create_dir_all(folder).map_err(error)?;
    let content = curl(&["--max-time", "600", "--location", &release.url])?;
    if matricisd::config::to_hex(&Sha256::digest(&content)) != release.sha256 {
        return Err("The file from GitHub is not complete or not correct.".into());
    }
    let path = folder.join(SETUP);
    fs::write(&path, content).map_err(error)?;
    Ok(path)
}

/// Read `update.json`. The address of the setup program comes from the version only.
fn read_release(release: &Value) -> Result<Release, String> {
    let text = |name: &str| release[name].as_str().unwrap_or("");
    let (version, sha256) = (text("version"), text("sha256"));
    let is_hash = sha256.len() == 64 && sha256.bytes().all(|b| b.is_ascii_hexdigit());
    if parts(version).is_none() || !is_hash {
        return Err("The newest release has an unknown form.".into());
    }
    Ok(Release {
        version: version.to_owned(),
        url: format!("{FILES}v{version}/{SETUP}"),
        sha256: sha256.to_ascii_lowercase(),
    })
}

/// Read `1.2.3` or `1.2.3-dev`.
fn parts(version: &str) -> Option<[u64; 3]> {
    let numbers = version.strip_suffix("-dev").unwrap_or(version);
    let parsed: Result<Vec<u64>, _> = numbers.split('.').map(str::parse).collect();
    parsed.ok()?.try_into().ok()
}

fn is_newer(new: &str, current: &str) -> bool {
    parts(new) > parts(current)
}

/// Run curl and return the body. The request has no data about the user or the computer.
fn curl(arguments: &[&str]) -> Result<Vec<u8>, String> {
    let system = std::env::var_os("SystemRoot")
        .map(|root| Path::new(&root).join("System32").join("curl.exe"));
    let mut command = Command::new(system.unwrap_or_else(|| "curl".into()));
    command
        .args(["--fail", "--silent", "--show-error", "--proto", "=https"])
        .args(["--user-agent", "matricis"])
        .args(arguments);
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        const CREATE_NO_WINDOW: u32 = 0x0800_0000;
        command.creation_flags(CREATE_NO_WINDOW);
    }
    let output = command
        .output()
        .map_err(|error| format!("Cannot start curl: {error}"))?;
    if output.status.success() {
        return Ok(output.stdout);
    }
    Err(explain(
        output.status.code(),
        String::from_utf8_lossy(&output.stderr).trim(),
    ))
}

/// Tell the reason first. The text of curl helps only a developer, so it is at the end.
fn explain(code: Option<i32>, detail: &str) -> String {
    let reason = match code {
        Some(22) => "GitHub refused the request. Try again later.",
        // No address, no connection, too slow, or a connection that broke.
        Some(5 | 6 | 7 | 28 | 35 | 52 | 56) => {
            "GitHub does not answer. Check the network, and try again."
        }
        _ => "The request to GitHub failed.",
    };
    format!("{reason}\n({detail})")
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn numbers_and_not_letters_decide_which_version_is_newer() {
        assert!(is_newer("0.1.10", "0.1.9"));
        assert!(is_newer("0.1.1", "0.1.0-dev"));
        assert!(!is_newer("0.1.9", "0.1.9"));
        assert!(!is_newer("0.1.9", "0.2.0"));
        assert!(!is_newer("x", "0.1.0"));
    }

    #[test]
    fn a_release_needs_a_version_and_a_sha256() {
        let hash = "AB".repeat(32);
        let release = |version: &str, sha256: &str| {
            read_release(&json!({"version": version, "sha256": sha256}))
        };
        let good = release("0.1.7", &hash).unwrap();
        assert_eq!(good.url, format!("{FILES}v0.1.7/{SETUP}"));
        assert_eq!(good.sha256, "ab".repeat(32));
        assert!(release("0.1.7", "").is_err());
        assert!(release("0.1.7", &"x".repeat(64)).is_err());
        assert!(release("0.1.7/../v0.1.6", &hash).is_err());
        assert!(read_release(&json!({"message": "Not Found"})).is_err());
    }

    #[test]
    fn a_failure_tells_the_owner_what_to_do() {
        let refused = explain(Some(22), "curl: (22) error: 403");
        assert!(refused.starts_with("GitHub refused the request. Try again later."));
        assert!(refused.ends_with("(curl: (22) error: 403)"));
        assert!(explain(Some(6), "").contains("Check the network"));
        assert!(explain(None, "").starts_with("The request"));
    }
}
