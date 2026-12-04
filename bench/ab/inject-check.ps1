# Check route injection and the MCP server against the real daemon. Prints the replies.
# Usage: .\bench\ab\inject-check.ps1 -Repo C:/path/to/indexed/repo -Prompt "task text"
param([Parameter(Mandatory = $true)][string]$Repo, [Parameter(Mandatory = $true)][string]$Prompt)
$env:MATRICIS_ROUTE_INJECT = '1'
$hook = "$env:LOCALAPPDATA\matricis\bin\matricis-hook.exe"
"--- hook reply"
@{session_id = 'inject-check'; cwd = $Repo; hook_event_name = 'UserPromptSubmit'; prompt = $Prompt} | ConvertTo-Json -Compress | & $hook claude_code
@{session_id = 'inject-check'; cwd = $Repo; hook_event_name = 'SessionEnd'} | ConvertTo-Json -Compress | & $hook claude_code | Out-Null
"--- mcp reply"
$call = @{jsonrpc = '2.0'; id = 2; method = 'tools/call'; params = @{name = 'matricis_route'; arguments = @{query = $Prompt; k = 3; cwd = $Repo}}} | ConvertTo-Json -Compress -Depth 5
@('{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18"}}', $call) | matricis mcp
