//! MCP server on stdio (`matricis mcp`). One JSON-RPC 2.0 message on each line.
//!
//! The server has one tool, `matricis_route`. It sends the query to `POST /v0/route` and gives
//! compact text lines. Nothing but protocol messages goes to stdout. A daemon error gives a tool
//! result with `isError: true`; the server never stops because of it.

use serde_json::{json, Value};
use std::io::{BufRead, Write};

/// Name of the route tool.
pub const TOOL_NAME: &str = "matricis_route";
/// Protocol versions that the server accepts from the client.
pub const PROTOCOL_VERSIONS: [&str; 3] = ["2025-06-18", "2025-03-26", "2024-11-05"];
/// Maximum characters of a summary in one result line.
const SUMMARY_CHARS: usize = 160;
const UNAVAILABLE: &str = "Matricis is not available. Search the repository normally.";
const NO_RESULTS: &str = "No route results. Search the repository normally.";

/// Handle one message. `route` sends a route request body and gives the response JSON.
/// Return the reply, or `None` for a notification.
pub fn handle_line(
    line: &str,
    default_cwd: &str,
    route: &mut dyn FnMut(&Value) -> Result<Value, String>,
) -> Option<Value> {
    let message: Value = match serde_json::from_str(line) {
        Ok(value) => value,
        Err(_) => return Some(error_reply(Value::Null, -32700, "Parse error")),
    };
    let id = message.get("id").cloned()?;
    let method = message.get("method").and_then(Value::as_str).unwrap_or("");
    let params = message.get("params").cloned().unwrap_or(Value::Null);
    let result = match method {
        "initialize" => {
            let asked = params
                .get("protocolVersion")
                .and_then(Value::as_str)
                .unwrap_or("");
            let version = PROTOCOL_VERSIONS
                .iter()
                .find(|v| **v == asked)
                .copied()
                .unwrap_or(PROTOCOL_VERSIONS[0]);
            json!({
                "protocolVersion": version,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "matricis", "version": env!("CARGO_PKG_VERSION")},
                "instructions": "Call matricis_route with the task text before you search the repository. It returns the relevant subfolders."
            })
        }
        "ping" => json!({}),
        "tools/list" => json!({"tools": [tool_definition()]}),
        "tools/call" => call_tool(&params, default_cwd, route),
        _ => return Some(error_reply(id, -32601, "Method not found")),
    };
    Some(json!({"jsonrpc": "2.0", "id": id, "result": result}))
}

fn error_reply(id: Value, code: i64, message: &str) -> Value {
    json!({"jsonrpc": "2.0", "id": id, "error": {"code": code, "message": message}})
}

fn tool_definition() -> Value {
    json!({
        "name": TOOL_NAME,
        "description": "Return the repository subfolders most relevant to a task, best first, with a score and a summary. Call it once before you search the code.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "The task text."},
                "k": {"type": "integer", "minimum": 1, "maximum": 10, "description": "Number of results. Default 5."},
                "cwd": {"type": "string", "description": "Folder in the repository. Default: the server folder."}
            },
            "required": ["query"]
        }
    })
}

fn tool_text(text: &str, is_error: bool) -> Value {
    json!({"content": [{"type": "text", "text": text}], "isError": is_error})
}

fn call_tool(
    params: &Value,
    default_cwd: &str,
    route: &mut dyn FnMut(&Value) -> Result<Value, String>,
) -> Value {
    if params.get("name").and_then(Value::as_str) != Some(TOOL_NAME) {
        return tool_text("Unknown tool.", true);
    }
    let arguments = params.get("arguments").cloned().unwrap_or(Value::Null);
    let query = arguments
        .get("query")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim();
    if query.is_empty() {
        return tool_text("The query is empty.", true);
    }
    let k = arguments
        .get("k")
        .and_then(Value::as_i64)
        .unwrap_or(5)
        .clamp(1, 10);
    let cwd = arguments
        .get("cwd")
        .and_then(Value::as_str)
        .filter(|c| !c.is_empty())
        .unwrap_or(default_cwd);
    let query: String = query.chars().take(4000).collect();
    let body = json!({"query": query, "k": k, "cwd": cwd});
    match route(&body) {
        Ok(reply) => tool_text(&format_results(&reply), false),
        Err(_) => tool_text(UNAVAILABLE, true),
    }
}

/// Format route results as one line each: path, score and summary, separated by tabs.
pub fn format_results(reply: &Value) -> String {
    let items = reply
        .get("results")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default();
    let lines: Vec<String> = items
        .iter()
        .map(|item| {
            let path = item.get("rel_path").and_then(Value::as_str).unwrap_or("");
            let score = item.get("score").and_then(Value::as_f64).unwrap_or(0.0);
            let about = item
                .get("behaviour")
                .and_then(Value::as_str)
                .filter(|t| !t.trim().is_empty())
                .or_else(|| item.get("summary").and_then(Value::as_str))
                .unwrap_or("");
            let about: String = about
                .split_whitespace()
                .collect::<Vec<_>>()
                .join(" ")
                .chars()
                .take(SUMMARY_CHARS)
                .collect();
            let stale = if item.get("stale").and_then(Value::as_bool) == Some(true) {
                " [stale]"
            } else {
                ""
            };
            format!("{path}\t{score:.2}\t{about}{stale}")
        })
        .collect();
    if lines.is_empty() {
        NO_RESULTS.to_owned()
    } else {
        lines.join("\n")
    }
}

/// Run the server until stdin closes. Return the exit code.
pub fn serve(route: &mut dyn FnMut(&Value) -> Result<Value, String>) -> i32 {
    let default_cwd = std::env::current_dir()
        .map(|dir| dir.to_string_lossy().into_owned())
        .unwrap_or_default();
    let stdin = std::io::stdin();
    let mut stdout = std::io::stdout();
    for line in stdin.lock().lines() {
        let Ok(line) = line else {
            break;
        };
        if line.trim().is_empty() {
            continue;
        }
        if let Some(reply) = handle_line(&line, &default_cwd, route) {
            if writeln!(stdout, "{reply}")
                .and_then(|_| stdout.flush())
                .is_err()
            {
                break;
            }
        }
    }
    0
}

#[cfg(test)]
mod tests {
    use super::*;

    fn run(line: &str, reply: Result<Value, String>) -> (Option<Value>, Vec<Value>) {
        let mut sent = Vec::new();
        let mut route = |body: &Value| {
            sent.push(body.clone());
            reply.clone()
        };
        (handle_line(line, "C:/repo", &mut route), sent)
    }

    #[test]
    fn initialize_echoes_a_known_version() {
        let (reply, _) = run(
            r#"{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26"}}"#,
            Ok(json!({})),
        );
        let reply = reply.unwrap();
        assert_eq!(reply["result"]["protocolVersion"], "2025-03-26");
        assert_eq!(reply["result"]["serverInfo"]["name"], "matricis");
        let (reply, _) = run(
            r#"{"jsonrpc":"2.0","id":2,"method":"initialize","params":{"protocolVersion":"1999-01-01"}}"#,
            Ok(json!({})),
        );
        assert_eq!(reply.unwrap()["result"]["protocolVersion"], "2025-06-18");
    }

    #[test]
    fn notifications_get_no_reply() {
        let (reply, _) = run(
            r#"{"jsonrpc":"2.0","method":"notifications/initialized"}"#,
            Ok(json!({})),
        );
        assert!(reply.is_none());
    }

    #[test]
    fn unknown_method_and_bad_json_give_errors() {
        let (reply, _) = run(r#"{"jsonrpc":"2.0","id":3,"method":"x/y"}"#, Ok(json!({})));
        assert_eq!(reply.unwrap()["error"]["code"], -32601);
        let (reply, _) = run("not json", Ok(json!({})));
        let reply = reply.unwrap();
        assert_eq!(reply["error"]["code"], -32700);
        assert!(reply["id"].is_null());
    }

    #[test]
    fn tools_list_has_route_tool() {
        let (reply, _) = run(
            r#"{"jsonrpc":"2.0","id":4,"method":"tools/list"}"#,
            Ok(json!({})),
        );
        let reply = reply.unwrap();
        assert_eq!(reply["result"]["tools"][0]["name"], TOOL_NAME);
        assert_eq!(
            reply["result"]["tools"][0]["inputSchema"]["required"][0],
            "query"
        );
    }

    #[test]
    fn tools_call_formats_results_and_sends_cwd() {
        let daemon = json!({"results": [
            {"rel_path": "server/lib", "score": 5.123, "summary": "long  summary", "behaviour": "Shared server code.", "stale": false},
            {"rel_path": "docs", "score": 1.0, "summary": "Docs", "stale": true}
        ]});
        let (reply, sent) = run(
            r#"{"jsonrpc":"2.0","id":5,"method":"tools/call","params":{"name":"matricis_route","arguments":{"query":"fix cost","k":2}}}"#,
            Ok(daemon),
        );
        let reply = reply.unwrap();
        assert_eq!(reply["result"]["isError"], false);
        assert_eq!(
            reply["result"]["content"][0]["text"],
            "server/lib\t5.12\tShared server code.\ndocs\t1.00\tDocs [stale]"
        );
        assert_eq!(
            sent[0],
            json!({"query": "fix cost", "k": 2, "cwd": "C:/repo"})
        );
    }

    #[test]
    fn tools_call_with_daemon_error_is_a_tool_error() {
        let (reply, _) = run(
            r#"{"jsonrpc":"2.0","id":6,"method":"tools/call","params":{"name":"matricis_route","arguments":{"query":"x"}}}"#,
            Err("off".into()),
        );
        let reply = reply.unwrap();
        assert_eq!(reply["result"]["isError"], true);
        assert_eq!(reply["result"]["content"][0]["text"], UNAVAILABLE);
    }

    #[test]
    fn no_results_text() {
        assert_eq!(format_results(&json!({"results": []})), NO_RESULTS);
    }
}
