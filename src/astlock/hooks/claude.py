"""Claude Code PreToolUse hook for Edit, MultiEdit and Write.

By default Claude Code lets a tool call through on every exit code except 2, so once we know the
target is a Python file, any failure exits 2. The settings snippet also asks it to block if the
hook can't run at all.
"""

import json
import sys
from pathlib import Path
from typing import Any

from ..analysis.symbols import normalize_newlines, resolver_for
from ..core.repo import NotInRepo, Repo, read_source
from ..core.service import AGENT_ENV, Astlock, agent_from_env, tolerate_unprintable_output

ALLOW = 0
BLOCK = 2


def main() -> int:
    tolerate_unprintable_output()
    # Bytes, because Python would decode stdin with the Windows code page.
    payload = json.loads(sys.stdin.buffer.read())
    tool_input = payload["tool_input"]
    path = Path(payload.get("cwd", ""), tool_input["file_path"])
    if resolver_for(path.name) is None:
        _say(systemMessage=f"astlock: {path.name} is not a Python file, so it was not checked")
        return ALLOW
    try:
        return _check(path, tool_input)
    except NotInRepo:
        return ALLOW
    except Exception as exc:  # noqa: BLE001 - anything uncaught would let the edit through
        print(
            f"astlock: refused, because the check itself failed on {path}: "
            f"{type(exc).__name__}: {exc}",
            file=sys.stderr,
        )
        return BLOCK


def _check(path: Path, tool_input: dict[str, Any]) -> int:
    with Astlock(Repo.find(path.parent), agent_from_env()) as app:
        file = app.repo.file_key(path)
        old = normalize_newlines(read_source(path))
        new = proposed_content(old, tool_input)
        if new is None:
            if not any(lock.agent_id != app.agent_id for lock in app.store.locks(file)):
                return ALLOW  # Claude Code rejects the edit itself.
            # Claude Code may still match the text loosely, e.g. ignoring quote style.
            print(
                f"astlock: refused. old_string does not match {file.path} exactly once, and "
                "other agents hold locks in that file. Re-read the file and retry.",
                file=sys.stderr,
            )
            return BLOCK

        decision = app.authorize_edit(file, old, new)
        if not decision.allowed:
            note = f"\nnote: {decision.note}" if decision.note else ""
            print(
                f"astlock: refused. This edit changes code another agent has locked.\n"
                f"{app.describe_blockers(decision)}{note}\n"
                "Leave those symbols alone, or wait and retry. `astlock status` lists all locks.",
                file=sys.stderr,
            )
            return BLOCK

    messages = {}
    if app.agent_id is None:
        messages["systemMessage"] = (
            f"astlock: {AGENT_ENV} is not set, so this edit was checked but nothing was claimed"
        )
    if decision.note:
        messages["hookSpecificOutput"] = {
            "hookEventName": "PreToolUse",
            "additionalContext": f"astlock: {decision.note}",
        }
    if messages:
        _say(**messages)
    return ALLOW


def proposed_content(old: str, tool_input: dict[str, Any]) -> str | None:
    """The file after the tool call, or None if an old_string doesn't identify one place."""
    if "content" in tool_input:
        return normalize_newlines(tool_input["content"])
    text = old
    for edit in tool_input.get("edits", [tool_input]):
        before = normalize_newlines(edit["old_string"])
        after = normalize_newlines(edit["new_string"])
        if not before:
            if text.strip():
                return None
            text = after
            continue
        count = text.count(before)
        if count == 0 or (count > 1 and not edit.get("replace_all")):
            return None
        text = text.replace(before, after)
    return text


def settings_snippet() -> dict[str, Any]:
    """What to merge into a Claude Code settings file to register this hook."""
    hook = {
        "type": "command",
        # The full path, because a bare `python` may be one without astlock. With `args`, Claude
        # Code starts the program directly, without a shell.
        "command": Path(sys.executable).as_posix(),
        # -P keeps the repo off sys.path, so a file there named json.py can't replace json.
        "args": ["-P", "-m", "astlock.hooks.claude"],
        "timeout": 30,
        # Without this, a hook that can't start or times out lets the edit through.
        "onFailure": "block",
    }
    return {"hooks": {"PreToolUse": [{"matcher": "Edit|MultiEdit|Write", "hooks": [hook]}]}}


def _say(**fields: object) -> None:
    print(json.dumps(fields))


if __name__ == "__main__":
    sys.exit(main())
