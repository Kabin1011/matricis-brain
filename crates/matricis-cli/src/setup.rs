//! The complete install: stop the old version, keep a copy of it, install the new version and start
//! it. If the new version does not start, put the old version back.

use crate::daemon::{self, Target};
use crate::install::{self, Paths, PROGRAMS};
use crate::{app_files, own_dir, processes};
use std::fs;
use std::io;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::time::{Duration, Instant};

/// Folder beside the installed programs with the version before the last install: `bin` has the
/// programs, and `data` has the databases. `matricis.exe install` in `bin` goes back to that version.
const PREVIOUS: &str = "previous";
/// Windows examines a new program before its first start, so this limit is long.
const START_LIMIT: Duration = Duration::from_secs(30);
/// During an update from the menu, the app closes the bot and the daemon before it ends.
const APP_CLOSES: Duration = Duration::from_secs(15);
/// SQLite keeps new rows in the `-wal` file until a checkpoint.
const DATABASE_PARTS: [&str; 3] = ["", "-wal", "-shm"];

/// Run `matricis install`.
pub fn run(dry_run: bool, force: bool) -> Result<(), String> {
    let paths = Paths::from_env()?;
    let source = own_dir().ok_or("Cannot find the folder of this program.")?;
    if dry_run || install::files_only() {
        return install::install(&paths, &source, dry_run);
    }
    refuse_store_app()?;
    let target = Target::from_env()?;
    if !force && works_on_a_task(&target) {
        return Err("The bot works on a task now, and a stop loses this step. Try again later, or use --force.".into());
    }
    let missing = install::missing_programs(&source);
    if !missing.is_empty() {
        return install::install(&paths, &source, false);
    }

    println!("stop the old version");
    stop(
        &paths,
        &target,
        if force { APP_CLOSES } else { Duration::ZERO },
    )?;
    let databases = [
        Some(target.dir.join("matricis.db")),
        matricisd::config::read_intake_dir(&target.dir).map(|dir| dir.join("intake.db")),
    ];
    let previous = Previous::keep(&paths, &source, databases.into_iter().flatten().collect());
    let result = previous.as_ref().map_or_else(
        |error| Err(format!("Cannot keep a copy of the old version: {error}")),
        |_| install::install(&paths, &source, false).and_then(|()| start(&paths, &target)),
    );
    let result = result.map_err(|error| match previous {
        Ok(Some(previous)) => match go_back(&previous, &paths, &target) {
            Ok(()) => format!("{error}\nThe old version is back."),
            Err(second) => format!("{error}\nThe old version is not back: {second}"),
        },
        _ => error,
    });
    println!("open Matricis");
    open_app(&paths);
    result
}

/// Open the installed app. It must not keep the output or the folder of the installer.
pub fn open_app(paths: &Paths) {
    let result = Command::new(paths.installed_tray())
        .current_dir(&paths.bin_dir)
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn();
    if let Err(error) = result {
        println!("Cannot open Matricis: {error}");
    }
}

fn refuse_store_app() -> Result<(), String> {
    let Some(appdata) = std::env::var_os("APPDATA").filter(|value| !value.is_empty()) else {
        return Ok(());
    };
    if app_files::has_private_appdata(Path::new(&appdata))? {
        return Err("This terminal belongs to a Store app, and Windows hides its changes from the other programs. Start the install from Explorer.".into());
    }
    Ok(())
}

pub fn busy(tasks: &serde_json::Value) -> bool {
    tasks["bot"]["work"].is_object()
        || tasks["tasks"].as_array().is_some_and(|items| {
            items.iter().any(|task| {
                // A closed task can keep the last state of an interrupted check.
                if task["column"] == "closed" {
                    return false;
                }
                task["live"]["busy"] == true
                    || task["column"] == "working"
                    || task["verify"]["state"] == "runs"
                    || task["session"]["message"].is_object()
            })
        })
        || tasks["errands"].as_array().is_some_and(|items| {
            items
                .iter()
                .any(|item| matches!(item["state"].as_str(), Some("running" | "writing")))
        })
        || tasks["talks"]
            .as_array()
            .is_some_and(|items| items.iter().any(|item| item["state"] == "waiting"))
}

fn works_on_a_task(target: &Target) -> bool {
    target.healthy()
        && target
            .call("GET", "/v0/ui/tasks", None, daemon::SHORT_TIMEOUT)
            .is_ok_and(|tasks| busy(&tasks))
}

/// Stop the app and the daemon that run from the installed folder. The app must stop first, because
/// it starts the daemon again. It gets the time `wait` to end without help. Windows ends the bot
/// together with the app.
fn stop(paths: &Paths, target: &Target, wait: Duration) -> Result<(), String> {
    if !processes::stop_at(&paths.installed_tray(), wait) {
        return Err("Cannot stop Matricis. Quit it in the menu of its icon and try again.".into());
    }
    if processes::running_at(&paths.installed_daemon()).is_empty() {
        return Ok(());
    }
    if target.healthy() {
        daemon::stop(target);
    }
    // A daemon with a blocked thread does not answer, but its process still runs.
    if processes::stop_at(&paths.installed_daemon(), Duration::from_secs(5)) {
        Ok(())
    } else {
        Err("Cannot stop the daemon. Run \"matricis daemon stop\" and try again.".into())
    }
}

/// Start the installed daemon, and check that this version answers.
fn start(paths: &Paths, target: &Target) -> Result<(), String> {
    daemon::start(target, Some(paths.installed_daemon()));
    let deadline = Instant::now() + START_LIMIT;
    loop {
        match target.health() {
            Ok(health) if health["version"] == matricis_core::VERSION => return Ok(()),
            Ok(health) => {
                return Err(format!(
                    "A different daemon answers on port {}: version {}.",
                    target.port, health["version"]
                ))
            }
            Err(error) if Instant::now() >= deadline => {
                return Err(format!("The new version does not start: {error}"))
            }
            Err(_) => std::thread::sleep(Duration::from_millis(300)),
        }
    }
}

fn go_back(previous: &Previous, paths: &Paths, target: &Target) -> Result<(), String> {
    println!("put the old version back");
    stop(paths, target, Duration::ZERO)?;
    previous
        .put_back(&paths.bin_dir)
        .map_err(|error| error.to_string())?;
    daemon::start(target, Some(paths.installed_daemon()));
    Ok(())
}

/// A copy of the programs and the databases from before the install. The next install replaces it.
struct Previous {
    folder: PathBuf,
    databases: Vec<PathBuf>,
}

impl Previous {
    /// Return `None` when there is no old version, or when the install comes from the copy itself.
    fn keep(paths: &Paths, source: &Path, databases: Vec<PathBuf>) -> io::Result<Option<Self>> {
        let folder = paths.bin_dir.with_file_name(PREVIOUS);
        let previous = Self { folder, databases };
        let is_source = matches!(
            (source.canonicalize(), previous.programs().canonicalize()),
            (Ok(a), Ok(b)) if a == b
        );
        if is_source
            || PROGRAMS
                .iter()
                .any(|name| !paths.bin_dir.join(name).is_file())
        {
            return Ok(None);
        }
        println!("keep the old version in {}", previous.folder.display());
        // Make the new copy first. If the disk is full, the older copy stays.
        let part = Self {
            folder: previous.folder.with_extension("part"),
            databases: previous.databases.clone(),
        };
        if part.folder.exists() {
            fs::remove_dir_all(&part.folder)?;
        }
        copy_folder(&paths.bin_dir, &part.programs())?;
        fs::create_dir_all(part.folder.join("data"))?;
        for database in &part.databases {
            copy_database(database, &part.copy_of(database))?;
        }
        if previous.folder.exists() {
            fs::remove_dir_all(&previous.folder)?;
        }
        fs::rename(&part.folder, &previous.folder)?;
        Ok(Some(previous))
    }

    /// The bot did not start after the copy was made, so the databases lose no task.
    fn put_back(&self, bin_dir: &Path) -> io::Result<()> {
        for database in &self.databases {
            if self.copy_of(database).is_file() {
                copy_database(&self.copy_of(database), database)?;
            }
        }
        copy_folder(&self.programs(), bin_dir)
    }

    fn programs(&self) -> PathBuf {
        self.folder.join("bin")
    }

    fn copy_of(&self, database: &Path) -> PathBuf {
        self.folder
            .join("data")
            .join(database.file_name().unwrap_or_default())
    }
}

fn copy_folder(from: &Path, to: &Path) -> io::Result<()> {
    fs::create_dir_all(to)?;
    for entry in fs::read_dir(from)? {
        let entry = entry?;
        let target = to.join(entry.file_name());
        if entry.file_type()?.is_dir() {
            copy_folder(&entry.path(), &target)?;
        } else {
            install::copy_program(&entry.path(), &target).map_err(io::Error::other)?;
        }
    }
    Ok(())
}

/// Copy a database that no program uses. A part that is missing in the source must also be missing
/// in the copy, because SQLite would read an old `-wal` file.
fn copy_database(from: &Path, to: &Path) -> io::Result<()> {
    for part in DATABASE_PARTS {
        let with = |path: &Path| {
            let mut name = path.as_os_str().to_owned();
            name.push(part);
            PathBuf::from(name)
        };
        let (from, to) = (with(from), with(to));
        if from.is_file() {
            fs::copy(from, to)?;
        } else if to.is_file() {
            fs::remove_file(to)?;
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    #[test]
    fn an_update_waits_for_the_agent_and_the_check() {
        use serde_json::json;
        for task in [
            json!({"column":"working"}),
            json!({"live":{"busy":true}}),
            json!({"verify":{"state":"runs"}}),
        ] {
            assert!(super::busy(&json!({"tasks":[task]})));
        }
        assert!(!super::busy(
            &json!({"tasks":[{"column":"closed","verify":{"state":"runs"}}]})
        ));
        assert!(!super::busy(
            &json!({"tasks":[{"column":"waiting","state":"working","session":{"state":"waits"}}]})
        ));
    }

    use super::*;
    use crate::test_folder::Temp;

    #[test]
    fn the_old_programs_and_data_come_back() {
        let temp = Temp::new();
        let bin = temp.0.join("bin");
        let paths = Paths {
            claude_settings: temp.0.join("c"),
            codex_hooks: temp.0.join("x"),
            startup_dir: temp.0.join("startup"),
            bin_dir: bin.clone(),
        };
        let data = temp.0.join("intake.db");
        let source = temp.0.join("source");
        let keep = || Previous::keep(&paths, &source, vec![data.clone()]).unwrap();
        assert!(keep().is_none(), "no old version");

        fs::create_dir_all(bin.join("intake")).unwrap();
        for name in PROGRAMS {
            fs::write(bin.join(name), "old").unwrap();
        }
        fs::write(bin.join("intake").join("intake.py"), "old").unwrap();
        fs::write(&data, "old").unwrap();
        fs::write(temp.0.join("intake.db-wal"), "old rows").unwrap();
        let previous = keep().unwrap();

        for name in PROGRAMS {
            fs::write(bin.join(name), "new").unwrap();
        }
        fs::write(bin.join("intake").join("intake.py"), "new").unwrap();
        fs::write(&data, "new").unwrap();
        fs::remove_file(temp.0.join("intake.db-wal")).unwrap();
        previous.put_back(&bin).unwrap();
        for file in [
            bin.join("matricisd.exe"),
            bin.join("intake").join("intake.py"),
            data.clone(),
        ] {
            assert_eq!(fs::read_to_string(&file).unwrap(), "old", "{file:?}");
        }
        assert!(temp.0.join("intake.db-wal").is_file());
        assert!(!bin.join("data").exists(), "no data beside the programs");

        assert!(keep().is_some(), "a second install replaces the copy");
        let from_copy = temp.0.join(PREVIOUS).join("bin");
        let again = Previous::keep(&paths, &from_copy, vec![data.clone()]).unwrap();
        assert!(again.is_none(), "an install from the copy keeps the copy");
        assert!(from_copy.join("matricis.exe").is_file());
    }
}
