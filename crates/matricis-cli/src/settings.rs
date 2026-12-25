//! Merge and remove Matricis hooks in the JSON files of Claude Code and Codex.
//!
//! Rules:
//! - A hook is ours if its command holds `matricis-hook.exe`.
//! - All other hooks and all other keys stay as they are, in the same order.
//! - A malformed file gives an error. The caller must not write the file then.

use serde_json::{json, Map, Value};
use std::path::Path;

/// Text that marks a hook command as a Matricis hook.
pub const MARKER: &str = "matricis-hook.exe";
/// Hook events that Matricis uses.
pub const EVENTS: [&str; 6] = [
    "SessionStart",
    "UserPromptSubmit",
    "PreToolUse",
    "PostToolUse",
    "Stop",
    "SessionEnd",
];
/// Events of Claude Code only. They say that a session waits for the owner (D-044).
const CLAUDE_EVENTS: [&str; 3] = ["StopFailure", "Notification", "Interrupt"];
/// Events that need a tool matcher.
const TOOL_EVENTS: [&str; 2] = ["PreToolUse", "PostToolUse"];

/// The tool that owns the settings file.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Tool {
    ClaudeCode,
    Codex,
}

impl Tool {
    /// Argument for `matricis-hook`.
    pub fn arg(self) -> &'static str {
        match self {
            Tool::ClaudeCode => "claude_code",
            Tool::Codex => "codex",
        }
    }
}

/// Build the hook command. The path uses forward slashes, as the week 0 installer does.
pub fn hook_command(bin_dir: &Path, tool: Tool) -> String {
    let exe = bin_dir.join(MARKER);
    let text = exe.to_string_lossy().replace('\\', "/");
    format!("\"{text}\" {}", tool.arg())
}

/// Make a command that PowerShell can run. Codex runs `commandWindows` in PowerShell.
/// PowerShell reads a line that starts with a quoted path as a string, not as a command, and the hook fails.
/// A path with no space needs no quotes. A quoted path needs the call operator `&`.
pub fn powershell_command(command: &str) -> String {
    let Some(rest) = command.strip_prefix('"') else {
        return command.to_owned();
    };
    let Some(end) = rest.find('"') else {
        return command.to_owned();
    };
    let (path, tail) = (&rest[..end], &rest[end + 1..]);
    if path.contains(' ') {
        format!("& \"{path}\"{tail}")
    } else {
        format!("{path}{tail}")
    }
}

/// Build the handler object for one event.
pub fn handler(tool: Tool, event: &str, command: &str) -> Value {
    match tool {
        Tool::ClaudeCode => json!({"type": "command", "command": command, "timeout": 5}),
        Tool::Codex => json!({
            "type": "command",
            "command": command,
            "commandWindows": powershell_command(command),
            "timeout": if event == "SessionEnd" { 3 } else { 5 },
        }),
    }
}

/// Read the text of a settings file. A missing or empty file gives an empty object.
pub fn parse_config(text: &str) -> Result<Value, String> {
    let text = text.strip_prefix('\u{feff}').unwrap_or(text).trim();
    if text.is_empty() {
        return Ok(Value::Object(Map::new()));
    }
    let value: Value = serde_json::from_str(text).map_err(|e| format!("not valid JSON: {e}"))?;
    if !value.is_object() {
        return Err("the top level is not a JSON object".into());
    }
    Ok(value)
}

/// Write a config value as text: two-space indent and a final new line.
pub fn render(config: &Value) -> String {
    let mut text = serde_json::to_string_pretty(config).unwrap_or_else(|_| "{}".into());
    text.push('\n');
    text
}

fn is_ours(hook: &Value) -> bool {
    ["command", "commandWindows"].iter().any(|key| {
        hook.get(key)
            .and_then(Value::as_str)
            .is_some_and(|text| text.to_ascii_lowercase().contains(MARKER))
    })
}

fn hooks_object(config: &mut Value) -> Result<&mut Map<String, Value>, String> {
    let root = config
        .as_object_mut()
        .ok_or("the top level is not a JSON object")?;
    root.entry("hooks")
        .or_insert_with(|| Value::Object(Map::new()))
        .as_object_mut()
        .ok_or_else(|| "the \"hooks\" key is not a JSON object".to_owned())
}

/// Count and remove our hooks from the groups of one event.
/// A group that becomes empty is dropped. Return the number of removed hooks.
fn strip_ours(groups: &mut Vec<Value>) -> usize {
    let mut removed = 0;
    groups.retain_mut(|group| {
        let Some(list) = group.get_mut("hooks").and_then(Value::as_array_mut) else {
            return true;
        };
        let before = list.len();
        list.retain(|hook| !is_ours(hook));
        let gone = before - list.len();
        removed += gone;
        !(gone > 0 && list.is_empty())
    });
    removed
}

fn count_ours(groups: &[Value]) -> Vec<&Value> {
    groups
        .iter()
        .filter_map(|group| group.get("hooks").and_then(Value::as_array))
        .flatten()
        .filter(|hook| is_ours(hook))
        .collect()
}

/// Add our hooks for all events. Return one text line for each change.
/// An empty list means that the config is already correct.
pub fn add_hooks(config: &mut Value, tool: Tool, command: &str) -> Result<Vec<String>, String> {
    let hooks = hooks_object(config)?;
    let mut changes = Vec::new();
    let more: &[&str] = match tool {
        Tool::ClaudeCode => &CLAUDE_EVENTS,
        Tool::Codex => &[],
    };
    for event in EVENTS.iter().chain(more).copied() {
        let wanted = handler(tool, event, command);
        let slot = hooks
            .entry(event)
            .or_insert_with(|| Value::Array(Vec::new()));
        let groups = slot
            .as_array_mut()
            .ok_or_else(|| format!("the \"hooks.{event}\" key is not a JSON array"))?;
        let ours = count_ours(groups);
        if ours.len() == 1 && *ours[0] == wanted {
            continue;
        }
        let existed = !ours.is_empty();
        strip_ours(groups);
        let mut group = Map::new();
        if TOOL_EVENTS.contains(&event) {
            group.insert("matcher".into(), json!("*"));
        }
        group.insert("hooks".into(), json!([wanted]));
        groups.push(Value::Object(group));
        changes.push(format!(
            "{} hook for {event}",
            if existed { "update" } else { "add" }
        ));
    }
    Ok(changes)
}

/// Remove our hooks from all events. Return one text line for each change.
pub fn remove_hooks(config: &mut Value) -> Result<Vec<String>, String> {
    let root = config
        .as_object_mut()
        .ok_or("the top level is not a JSON object")?;
    let Some(hooks) = root.get_mut("hooks") else {
        return Ok(Vec::new());
    };
    let hooks = hooks
        .as_object_mut()
        .ok_or("the \"hooks\" key is not a JSON object")?;
    let mut changes = Vec::new();
    let mut emptied = Vec::new();
    for (event, slot) in hooks.iter_mut() {
        let Some(groups) = slot.as_array_mut() else {
            continue;
        };
        let removed = strip_ours(groups);
        if removed > 0 {
            changes.push(format!("remove {removed} hook(s) for {event}"));
            if groups.is_empty() {
                emptied.push(event.clone());
            }
        }
    }
    for event in emptied {
        hooks.shift_remove(&event);
    }
    if !changes.is_empty() && hooks.is_empty() {
        root.shift_remove("hooks");
    }
    Ok(changes)
}

#[cfg(test)]
mod tests {
    use super::*;

    const CMD: &str = "\"C:/bin/matricis-hook.exe\" claude_code";

    fn week0() -> Value {
        json!({
            "model": "opus",
            "hooks": {
                "SessionStart": [{"hooks": [{"type": "command", "command": "\"py\" w0.py\" hook claude_code", "timeout": 5}]}],
                "PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "other.exe"}]}]
            },
            "theme": "dark"
        })
    }

    #[test]
    fn add_to_empty_config() {
        let mut config = parse_config("").unwrap();
        let changes = add_hooks(&mut config, Tool::ClaudeCode, CMD).unwrap();
        assert_eq!(changes.len(), EVENTS.len() + CLAUDE_EVENTS.len());
        let pre = &config["hooks"]["PreToolUse"][0];
        assert_eq!(pre["matcher"], "*");
        assert_eq!(pre["hooks"][0]["command"], CMD);
        assert_eq!(pre["hooks"][0]["timeout"], 5);
        assert!(config["hooks"]["SessionStart"][0].get("matcher").is_none());
    }

    #[test]
    fn add_is_idempotent() {
        let mut config = week0();
        add_hooks(&mut config, Tool::ClaudeCode, CMD).unwrap();
        let first = render(&config);
        let changes = add_hooks(&mut config, Tool::ClaudeCode, CMD).unwrap();
        assert!(changes.is_empty());
        assert_eq!(render(&config), first);
        for event in EVENTS.iter().chain(&CLAUDE_EVENTS) {
            let groups = config["hooks"][event].as_array().unwrap();
            assert_eq!(count_ours(groups).len(), 1, "event {event}");
        }
    }

    #[test]
    fn add_keeps_other_hooks_and_keys_in_order() {
        let mut config = week0();
        add_hooks(&mut config, Tool::ClaudeCode, CMD).unwrap();
        assert_eq!(config["model"], "opus");
        assert_eq!(config["theme"], "dark");
        let keys: Vec<&String> = config.as_object().unwrap().keys().collect();
        assert_eq!(keys, ["model", "hooks", "theme"]);
        let start = config["hooks"]["SessionStart"].as_array().unwrap();
        assert_eq!(start.len(), 2);
        assert!(start[0]["hooks"][0]["command"]
            .as_str()
            .unwrap()
            .contains("w0.py"));
        let pre = config["hooks"]["PreToolUse"].as_array().unwrap();
        assert_eq!(pre[0]["hooks"][0]["command"], "other.exe");
        assert_eq!(pre.len(), 2);
    }

    #[test]
    fn add_replaces_an_old_path() {
        let mut config = json!({"hooks": {"Stop": [
            {"hooks": [{"type": "command", "command": "\"D:/old/matricis-hook.exe\" claude_code", "timeout": 5},
                       {"type": "command", "command": "keep.exe"}]}
        ]}});
        let changes = add_hooks(&mut config, Tool::ClaudeCode, CMD).unwrap();
        assert!(changes.contains(&"update hook for Stop".to_owned()));
        let groups = config["hooks"]["Stop"].as_array().unwrap();
        assert_eq!(count_ours(groups).len(), 1);
        assert_eq!(groups[0]["hooks"][0]["command"], "keep.exe");
        assert_eq!(groups[1]["hooks"][0]["command"], CMD);
    }

    #[test]
    fn codex_shape_has_windows_command_and_short_session_end() {
        let command = "\"C:/bin/matricis-hook.exe\" codex";
        let mut config = json!({});
        add_hooks(&mut config, Tool::Codex, command).unwrap();
        let end = &config["hooks"]["SessionEnd"][0]["hooks"][0];
        assert_eq!(end["timeout"], 3);
        // Codex runs commandWindows in PowerShell: no quotes for a path with no space.
        assert_eq!(end["commandWindows"], "C:/bin/matricis-hook.exe codex");
        assert_eq!(config["hooks"]["Stop"][0]["hooks"][0]["timeout"], 5);
        assert!(config["hooks"].get("StopFailure").is_none());
    }

    #[test]
    fn powershell_command_forms() {
        assert_eq!(
            powershell_command("\"C:/a/b.exe\" codex"),
            "C:/a/b.exe codex"
        );
        assert_eq!(
            powershell_command("\"C:/My Apps/b.exe\" codex"),
            "& \"C:/My Apps/b.exe\" codex"
        );
        assert_eq!(powershell_command("node x.mjs"), "node x.mjs");
    }

    #[test]
    fn remove_takes_only_our_hooks() {
        let mut config = week0();
        let original = config.clone();
        add_hooks(&mut config, Tool::ClaudeCode, CMD).unwrap();
        let changes = remove_hooks(&mut config).unwrap();
        assert_eq!(changes.len(), EVENTS.len() + CLAUDE_EVENTS.len());
        assert_eq!(config, original);
        assert!(remove_hooks(&mut config).unwrap().is_empty());
    }

    #[test]
    fn remove_drops_empty_hooks_key() {
        let mut config = json!({"a": 1});
        add_hooks(&mut config, Tool::Codex, CMD).unwrap();
        remove_hooks(&mut config).unwrap();
        assert_eq!(config, json!({"a": 1}));
    }

    #[test]
    fn remove_without_hooks_key_is_no_change() {
        let mut config = json!({"a": 1});
        assert!(remove_hooks(&mut config).unwrap().is_empty());
    }

    #[test]
    fn malformed_input_gives_errors() {
        assert!(parse_config("{ not json").is_err());
        assert!(parse_config("[1,2]").is_err());
        let mut config = json!({"hooks": []});
        assert!(add_hooks(&mut config, Tool::ClaudeCode, CMD).is_err());
        let mut config = json!({"hooks": {"Stop": {}}});
        assert!(add_hooks(&mut config, Tool::ClaudeCode, CMD).is_err());
        let mut config = json!({"hooks": "x"});
        assert!(remove_hooks(&mut config).is_err());
    }

    #[test]
    fn parse_accepts_bom_and_empty() {
        assert_eq!(parse_config("\u{feff}{\"a\":1}").unwrap(), json!({"a": 1}));
        assert_eq!(parse_config("  \n").unwrap(), json!({}));
    }

    #[test]
    fn command_uses_forward_slashes() {
        let text = hook_command(Path::new("C:\\Users\\x\\bin"), Tool::Codex);
        assert_eq!(text, "\"C:/Users/x/bin/matricis-hook.exe\" codex");
    }
}
