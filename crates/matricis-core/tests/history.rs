//! Tests of the component history with a real git repository.

use matricis_core::history::{commits, History, Status, View};
use std::path::{Path, PathBuf};
use std::process::Command;
use std::sync::Arc;

struct Repo(PathBuf);

impl Repo {
    fn new(label: &str) -> Self {
        let path = std::env::temp_dir().join(format!("matricis-{label}-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&path);
        std::fs::create_dir_all(&path).unwrap();
        let repo = Self(path);
        repo.git(&["init", "-q", "-b", "main"]);
        repo
    }

    fn git(&self, args: &[&str]) -> String {
        let output = Command::new("git")
            .current_dir(&self.0)
            .args(["-c", "user.name=Kabin", "-c", "user.email=k@example.com"])
            .args(["-c", "commit.gpgsign=false", "-c", "core.autocrlf=false"])
            .args(args)
            .output()
            .unwrap();
        assert!(output.status.success(), "git {args:?}: {output:?}");
        String::from_utf8(output.stdout).unwrap().trim().to_owned()
    }

    fn write(&self, files: &[(&str, &str)]) {
        for (path, text) in files {
            let file = self.0.join(path);
            std::fs::create_dir_all(file.parent().unwrap()).unwrap();
            std::fs::write(file, text).unwrap();
        }
    }

    fn commit(&self, message: &str) -> String {
        self.git(&["add", "-A"]);
        self.git(&["commit", "-q", "--allow-empty", "-m", message]);
        self.git(&["rev-parse", "HEAD"])
    }

    fn view(&self, sha: &str, scope: &str) -> Arc<View> {
        let view = History::default().view(&self.0, sha, scope).unwrap();
        view.expect("the commit exists")
    }
}

impl Drop for Repo {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.0);
    }
}

fn status(view: &View) -> Vec<(&str, Status)> {
    let items = view.components.iter();
    items.map(|item| (item.id.as_str(), item.status)).collect()
}

fn links(view: &View) -> Vec<(&str, &str, Status)> {
    let items = view.links.iter();
    items
        .map(|link| (link.from.as_str(), link.to.as_str(), link.status))
        .collect()
}

const APP: &str = "from lib.store import load\n";

/// Folders `app` (3 files), `lib` (3 files) and `old` (3 files). `app` imports `lib`.
fn start(label: &str) -> (Repo, String) {
    let repo = Repo::new(label);
    repo.write(&[
        ("app/main.py", APP),
        ("app/a.py", ""),
        ("app/b.py", ""),
        (
            "lib/store.py",
            "\"\"\"Keep the orders.\"\"\"\ndef load(): pass\n",
        ),
        ("lib/c.py", ""),
        ("lib/d.py", ""),
        ("old/x.py", "X = 'one long line of x'\n"),
        ("old/y.py", "Y = 'one long line of y'\n"),
        ("old/z.py", "Z = 'one long line of z'\n"),
    ]);
    let first = repo.commit("Start");
    (repo, first)
}

#[test]
fn a_commit_gives_created_changed_deleted_and_unchanged_components() {
    let (repo, first) = start("status");
    let view = repo.view(&first, "");
    assert!(view.components.iter().all(|c| c.status == Status::Created));
    assert_eq!(links(&view), [("app", "lib", Status::Created)]);

    repo.git(&["rm", "-rq", "old"]);
    repo.write(&[
        ("app/main.py", "import new.one\n"),
        (
            "lib/store.py",
            "\"\"\"Keep the orders.\"\"\"\ndef save(): pass\n",
        ),
        ("new/one.py", ""),
        ("new/two.py", ""),
        ("new/three.py", ""),
    ]);
    let second = repo.commit("Change much\n\nCo-Authored-By: Claude Opus 5.6 <n@a.com>");
    let view = repo.view(&second[..12], "");
    assert_eq!(view.commit.sha, second);
    assert_eq!(view.commit.agents, ["Claude Opus 5.6"]);
    assert_eq!(
        status(&view),
        [
            ("app", Status::Changed),
            ("lib", Status::Changed),
            ("new", Status::Created),
            ("old", Status::Deleted)
        ]
    );
    assert_eq!(
        links(&view),
        [
            ("app", "lib", Status::Deleted),
            ("app", "new", Status::Created)
        ]
    );
    let store = &view.components[1].changes[0];
    assert_eq!((store.added, store.removed), (Some(1), Some(1)));
    assert_eq!(
        (&store.new_names[..], &store.gone_names[..]),
        (&["save".to_owned()][..], &["load".to_owned()][..])
    );

    // An old commit still shows the state of its own time.
    assert_eq!(repo.view(&first, "").components.len(), 3);
}

#[test]
fn an_open_folder_shows_its_files() {
    let (repo, _) = start("scope");
    repo.write(&[("lib/store.py", "\"\"\"Keep the orders.\"\"\"\nimport c\n")]);
    let sha = repo.commit("Use c");
    let view = repo.view(&sha, "lib");
    assert_eq!(
        status(&view),
        [
            ("lib/c.py", Status::Unchanged),
            ("lib/d.py", Status::Unchanged),
            ("lib/store.py", Status::Changed)
        ]
    );
    assert_eq!(view.components[2].about, "Keep the orders.");
    assert_eq!(
        links(&view),
        [("lib/store.py", "lib/c.py", Status::Created)]
    );
    assert!(repo.view(&sha, "no/such/folder").components.is_empty());
}

#[test]
fn a_moved_folder_is_one_changed_component() {
    let (repo, _) = start("moved");
    repo.git(&["mv", "old", "tools"]);
    let sha = repo.commit("Rename the folder");
    let view = repo.view(&sha, "");
    assert_eq!(
        status(&view),
        [
            ("app", Status::Unchanged),
            ("lib", Status::Unchanged),
            ("tools", Status::Changed)
        ]
    );
    assert_eq!(view.components[2].moved_from.as_deref(), Some("old"));
    assert_eq!(
        view.components[2].changes[0].moved_from.as_deref(),
        Some("old/x.py")
    );
}

#[test]
fn a_file_that_leaves_a_folder_changes_the_folder() {
    let (repo, _) = start("leaves");
    repo.git(&["mv", "old/x.py", "lib/x.py"]);
    let sha = repo.commit("Move one file");
    assert_eq!(
        status(&repo.view(&sha, "")),
        [
            ("app", Status::Unchanged),
            ("lib", Status::Changed),
            ("old", Status::Changed)
        ]
    );
}

#[test]
fn a_merge_is_compared_with_its_first_parent() {
    let (repo, _) = start("merge");
    repo.git(&["switch", "-qc", "side"]);
    repo.write(&[("lib/c.py", "C = 1\n")]);
    repo.commit("Side");
    repo.git(&["switch", "-q", "main"]);
    repo.write(&[("app/a.py", "A = 1\n")]);
    repo.commit("Main");
    repo.git(&["merge", "-q", "--no-edit", "side"]);
    let list = commits(&repo.0, 0, 10).unwrap();
    assert_eq!(list.len(), 4);
    assert_eq!(list[0].parents.len(), 2);
    assert_eq!(list[0].refs, ["main"]);
    assert_eq!(list[0].files.len(), 1);
    let view = repo.view(&list[0].sha, "");
    assert_eq!(
        status(&view),
        [
            ("app", Status::Unchanged),
            ("lib", Status::Changed),
            ("old", Status::Unchanged)
        ]
    );
}

#[test]
fn special_names_and_binary_files_do_not_break_the_reader() {
    let (repo, _) = start("names");
    std::fs::write(repo.0.join("app/logo.bin"), [0, 1, 2, 0]).unwrap();
    repo.write(&[("app/đơn hàng.py", "def tính(): pass\n")]);
    let sha = repo.commit("Thêm đơn hàng");
    let view = repo.view(&sha, "app");
    let find = |id: &str| view.components.iter().find(|c| c.id == id).unwrap();
    assert_eq!(find("app/logo.bin").changes[0].added, None);
    assert_eq!(find("app/đơn hàng.py").changes[0].new_names, ["tính"]);
    assert_eq!(view.commit.subject, "Thêm đơn hàng");
    // A commit without a file.
    let empty = repo.commit("Nothing");
    let view = repo.view(&empty, "");
    assert!(view
        .components
        .iter()
        .all(|c| c.status == Status::Unchanged));
}

#[test]
fn text_that_is_no_commit_id_never_goes_to_git() {
    let (repo, sha) = start("ids");
    let mut history = History::default();
    let mut view = |text: &str| history.view(Path::new(&repo.0), text, "").unwrap();
    for text in ["", "main", "--output=x", "HEAD~1", &"a".repeat(40)] {
        assert!(view(text).is_none(), "{text}");
    }
    assert!(view(&sha).is_some());
}

#[test]
fn a_second_read_of_a_view_does_not_start_git() {
    let repo = Repo::new("cache");
    repo.write(&[("a.py", "x = 1\n")]);
    let sha = repo.commit("First");
    let mut history = History::default();
    let read = |history: &mut History, sha: &str| history.view(&repo.0, sha, "").unwrap();
    assert!(read(&mut history, &sha).is_some());
    std::fs::rename(repo.0.join(".git"), repo.0.join("gone")).unwrap();
    assert!(read(&mut history, &sha).is_some());
    // Git must find the commit of a short id each time.
    assert!(read(&mut history, &sha[..12]).is_none());
}
