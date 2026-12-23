//! Look for a new version in the background, and get it when the owner agrees.
//!
//! One thread speaks to GitHub, so the window never waits. The results go to a queue, and `wake`
//! tells the window to read them.

use matricis_cli::{daemon, update};
use std::collections::VecDeque;
use std::path::PathBuf;
use std::sync::mpsc::{channel, Receiver, RecvTimeoutError, Sender};
use std::sync::{Arc, Mutex};
use std::time::Duration;

/// The start of the computer is busy, so wait before the first question.
const FIRST_CHECK: Duration = Duration::from_secs(60);
const CHECK_INTERVAL: Duration = Duration::from_secs(6 * 60 * 60);

/// A result for the window.
#[derive(Debug, PartialEq, Eq)]
pub enum News {
    /// The check in the background found this version. Each version comes one time.
    Found(String),
    /// The owner asked, and there is a newer version.
    Ask,
    /// The owner asked, and this is the newest version.
    Newest,
    /// The setup program is on the disk.
    Ready(PathBuf),
    Failed(String),
}

enum Wish {
    Check,
    Download,
}

#[derive(Default)]
struct Shared {
    newer: Option<update::Release>,
    news: VecDeque<News>,
}

pub struct Updates {
    shared: Arc<Mutex<Shared>>,
    wishes: Sender<Wish>,
}

impl Updates {
    pub fn new(wake: impl Fn() + Send + 'static) -> Self {
        let shared = Arc::new(Mutex::new(Shared::default()));
        let (wishes, receiver) = channel();
        let copy = Arc::clone(&shared);
        std::thread::spawn(move || work(&receiver, &copy, &wake));
        Self { shared, wishes }
    }

    /// The version that the owner can install.
    pub fn newer(&self) -> Option<String> {
        let shared = lock(&self.shared);
        shared.newer.as_ref().map(|release| release.version.clone())
    }

    pub fn next(&self) -> Option<News> {
        lock(&self.shared).news.pop_front()
    }

    pub fn check(&self) {
        let _ = self.wishes.send(Wish::Check);
    }

    pub fn download(&self) {
        let _ = self.wishes.send(Wish::Download);
    }
}

fn lock(shared: &Mutex<Shared>) -> std::sync::MutexGuard<'_, Shared> {
    shared.lock().unwrap_or_else(|e| e.into_inner())
}

fn work(wishes: &Receiver<Wish>, shared: &Mutex<Shared>, wake: &dyn Fn()) {
    let mut pause = FIRST_CHECK;
    loop {
        let news = match wishes.recv_timeout(pause) {
            Ok(Wish::Check) => Some(after_question(&update::check(), shared)),
            Ok(Wish::Download) => Some(download(shared)),
            Err(RecvTimeoutError::Timeout) => {
                pause = CHECK_INTERVAL;
                remove_old_setup();
                // Without a network, the next check comes later. The owner did not ask, so say nothing.
                update::check()
                    .ok()
                    .and_then(|found| in_background(found, shared))
            }
            Err(RecvTimeoutError::Disconnected) => return,
        };
        if let Some(news) = news {
            lock(shared).news.push_back(news);
            wake();
        }
    }
}

fn after_question(found: &Result<Option<update::Release>, String>, shared: &Mutex<Shared>) -> News {
    match found {
        Ok(Some(release)) => {
            lock(shared).newer = Some(release.clone());
            News::Ask
        }
        Ok(None) => News::Newest,
        Err(error) => News::Failed(error.clone()),
    }
}

fn in_background(found: Option<update::Release>, shared: &Mutex<Shared>) -> Option<News> {
    let release = found?;
    let mut shared = lock(shared);
    let is_new = shared.newer.as_ref() != Some(&release);
    let version = release.version.clone();
    shared.newer = Some(release);
    is_new.then_some(News::Found(version))
}

fn download(shared: &Mutex<Shared>) -> News {
    let Some(release) = lock(shared).newer.clone() else {
        return News::Newest;
    };
    match folder().and_then(|folder| update::download(&release, &folder)) {
        Ok(setup) => News::Ready(setup),
        Err(error) => News::Failed(error),
    }
}

fn folder() -> Result<PathBuf, String> {
    daemon::Target::from_env().map(|target| target.dir.join("update"))
}

/// The setup program of the last update still runs when it opens the app, so delete it later.
fn remove_old_setup() {
    if let Ok(folder) = folder() {
        let _ = std::fs::remove_dir_all(folder);
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn release(version: &str) -> update::Release {
        update::Release::for_test(version)
    }

    #[test]
    fn the_background_check_tells_each_version_one_time() {
        let shared = Mutex::new(Shared::default());
        let found = |version: &str| in_background(Some(release(version)), &shared);
        assert_eq!(found("0.1.2"), Some(News::Found("0.1.2".into())));
        assert_eq!(found("0.1.2"), None);
        assert_eq!(found("0.1.3"), Some(News::Found("0.1.3".into())));
        assert_eq!(in_background(None, &shared), None);
    }

    #[test]
    fn a_question_always_gets_an_answer() {
        let shared = Mutex::new(Shared::default());
        assert_eq!(after_question(&Ok(None), &shared), News::Newest);
        assert_eq!(download(&shared), News::Newest, "nothing to get");
        let error = after_question(&Err("no network".into()), &shared);
        assert_eq!(error, News::Failed("no network".into()));
        assert_eq!(
            after_question(&Ok(Some(release("0.1.4"))), &shared),
            News::Ask
        );
        assert_eq!(lock(&shared).newer, Some(release("0.1.4")));
    }
}
