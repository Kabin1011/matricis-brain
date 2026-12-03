"""Deterministic reference model for MVP-1 coordination."""

from datetime import datetime, timedelta, timezone
import re


WRITE_TOOLS = {
    "edit",
    "write",
    "multiedit",
    "notebookedit",
    "apply_patch",
}
STOP_WORDS = {
    "a", "an", "and", "are", "as", "at", "be", "by", "for", "from",
    "in", "is", "it", "of", "on", "or", "that", "the", "to", "with",
}


def normalize_path(path):
    """Return a relative, slash-separated, case-folded path."""
    value = str(path).replace("\\", "/")
    parts = [part for part in value.split("/") if part not in ("", ".")]
    result = []
    for part in parts:
        if part == "..":
            if result:
                result.pop()
        else:
            result.append(part)
    return "/".join(result).casefold()


def _time(value):
    text = value.replace("Z", "+00:00")
    result = datetime.fromisoformat(text)
    if result.tzinfo is None:
        result = result.replace(tzinfo=timezone.utc)
    return result.astimezone(timezone.utc)


def _words(text):
    words = re.findall(r"[a-z0-9]+", str(text).casefold())
    return {word for word in words if word not in STOP_WORDS}


def _unit(path):
    """Return the folder of the path, at most 2 levels below the root. Root files give ''."""
    folders = normalize_path(path).split("/")[:-1]
    return "/".join(folders[:2])


class Coordinator:
    """Apply coordination events without external state."""

    def __init__(self):
        self.sessions = {}
        self.claims = {}
        self.intents = []
        self.edges = {}
        self.next_intent = 1

    def _state(self, session, now):
        item = self.sessions.get(session)
        if not item or item["state"] in {"ENDED", "EXPIRED"}:
            return item["state"] if item else None
        age = (now - item["last_at"]).total_seconds() / 60
        if age >= 60:
            item["state"] = "EXPIRED"
            for key, claim in list(self.claims.items()):
                if claim["session"] == session:
                    del self.claims[key]
        elif age >= 15:
            item["state"] = "IDLE"
        return item["state"]

    def _evaluate(self, now):
        for session in list(self.sessions):
            self._state(session, now)
        for key, claim in list(self.claims.items()):
            if claim["expires_at"] <= now:
                del self.claims[key]

    def _live(self, session, now):
        return self._state(session, now) in {"ACTIVE", "IDLE"}

    def _intent(self, session):
        for intent in reversed(self.intents):
            if intent["session"] == session:
                return intent
        return None

    def _others(self, session, repo_id, now):
        """Return one record for each other live session in the repo: its last intent and its claims.

        A session with claims but no declared intent is included, because hooks claim paths automatically.
        """
        result = []
        for other, item in self.sessions.items():
            if other == session or item["repo_id"] != repo_id or not self._live(other, now):
                continue
            intent = self._intent(other) or {"session": other, "task_text": "", "paths": set(), "symbols": set()}
            claimed = {path for (claim_repo, path), claim in self.claims.items()
                       if claim["session"] == other and claim_repo == repo_id}
            result.append((intent, claimed))
        return result

    def _overlaps(self, session, repo_id, paths, symbols, task_text, now,
                  include_path=True):
        paths = {normalize_path(path) for path in paths}
        symbols = {str(symbol).casefold() for symbol in symbols}
        current_units = {_unit(path) for path in paths}
        result = {}
        for other, claimed in self._others(session, repo_id, now):
            other_paths = set(other["paths"])
            common_paths = paths & other_paths
            other_symbols = set(other["symbols"])
            if include_path and common_paths and symbols & other_symbols:
                key = ("WARN", "SYMBOL", other["session"])
                result[key] = {
                    "level": "WARN", "kind": "SYMBOL",
                    "other_session": other["session"],
                    "other_task_text": other["task_text"],
                    "paths": sorted(common_paths),
                }
            neighbour_paths = []
            for other_path in other_paths | claimed:
                if other_path in paths:
                    continue  # The same path is a PATH or SYMBOL overlap, not a neighbour.
                if not _unit(other_path):
                    continue  # Root files (for example README.md) do not make a neighbour overlap.
                if _unit(other_path) in current_units:
                    neighbour_paths.append(other_path)
                    continue
                if any(
                    frozenset((_unit(other_path), unit)) in self.edges.get(repo_id, set())
                    for unit in current_units
                ):
                    neighbour_paths.append(other_path)
            if neighbour_paths:
                key = ("WARN", "NEIGHBOUR", other["session"])
                result[key] = {
                    "level": "WARN", "kind": "NEIGHBOUR",
                    "other_session": other["session"],
                    "other_task_text": other["task_text"],
                    "paths": sorted(set(neighbour_paths)),
                }
            left = _words(task_text)
            right = _words(other["task_text"])
            similarity = len(left & right) / len(left | right) if left and right else 0
            if similarity >= 0.4:
                key = ("WARN", "INTENT_TEXT", other["session"])
                result[key] = {
                    "level": "WARN", "kind": "INTENT_TEXT",
                    "other_session": other["session"],
                    "other_task_text": other["task_text"],
                    "paths": sorted(paths & other_paths),
                }
        return result

    def _sorted(self, overlaps):
        return sorted(overlaps.values(), key=lambda item: (
            0 if item["level"] == "BLOCK" else 1,
            item["kind"], item["other_session"],
        ))

    def apply(self, event):
        """Apply one event and return its deterministic result."""
        op = event["op"]
        now = _time(event["at"])
        self._evaluate(now)
        session = event.get("session")
        if session in self.sessions and op not in {"tick", "fs_write", "edges"}:
            if self._state(session, now) in {"ACTIVE", "IDLE"}:
                self.sessions[session]["last_at"] = now
                self.sessions[session]["state"] = "ACTIVE"
        if op == "register":
            self.sessions[session] = {
                "tool": event["tool"], "repo_id": event["repo_id"],
                "worktree": event["worktree"], "state": "ACTIVE", "last_at": now,
            }
            return {}
        if op == "declare_intent":
            item = self.sessions[session]
            intent = {
                "intent_id": f"I{self.next_intent:03d}", "session": session,
                "repo_id": item["repo_id"], "task_text": event["task_text"],
                "paths": {normalize_path(path) for path in event["paths"]},
                "symbols": {str(symbol).casefold() for symbol in event["symbols"]},
            }
            self.next_intent += 1
            self.intents.append(intent)
            overlaps = self._overlaps(session, item["repo_id"], intent["paths"],
                                       intent["symbols"], intent["task_text"], now)
            return {"intent_id": intent["intent_id"], "overlaps": self._sorted(overlaps)}
        if op == "pre_tool":
            item = self.sessions[session]
            paths = {normalize_path(path) for path in event["paths"]}
            is_write = event["tool_name"].casefold() in WRITE_TOOLS
            # Only write tools get overlaps. A read of a claimed file is not a conflict.
            overlaps = {}
            if is_write:
                overlaps = self._overlaps(session, item["repo_id"], paths, set(),
                                          self._intent(session)["task_text"] if self._intent(session) else "", now)
            for path in paths:
                claim = self.claims.get((item["repo_id"], path))
                if claim and claim["session"] != session and self._live(claim["session"], now):
                    if is_write:
                        other = self._intent(claim["session"])
                        # One BLOCK for each owner session. It lists all blocked paths, sorted.
                        block = overlaps.setdefault(("BLOCK", "PATH", claim["session"]), {
                            "level": "BLOCK", "kind": "PATH",
                            "other_session": claim["session"],
                            "other_task_text": other["task_text"] if other else "",
                            "paths": [],
                        })
                        block["paths"] = sorted(set(block["paths"]) | {path})
            if is_write and not any(item["level"] == "BLOCK" for item in overlaps.values()):
                for path in paths:
                    self.claims[(item["repo_id"], path)] = {
                        "session": session, "repo_id": item["repo_id"],
                        "expires_at": now + timedelta(minutes=120),
                    }
            result = {"permission": "deny" if any(item["level"] == "BLOCK" for item in overlaps.values()) else "allow",
                      "overlaps": self._sorted(overlaps)}
            return result
        if op == "post_tool":
            return {}
        if op == "fs_write":
            # "session" is optional: the hook knows the writer when a shell tool of a session changed the file.
            # The file watcher alone does not know the writer.
            path = normalize_path(event["path"])
            writer = event.get("session")
            owners = set()
            for other_session, item in self.sessions.items():
                if item["repo_id"] != event["repo_id"] or not self._live(other_session, now):
                    continue
                claim = self.claims.get((event["repo_id"], path))
                if claim and claim["session"] == other_session:
                    owners.add(other_session)
                if any(path in intent["paths"] and intent["session"] == other_session
                       for intent in self.intents):
                    owners.add(other_session)
            owners.discard(writer)
            if owners:
                sessions = owners | ({writer} if writer else set())
                return {"alerts": [{"sessions": sorted(sessions), "path": path}]}
            return {"alerts": []}
        if op == "claim":
            granted, blocked = [], []
            ttl = min(int(event.get("ttl_min", 120)), 480)
            for raw_path in event["paths"]:
                path = normalize_path(raw_path)
                repo_id = self.sessions[session]["repo_id"]
                claim = self.claims.get((repo_id, path))
                if claim and claim["session"] != session and self._live(claim["session"], now):
                    blocked.append({"path": path, "owner": claim["session"]})
                else:
                    self.claims[(repo_id, path)] = {
                        "session": session, "repo_id": self.sessions[session]["repo_id"],
                        "expires_at": now + timedelta(minutes=ttl),
                    }
                    granted.append(path)
            return {"granted": sorted(granted), "blocked": sorted(blocked, key=lambda x: (x["path"], x["owner"]))}
        if op == "release":
            repo_id = self.sessions[session]["repo_id"]
            if event["paths"] == "all":
                keys = [key for key in self.claims if key[0] == repo_id]
            else:
                keys = [(repo_id, normalize_path(path)) for path in event["paths"]]
            released = []
            for key in keys:
                if key in self.claims and self.claims[key]["session"] == session:
                    del self.claims[key]
                    released.append(key[1])
            return {"released": sorted(released)}
        if op == "end":
            self.sessions[session]["state"] = "ENDED"
            for key, claim in list(self.claims.items()):
                if claim["session"] == session:
                    del self.claims[key]
            return {}
        if op == "tick":
            expired = sorted(session for session, item in self.sessions.items() if item["state"] == "EXPIRED")
            idle = sorted(session for session, item in self.sessions.items() if item["state"] == "IDLE")
            return {"expired": expired, "idle": idle}
        if op == "edges":
            self.edges[event["repo_id"]] = {frozenset((str(a), str(b))) for a, b in event["edges"]}
            return {}
        raise ValueError(f"Unknown operation: {op}")
