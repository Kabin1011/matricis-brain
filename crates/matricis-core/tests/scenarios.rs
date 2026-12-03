use matricis_core::coord::Coordinator;
use serde_json::{json, Value};
use std::fs;
use std::path::PathBuf;

fn reduced_overlaps(value: &Value) -> Vec<Value> {
    let items = match value.as_array() {
        Some(items) => items,
        None => return Vec::new(),
    };
    items
        .iter()
        .map(|item| {
            json!({
                "level": item["level"], "kind": item["kind"], "other_session": item["other_session"]
            })
        })
        .collect()
}

fn scenario_files() -> Vec<PathBuf> {
    let root = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../spec/scenarios");
    let mut files: Vec<_> = fs::read_dir(root)
        .expect("scenario directory")
        .map(|entry| entry.expect("scenario entry").path())
        .filter(|path| {
            path.extension()
                .is_some_and(|extension| extension == "json")
        })
        .collect();
    files.sort();
    files
}

#[test]
fn all_scenarios_match_reference() {
    assert_eq!(scenario_files().len(), 20);
    for path in scenario_files() {
        let scenario: Value =
            serde_json::from_str(&fs::read_to_string(&path).expect("scenario file"))
                .expect("scenario JSON");
        let mut model = Coordinator::new();
        for item in scenario["events"].as_array().expect("events") {
            let result = model.apply(&item["event"]);
            for (key, expected) in scenario_event_expectation(item) {
                let actual = if key == "overlaps" {
                    json!(reduced_overlaps(result.get(&key).unwrap_or(&Value::Null)))
                } else {
                    result.get(&key).cloned().unwrap_or(Value::Null)
                };
                assert_eq!(actual, expected, "{}", path.display());
            }
        }
    }
}

fn scenario_event_expectation(item: &Value) -> Vec<(String, Value)> {
    item["expect"]
        .as_object()
        .expect("expectation")
        .iter()
        .map(|(key, value)| (key.clone(), value.clone()))
        .collect()
}

#[test]
fn normalization_matches_reference() {
    let mut model = Coordinator::new();
    assert_eq!(
        model.apply(&json!({"op":"unknown", "at":"2026-12-03T00:00:00Z"})),
        json!({"error":"Unknown operation: unknown"})
    );
    assert_eq!(model.apply(&json!({"op":"register", "at":"2026-12-03T00:00:00Z", "session":"a", "tool":"x", "repo_id":"r", "worktree":"w"})), json!({}));
    assert_eq!(model.apply(&json!({"op":"claim", "at":"2026-12-03T00:01:00Z", "session":"a", "paths":[r#".\Src\x\..\App.py"#]}))["granted"], json!(["src/app.py"]));
}

#[test]
fn ttl_edges_are_exact() {
    let mut model = Coordinator::new();
    model.apply(&json!({"op":"register", "at":"2026-12-03T00:00:00Z", "session":"a", "tool":"x", "repo_id":"r", "worktree":"w"}));
    assert_eq!(
        model.apply(&json!({"op":"tick", "at":"2026-12-03T00:15:00Z"})),
        json!({"expired":[],"idle":["a"]})
    );
    model.apply(
        &json!({"op":"claim", "at":"2026-12-03T00:15:00Z", "session":"a", "paths":["x.py"]}),
    );
    assert_eq!(
        model.apply(&json!({"op":"tick", "at":"2026-12-03T01:15:00Z"})),
        json!({"expired":["a"],"idle":[]})
    );
    assert_eq!(model.apply(&json!({"op":"pre_tool", "at":"2026-12-03T01:15:00Z", "session":"a", "tool_name":"Edit", "paths":["x.py"]}))["permission"], json!("allow"));
}

#[test]
fn independent_scenarios_have_no_warning_or_block() {
    for path in scenario_files() {
        let scenario: Value =
            serde_json::from_str(&fs::read_to_string(&path).expect("scenario file"))
                .expect("scenario JSON");
        if scenario["category"] != "INDEPENDENT" {
            continue;
        }
        let mut model = Coordinator::new();
        for item in scenario["events"].as_array().expect("events") {
            let result = model.apply(&item["event"]);
            if let Some(overlaps) = result["overlaps"].as_array() {
                for overlap in overlaps {
                    assert!(
                        !matches!(overlap["level"].as_str(), Some("BLOCK" | "WARN")),
                        "{}",
                        path.display()
                    );
                }
            }
        }
    }
}

fn registered_model() -> Coordinator {
    let mut model = Coordinator::new();
    for (session, repo) in [("a", "r"), ("b", "r"), ("c", "r2")] {
        model.apply(&json!({"op":"register", "at":"2026-12-03T10:00:00Z", "session":session, "tool":"x", "repo_id":repo, "worktree":"w"}));
    }
    model
}
fn write(model: &mut Coordinator, session: &str, path: &str, minute: u32) -> Value {
    model.apply(&json!({"op":"pre_tool", "at":format!("2026-12-03T10:{minute:02}:00Z"), "session":session, "tool_name":"Edit", "paths":[path]}))
}

#[test]
fn review_claim_only_session_is_neighbour() {
    let mut model = registered_model();
    write(&mut model, "a", "src/auth/a.py", 1);
    assert_eq!(
        reduced_overlaps(&write(&mut model, "b", "src/auth/b.py", 2)["overlaps"]),
        vec![json!({"level":"WARN","kind":"NEIGHBOUR","other_session":"a"})]
    );
}

#[test]
fn review_claims_are_keyed_by_repo_and_path() {
    let mut model = registered_model();
    write(&mut model, "a", "src/x.py", 1);
    write(&mut model, "c", "src/x.py", 2);
    assert_eq!(
        write(&mut model, "b", "src/x.py", 3)["permission"],
        json!("deny")
    );
}

#[test]
fn review_root_files_are_not_neighbours() {
    let mut model = registered_model();
    write(&mut model, "a", "README.md", 1);
    assert_eq!(
        write(&mut model, "b", "package.json", 2)["overlaps"],
        json!([])
    );
}

#[test]
fn review_shell_writer_does_not_alert_owner() {
    let mut model = registered_model();
    write(&mut model, "a", "src/x.py", 1);
    assert_eq!(model.apply(&json!({"op":"fs_write","at":"2026-12-03T10:02:00Z","repo_id":"r","path":"src/x.py","session":"a"})), json!({"alerts":[]}));
    assert_eq!(model.apply(&json!({"op":"fs_write","at":"2026-12-03T10:03:00Z","repo_id":"r","path":"SRC/x.py","session":"b"})), json!({"alerts":[{"sessions":["a","b"],"path":"src/x.py"}]}));
}
