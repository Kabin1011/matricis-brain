//! Find a new version in the releases of the repository, and get its setup program.
//!
//! The release workflow makes one release for each merge into the main branch. GitHub gives the
//! SHA-256 of each file. `curl.exe` is a part of Windows, so this program needs no TLS library.

use serde_json::Value;
use sha2::{Digest, Sha256};
use std::fs;
use std::path::{Path, PathBuf};
use std::process::Command;

pub const SETUP: &str = "MatricisSetup.exe";
const API: &str = "https://api.github.com/repos/Kabin1011/matricis-brain/releases/latest";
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
    let reply = curl(&["--max-time", "20", API])?;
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

/// Read the reply of GitHub. A release without the setup program or its SHA-256 gives an error.
fn read_release(release: &Value) -> Result<Release, String> {
    let version = release["tag_name"].as_str().unwrap_or("");
    let version = version.strip_prefix('v').unwrap_or(version);
    let asset = release["assets"]
        .as_array()
        .and_then(|assets| assets.iter().find(|asset| asset["name"] == SETUP))
        .ok_or("The newest release has no setup program.")?;
    let url = asset["browser_download_url"].as_str().unwrap_or("");
    let sha256 = asset["digest"]
        .as_str()
        .and_then(|digest| digest.strip_prefix("sha256:"))
        .ok_or("The newest release has no SHA-256.")?;
    if parts(version).is_none() || !url.starts_with(FILES) {
        return Err("The newest release has an unknown form.".into());
    }
    Ok(Release {
        version: version.to_owned(),
        url: url.to_owned(),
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
    Err(String::from_utf8_lossy(&output.stderr).trim().to_owned())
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
    fn a_release_needs_our_file_and_its_sha256() {
        let url = format!("{FILES}v0.1.7/{SETUP}");
        let release = |url: &str, digest: Value| {
            json!({"tag_name": "v0.1.7", "assets": [
            {"name": "other.zip"},
            {"name": SETUP, "browser_download_url": url, "digest": digest}]})
        };
        let good = read_release(&release(&url, json!("sha256:AB12"))).unwrap();
        assert_eq!(
            (good.version.as_str(), good.sha256.as_str()),
            ("0.1.7", "ab12")
        );
        assert!(read_release(&release("https://example.com/x.exe", json!("sha256:ab"))).is_err());
        assert!(read_release(&release(&url, Value::Null)).is_err());
        assert!(read_release(&json!({"message": "Not Found"})).is_err());
    }
}
