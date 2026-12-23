"""Give the permission for the approved calls of Notion, and for no other call. Standard library only.

Claude Code starts this program before each tool call of the write step, as a PreToolUse hook. The first argument is
the folder with approved.json: a list of calls that the owner approved, each with the name of its tool and its input.

The program permits a call only when an approved call of the same tool is not used yet. It then gives the approved input to
Claude Code in place of the input from the model. Thus Notion gets the exact input that the owner approved, one time.
Without this program no call is possible, because the write tools are not in the list of permitted tools.
"""
import json
import os
import sys
from pathlib import Path


def decide(folder: Path, event: dict) -> dict:
    approved = json.loads((folder / "approved.json").read_text(encoding="utf-8"))
    for call in approved:
        if call["tool"] != event["tool_name"]:
            continue
        try:
            # The new file is the lock. It shows later which calls Claude Code sent, also after a crash.
            mark = os.open(folder / f"used-{call['number']}", os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            continue
        with os.fdopen(mark, "w", encoding="utf-8") as file:
            file.write(str(event.get("tool_use_id", "")))
        return {"permissionDecision": "allow", "permissionDecisionReason": "The owner approved this call.",
                "updatedInput": call["input"]}
    return {"permissionDecision": "deny", "permissionDecisionReason": "The owner did not approve this call."}


def main() -> int:
    try:
        answer = decide(Path(sys.argv[1]), json.loads(sys.stdin.buffer.read()))
    except Exception as error:
        print(f"The guard failed: {type(error).__name__}", file=sys.stderr)
        return 2  # Claude Code stops the call for this code only.
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", **answer}}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
